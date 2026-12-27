"""An agent's databases, read-only, for apps' Data tab (`/agents/<name>/data`): SQLite files,
read here, and Postgres servers, handed to `connections`.

Which databases an agent has: the ones its `agent.toml` declares under `[data.<id>]` (a file
anywhere in its folder), then the SQLite files directly in its `data/` folder, recognised by
their header. Paths follow `/raw`'s rules (`attachments.open_inside`): they stay in the agent's
folder, out of `.git`, and a file with other hard links isn't read.

Read-only is enforced here, never left to the client. Every request opens its own connection,
and every connection:

- opens the file by a `file:` URI with `mode=ro`, so SQLite never creates or writes it (a
  missing file is an error, not a new database), and sets `PRAGMA query_only=ON`;
- allows no attached databases (`SQLITE_LIMIT_ATTACHED` 0) and never loads extensions;
- has an authorizer that allows only reading (`_authorize`): SELECT, reading columns, functions
  but `load_extension` and a few others, recursive CTEs, and a short list of pragmas that only
  read. Writes, ATTACH, transactions, writing pragmas and anything else are denied when the
  statement is prepared, before it runs.

A query must also start like a reading statement (`READING`, a check on its first word that
catches statements the authorizer is never asked about, such as REINDEX), be one statement,
stops after `MAX_ROWS` rows, and is interrupted after `TIMEOUT` seconds by a progress handler.

WAL databases: a WAL file with no `-wal` beside it has nothing outside the main file, so it's
opened `immutable=1`, which creates no `-wal` or `-shm`. One with a `-wal` (being written, or
left by a crash) is opened as usual, which reads the `-wal` through the `-shm`.
"""

import contextlib
import errno
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from tlon import AgentError, attachments, vault
from tlon.manifest import NAME, check_title

FOLDER = "data"
HEADER = b"SQLite format 3\x00"
SIDE_FILES = ("-wal", "-shm", "-journal")  # SQLite's own files beside a database
SPEC_KEYS = {"path", "url", "read_url", "certificate", "title", "description"}
UNCHECKED = "unchecked"  # `certificate`'s one value
MAX_ROWS = 1000  # a query's rows; past them, `truncated`
TIMEOUT = 5.0  # seconds a query, or a page of rows, may run
COUNT_TIME = 1.0  # seconds to count one table's rows
COUNT_BUDGET = 3.0  # seconds to count all of a database's tables
BUSY_TIMEOUT = 2.0  # seconds to wait for a writer's lock
COPY_TRIES = 5  # times a copy is made again when the database changed meanwhile
COPY_WAIT = 60.0  # seconds a copy waits for a writer's lock
PAGE, PAGE_LIMIT = 50, 500  # rows per page: the default and the most
REFUSED = "Only reading queries run here. This database is read-only."
# The first word of a statement that can only read (the authorizer checks the rest).
READING = {"SELECT", "WITH", "VALUES", "EXPLAIN", "PRAGMA"}
# Pragmas that only read, whatever their argument (a table's or an index's name).
READ_PRAGMAS = {"table_info", "table_xinfo", "table_list", "index_list", "index_info",
                "index_xinfo", "foreign_key_list", "foreign_key_check", "integrity_check",
                "quick_check", "collation_list", "function_list", "module_list", "pragma_list",
                "compile_options"}
# Pragmas that read with no argument and write with one (`PRAGMA user_version = 3`).
GETTER_PRAGMAS = {"user_version", "schema_version", "application_id", "page_count",
                  "page_size", "freelist_count", "encoding", "journal_mode", "foreign_keys",
                  "data_version", "auto_vacuum", "max_page_count"}
DENIED_FUNCTIONS = {"load_extension", "fts3_tokenizer", "readfile", "writefile", "edit"}
ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE}


class Error(Exception):
    """A request the API answers with `code` and these words; `extra` keys go into the error
    JSON next to `error`."""

    code = 400

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


class Refused(Error):
    """A statement that would do more than read."""

    def __init__(self):
        super().__init__(REFUSED, refused=True)


class Missing(Error):
    code = 404

    def __init__(self, message: str):
        super().__init__(message, reason="missing")


class Outside(Error):
    code = 403


class Unreadable(Error):
    """A file that isn't an SQLite database, or that SQLite can't read read-only."""

    code = 422

    def __init__(self, message: str):
        super().__init__(message, reason="unreadable")


def declared(root: Path, table, where: str) -> dict[str, dict[str, str]]:
    """`[data.*]` of agent.toml, checked: {id: {"path", "title", "description"}}, `path`
    relative to the agent's folder; for a Postgres one, `path` is "" and `url` and `read_url`
    (or None) name its addresses in `vault`, and `certificate` is `UNCHECKED` if you accepted
    one that can't be verified (or None). AgentError if an entry is wrong; the files and
    servers aren't looked at (a missing file is listed with `exists` false)."""
    if not isinstance(table, dict):
        raise AgentError(f"{where}: `data` must be a table of databases")
    found = {}
    for id_, spec in table.items():
        at = f"{where}: data.{id_}"
        if not NAME.match(id_) or not isinstance(spec, dict):
            raise AgentError(f"{at}: invalid database (ids use lowercase letters, digits and "
                             "hyphens)")
        if set(spec) - SPEC_KEYS:
            raise AgentError(f"{at}: unknown keys: {', '.join(sorted(set(spec) - SPEC_KEYS))}")
        place = _addresses(spec, at) if {"url", "read_url", "certificate"} & set(spec) \
            else {"path": _declared_path(root, spec.get("path"), at)}
        try:
            title = check_title(spec.get("title", ""))
        except AgentError as exc:
            raise AgentError(f"{at}: {exc}") from None
        description = spec.get("description", "")
        if not isinstance(description, str):
            raise AgentError(f"{at}: `description` must be a string")
        found[id_] = {**place, "title": title, "description": description}
    return found


def _declared_path(root: Path, path, at: str) -> str:
    if not isinstance(path, str) or not path.strip():
        raise AgentError(f"{at}: `path` must be a non-empty string")
    try:
        relative = attachments.relative(root, path)
    except (attachments.Outside, FileNotFoundError):
        raise AgentError(f"{at}: `path` must be a file in the agent's folder, outside .git") \
            from None
    if relative == ".":
        raise AgentError(f"{at}: `path` must be a file in the agent's folder")
    return Path(relative).as_posix()


def _addresses(spec: dict, at: str) -> dict:
    """A Postgres database's `url` and `read_url`: names of secrets, never the addresses."""
    if "path" in spec:
        raise AgentError(f"{at}: set either `path` (a file) or `url` (a server), not both"
                         if "url" in spec else f"{at}: `read_url` and `certificate` are for a "
                         "server (`url`), not a file")
    if "url" not in spec:
        raise AgentError(f"{at}: `read_url` and `certificate` need a `url` too")
    if spec.get("certificate", UNCHECKED) != UNCHECKED:
        raise AgentError(f"{at}: `certificate` can only be \"{UNCHECKED}\"; leave it out to "
                         "have the server's certificate checked")
    names = {"read_url": None}
    for key in ("url", "read_url"):
        if key in spec:
            names[key] = vault.reference(spec[key])
            if names[key] is None:
                raise AgentError(f"{at}: `{key}` must name a secret, never hold the address, "
                                 "which has a password: \"secret:\" and a name in capitals "
                                 "that ends in DATABASE_URL or DATABASE_READ_URL, such as "
                                 "\"secret:CRM_DATABASE_URL\"")
    if names["url"] == names["read_url"]:
        raise AgentError(f"{at}: `url` and `read_url` must name different secrets")
    return {"path": "", **names, "certificate": spec.get("certificate")}


# Which databases


def slug(stem: str) -> str:
    """A found file's id from its name without the extension: `Finance 2025` → `finance-2025`."""
    return re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "database"


def _entries(agent) -> list[dict]:
    """Every database of the agent: declared ones first, in agent.toml's order, then the files
    found in `data/`, by name. A found file that's also declared is listed once, as declared."""
    root = agent.path
    entries, seen = [], set()
    for id_, spec in agent.data.items():
        entries.append({"id": id_, "title": spec["title"] or id_,
                        "description": spec["description"], "path": spec["path"],
                        "origin": "declared"})
        if spec.get("url"):
            entries[-1].update(url=spec["url"], read_url=spec["read_url"],
                               certificate=spec["certificate"])
            continue
        with contextlib.suppress(OSError, RuntimeError):
            info = (root / spec["path"]).stat()
            seen.add((info.st_dev, info.st_ino))
    taken = {e["id"] for e in entries}
    for name, info in _found(root):
        if (info.st_dev, info.st_ino) in seen:
            continue
        base = slug(Path(name).stem)
        id_, n = base, 1
        while id_ in taken:
            n += 1
            id_ = f"{base}-{n}"
        taken.add(id_)
        entries.append({"id": id_, "title": Path(name).stem or name, "description": "",
                        "path": f"{FOLDER}/{name}", "origin": "found"})
    return entries


def _found(root: Path) -> list[tuple[str, os.stat_result]]:
    """The SQLite files directly in the agent's `data/` folder, by name: the ones `/raw` would
    serve, whose first bytes are SQLite's header. SQLite's `-wal`, `-shm` and `-journal` files
    are left out."""
    try:
        fd, _, _ = attachments.open_inside(root, FOLDER,
                                           attachments.OPEN_FLAGS | os.O_DIRECTORY)
    except (OSError, RuntimeError):  # none, not a folder, or out of the agent's folder
        return []
    try:
        with os.scandir(fd) as listing:
            names = sorted(e.name for e in listing if not e.name.endswith(SIDE_FILES))
    finally:
        os.close(fd)
    found = []
    for name in names:
        with contextlib.suppress(OSError, RuntimeError):  # Outside and Linked too
            _, info, head = _peek(root, f"{FOLDER}/{name}")
            if head.startswith(HEADER):
                found.append((name, info))
    return found


def _peek(root: Path, path: str) -> tuple[Path, os.stat_result, bytes]:
    """The file at `path` in the agent's folder, checked as `/raw` checks it: its real path,
    stat and first 100 bytes (SQLite's header). FileNotFoundError if it isn't a file,
    attachments.Outside or Linked if `/raw` wouldn't serve it."""
    fd, real, _ = attachments.open_inside(root, path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError(f"{path!r} isn't a file")
        if info.st_nlink != 1:
            raise attachments.Linked(f"{path!r} has other hard links")
        return real, info, os.pread(fd, 100, 0)
    finally:
        os.close(fd)


def _entry(agent, id_: str) -> dict:
    entry = next((e for e in _entries(agent) if e["id"] == id_), None)
    if entry is None:
        raise Missing(f"{agent.name} has no database {id_!r}")
    return entry


# Opening one, read-only


class _Connection(sqlite3.Connection):
    """A connection that remembers whether its authorizer denied anything: SQLite reports a
    denied function as a plain error, not SQLITE_AUTH. `immutable`: it was opened so, and
    doesn't see (or lock out) a writer."""

    denied = False
    immutable = False


def _authorize(action: int, arg1, arg2, db, trigger) -> int:
    """SQLite's authorizer: only what a reading statement needs."""
    if action in ALLOWED:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if (arg2 or "").lower() in DENIED_FUNCTIONS \
            else sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or "").lower()
        if name in READ_PRAGMAS or (name in GETTER_PRAGMAS and arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _checked(agent, entry: dict) -> tuple[Path, os.stat_result, bytes]:
    """`_peek` for an entry, its refusals as this module's errors."""
    path = entry["path"]
    try:
        return _peek(agent.path, path)
    except attachments.Linked:
        raise Outside(f"{path!r} has other hard links: tlon doesn't read it",
                      reason="linked") from None
    except attachments.Outside:
        raise Outside(f"{path!r} isn't in {agent.name}'s folder", reason="outside") from None
    except (FileNotFoundError, RuntimeError):
        raise Missing(f"{path} doesn't exist") from None
    except OSError:  # its message may name the real path: say only what was asked
        raise Unreadable(f"couldn't read {path}") from None


@contextlib.contextmanager
def _open(agent, entry: dict):
    """A read-only connection to the entry's file (see the module's notes), closed after."""
    path = entry["path"]
    real, _, head = _checked(agent, entry)
    if not head.startswith(HEADER):
        raise Unreadable(f"{path} isn't an SQLite database")
    wal = head[18:20] == b"\x02\x02"
    # WAL with no -wal file: everything is in the main file, and `immutable` reads it without
    # making a -wal and -shm (which a read-only connection would otherwise leave behind).
    immutable = wal and not os.path.exists(f"{real}-wal")
    uri = f"file:{quote(str(real))}?mode=ro" + ("&immutable=1" if immutable else "")
    try:
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT,
                               factory=_Connection)
    except sqlite3.Error as exc:
        raise Unreadable(f"couldn't open {path}: {exc}") from None
    conn.immutable = immutable
    try:
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        except sqlite3.Error as exc:
            hint = " (a WAL database: its folder, -wal and -shm files must be readable, and " \
                   "its folder writable if there's no -shm file)" if wal else ""
            raise Unreadable(f"couldn't read {path} read-only: {exc}{hint}") from None
        conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        conn.set_authorizer(lambda *request: _verdict(conn, *request))
        yield conn
    finally:
        conn.close()


def _verdict(conn: _Connection, *request) -> int:
    verdict = _authorize(*request)
    if verdict != sqlite3.SQLITE_OK:
        conn.denied = True
    return verdict


def _deadline(conn: sqlite3.Connection, seconds: float) -> None:
    """Interrupt whatever runs on `conn` after `seconds` from now."""
    end = time.monotonic() + seconds
    conn.set_progress_handler(lambda: time.monotonic() > end, 1000)


def _quote(name: str) -> str:
    """An identifier quoted for SQL. Only names read from the schema are quoted, never words
    from a request."""
    return '"' + name.replace('"', '""') + '"'


def _value(value):
    """A value as JSON: numbers, text and null as they are; a blob as its size."""
    if isinstance(value, bytes):
        return {"blob": len(value)}
    if isinstance(value, float) and not math.isfinite(value):  # JSON has no infinity
        return None if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    return value


def _iso(timestamp: float) -> str | None:
    try:
        return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
    except (OverflowError, ValueError, OSError):
        return None


def _code(exc: sqlite3.Error) -> int:
    return (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF


def _schema(conn: sqlite3.Connection) -> dict[str, str]:
    """{name: "table" or "view"}: tables first, then views, by name; SQLite's own left out."""
    found = conn.execute(
        "SELECT name, type FROM sqlite_schema WHERE type IN ('table', 'view') "
        "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY type, name COLLATE NOCASE")
    return dict(found.fetchall())


def _columns(conn: sqlite3.Connection, table: str) -> list[dict]:
    """A table's or view's columns as `SELECT *` gives them (a virtual table's hidden ones
    left out), each with its declared type ("" for none)."""
    found = conn.execute("SELECT name, type, hidden FROM pragma_table_xinfo(?)", (table,))
    return [{"name": name, "type": kind or ""} for name, kind, hidden in found if hidden != 1]


def _count(conn: sqlite3.Connection, sql: str, params=(), seconds: float = COUNT_TIME):
    """A count, or None if it takes longer than `seconds`."""
    if seconds <= 0:
        return None
    _deadline(conn, seconds)
    try:
        return conn.execute(sql, params).fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        conn.set_progress_handler(None, 0)


# What the routes return


def listing(agent) -> dict:
    """GET /agents/<name>/data."""
    return {"databases": [_describe(agent, e) for e in _entries(agent)]}


def _remote(entry: dict):
    """`connections`, for an entry that's on a server; None for a file."""
    if not entry.get("url"):
        return None
    from tlon import connections  # (it imports this)

    return connections


def _describe(agent, entry: dict) -> dict:
    if remote := _remote(entry):
        return remote.describe(agent, entry)
    found = {**entry, "kind": "sqlite", "exists": True, "size": None, "mtime": None, "tables": None,
             "error": None}
    try:
        real, info, _ = _checked(agent, entry)
    except Missing:
        return {**found, "exists": False}
    except Error as exc:  # out of the folder, or linked: nothing more about it
        return {**found, "error": str(exc)}
    times = [info.st_mtime]
    with contextlib.suppress(OSError):
        times.append(os.stat(f"{real}-wal").st_mtime)  # where a WAL database's writes go
    found["size"], found["mtime"] = info.st_size, _iso(max(times))
    try:
        with _open(agent, entry) as conn:
            found["tables"] = len(_schema(conn))
    except Missing:  # gone since
        return {**found, "exists": False, "size": None, "mtime": None}
    except Error as exc:
        found["error"] = str(exc)
    except sqlite3.Error as exc:
        found["error"] = f"couldn't read {entry['path']}: {exc}"
    return found


def get(agent, rest: list[str], query: dict) -> dict:
    """The GET routes under /agents/<name>/data."""
    match rest:
        case []:
            return listing(agent)
        case [id_, "tables"]:
            return tables(agent, id_)
        case [id_, "rows"]:
            arg = lambda key: query.get(key, [""])[0]  # noqa: E731
            return rows(agent, id_, arg("table"), offset=_int(arg("offset"), "offset", 0),
                        limit=_int(arg("limit"), "limit", PAGE, 1, PAGE_LIMIT),
                        sort=arg("sort"), desc=_int(arg("desc"), "desc", 0, 0, 1) == 1,
                        text=arg("filter"))
    raise Missing("not found")


def _int(raw: str, key: str, default: int, low: int = 0, high: int = 10**9) -> int:
    if raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise Error(f"`{key}` must be a whole number") from None
    if not low <= value <= high:
        raise Error(f"`{key}` must be from {low} to {high}")
    return value


def tables(agent, id_: str) -> dict:
    """GET …/data/<id>/tables: each table and view, its columns, and its rows (counted for at
    most `COUNT_TIME` seconds each and `COUNT_BUDGET` in all; null past that)."""
    entry = _entry(agent, id_)
    if remote := _remote(entry):
        return remote.tables(agent, entry)
    found = []
    with _open(agent, entry) as conn:
        end = time.monotonic() + COUNT_BUDGET
        for name, kind in _schema(conn).items():
            item = {"name": name, "kind": kind, "columns": [], "rows": None}
            try:
                item["columns"] = _columns(conn, name)
            except sqlite3.Error as exc:  # a view on a table that's gone
                item["error"] = str(exc)
            else:
                left = min(COUNT_TIME, end - time.monotonic())
                item["rows"] = _count(conn, f"SELECT count(*) FROM {_quote(name)}",
                                      seconds=left)
            found.append(item)
    return {"tables": found}


def _texty(kind: str) -> bool:
    """Whether a column's declared type gives it text affinity, or it has none (a view's
    expression, or an untyped column, which may hold text)."""
    kind = kind.upper()
    return not kind or any(word in kind for word in ("CHAR", "CLOB", "TEXT"))


def rows(agent, id_: str, table: str, *, offset: int = 0, limit: int = PAGE, sort: str = "",
         desc: bool = False, text: str = "") -> dict:
    """GET …/data/<id>/rows: a page of a table or view, sorted by one of its columns, and only
    rows whose text columns contain `text` (ignoring case), with how many there are in all
    (null if counting takes too long). Table and column names are checked against the schema,
    and only the schema's own names go into the SQL; `text` is a parameter."""
    if not table:
        raise Error("pass the table's name as `table`")
    entry = _entry(agent, id_)
    if remote := _remote(entry):
        return remote.rows(agent, entry, table, offset=offset, limit=limit, sort=sort,
                           desc=desc, text=text)
    with _open(agent, entry) as conn:
        known = _schema(conn)
        name = next((n for n in known if n == table), None)
        if name is None:
            raise Missing(f"{id_} has no table {table!r}")
        try:
            columns = _columns(conn, name)
        except sqlite3.Error as exc:
            raise Error(str(exc)) from None
        sql, params = f"FROM {_quote(name)}", []
        if text:
            texty = [c["name"] for c in columns if _texty(c["type"])]
            pattern = "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"
            sql += " WHERE " + (" OR ".join(f"{_quote(c)} LIKE ? ESCAPE '\\'" for c in texty)
                                or "0")
            params = [pattern] * len(texty)
        order = ""
        if sort:
            column = next((c["name"] for c in columns if c["name"] == sort), None)
            if column is None:
                raise Error(f"{name} has no column {sort!r}")
            order = f" ORDER BY {_quote(column)}" + (" DESC" if desc else "")
        _deadline(conn, TIMEOUT)
        try:
            cursor = conn.execute(f"SELECT * {sql}{order} LIMIT ? OFFSET ?",
                                  (*params, limit, offset))
            page = cursor.fetchall()
        except sqlite3.Error as exc:
            raise _query_error(conn, exc) from None
        finally:
            conn.set_progress_handler(None, 0)
        total = _count(conn, f"SELECT count(*) {sql}", params, COUNT_BUDGET)
        return {"columns": [d[0] for d in cursor.description or []],
                "rows": [[_value(v) for v in row] for row in page], "total": total}


def _keyword(sql: str) -> str:
    """The statement's first word, upper case, after spaces and comments."""
    i, n = 0, len(sql)
    while i < n:
        if sql[i].isspace():
            i += 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end < 0 else end + 2
        else:
            break
    word = re.match(r"[A-Za-z]+", sql[i:])
    return word.group(0).upper() if word else ""


def _query_error(conn: _Connection, exc: sqlite3.Error) -> Error:
    code = _code(exc)
    if conn.denied or code in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY):
        return Refused()
    if code == sqlite3.SQLITE_INTERRUPT:
        return Error(f"The query ran longer than {TIMEOUT:g} seconds and was stopped.",
                     timeout=True)
    if isinstance(exc, sqlite3.ProgrammingError) and "one statement" in str(exc):
        return Refused()
    return Error(str(exc))


def query(agent, id_: str, sql) -> dict:
    """POST …/data/<id>/query: one reading statement's first `MAX_ROWS` rows. Refused (with
    `refused`) if it would do more than read; stopped after `TIMEOUT` seconds."""
    if not isinstance(sql, str) or not sql.strip():
        raise Error("send the query as `sql`")
    entry = _entry(agent, id_)
    if remote := _remote(entry):
        return remote.query(agent, entry, sql)
    if _keyword(sql) not in READING:
        raise Refused()
    with _open(agent, entry) as conn:
        started = time.monotonic()
        _deadline(conn, TIMEOUT)
        try:
            cursor = conn.execute(sql)
            found = cursor.fetchmany(MAX_ROWS + 1)
        except sqlite3.Error as exc:
            raise _query_error(conn, exc) from None
        finally:
            conn.set_progress_handler(None, 0)
        return {"columns": [d[0] for d in cursor.description or []],
                "rows": [[_value(v) for v in row] for row in found[:MAX_ROWS]],
                "truncated": len(found) > MAX_ROWS,
                "ms": round((time.monotonic() - started) * 1000)}


def download(agent, id_: str) -> tuple[BinaryIO, Path]:
    """GET …/data/<id>/download: a consistent copy of the database, made with SQLite's backup
    API (so a WAL database's `-wal` is in it), in a private temporary folder that's gone
    before the copy is sent; the open copy and the name to send it as."""
    entry = _entry(agent, id_)
    if _remote(entry):
        raise Error(f"{id_} is on a server: there's no file to download", reason="remote")
    folder = tempfile.mkdtemp(prefix="tlon-data-")  # mode 0700
    try:
        copy = Path(folder) / "copy.sqlite3"
        copy_to(agent, entry, copy)
        stream = open(copy, "rb")  # the server closes it once it's sent
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return stream, Path(Path(entry["path"]).name)


def copy_to(agent, entry: dict, target: Path) -> None:
    """Write a consistent copy of the entry's database to the new file `target`, with SQLite's
    backup API from a read-only connection.

    A WAL database with no `-wal` is read as `immutable`, which ignores a writer that starts
    meanwhile: if the file changed during the copy, it's made again (the `-wal` is there now,
    or the write is over)."""
    path = entry["path"]
    for _ in range(COPY_TRIES):
        real, before, _ = _checked(agent, entry)
        target.unlink(missing_ok=True)
        try:
            with _open(agent, entry) as conn:
                immutable = conn.immutable
                copy = sqlite3.connect(target)
                try:
                    conn.backup(copy, progress=_give_up(path))
                finally:
                    copy.close()
        except sqlite3.Error as exc:
            if _code(exc) == sqlite3.SQLITE_FULL:
                raise OSError(errno.ENOSPC, "the disk is full") from None
            raise Unreadable(f"couldn't copy {path}: {exc}") from None
        if not immutable:  # SQLite's own locks kept it consistent
            return
        with contextlib.suppress(OSError):
            after = os.stat(real)
            if (after.st_ino, after.st_size, after.st_mtime_ns) == \
                    (before.st_ino, before.st_size, before.st_mtime_ns):
                return
    raise Unreadable(f"couldn't copy {path}: it kept changing")


def _give_up(path: str):
    """A progress handler for `backup`, which otherwise waits for a lock without end."""
    end = time.monotonic() + COPY_WAIT

    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > end:
            raise Unreadable(f"couldn't copy {path}: something kept it locked")

    return progress
