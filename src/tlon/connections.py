"""An agent's Postgres databases, on servers elsewhere: connecting one, and browsing it for apps'
Data tab (`/agents/<name>/data`).

`agent.toml` declares one with the names of its addresses (`[data.<id>]` with `url`, and
`read_url` if there is one); `vault` keeps the addresses. The agent and its apps get them as
environment variables (`environ`), and connect with a driver of their own.

**Read-only.** A server decides what a login may do, so the solid way is a login that can only
read: the tab uses `read_url` when there is one, and `probe` asks the server whether it can
write. Whichever address it uses, every session (`_reading`):

- is one `BEGIN READ ONLY` transaction, which has run a query already, so nothing in it can
  turn writing back on, and is never committed;
- runs one statement at a time (Postgres's extended protocol refuses two), which must start
  like a reading one (`READING`);
- has a time limit, on the server (`statement_timeout`) and here.

With a login that can write, functions with effects outside the transaction still run (`dblink`,
`pg_terminate_backend`): the reason to have the other login.

**Certificates.** A server whose certificate can't be verified gets no login until you accept
that (`accept_unverified` in a request). It's remembered as `certificate = "unchecked"` in
`[data.<id>]`, if it was needed, for the servers the database has then: an address on another
one asks again (`_accepted`).

**Never polled.** Asking a sleeping database (Neon's, say) wakes it, which its owner may pay for.
The list shows what the last look found (`_STATES`), and looks again only when it knows nothing,
after `STALE` seconds, or when someone opens it or asks.
"""

import contextlib
import os
import re
import secrets
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from tlon import AgentError, databases, jobs, postgres, settings, vault
from tlon.databases import (
    COUNT_BUDGET,
    MAX_ROWS,
    PAGE,
    TIMEOUT,
    Error,
    Missing,
    Refused,
    _keyword,
)
from tlon.manifest import check_title
from tlon.postgres import Address, Failed, Session, literal, quoted

READING = {"SELECT", "WITH", "VALUES", "EXPLAIN", "TABLE", "SHOW"}
STALE = 3600.0  # seconds after which the list looks at a database again
MANY = 100_000  # rows past which the server's estimate is shown instead of a count
MAX_TABLES = 1000
MARK = "TLON_DATABASE_SECRETS"  # which variables `environ` set, for a tlon started inside one
READER = "tlon_reader"
NO_ADDRESS = "Its address isn't on this machine. Enter it again to use it here."
BODY = {"title", "url", "read_url", "accept_unverified", "push"}
ASKING = {"address", "unverified", "too_big"}  # failures that aren't the server's: 400, not 502
# Types by their ids in Postgres's catalog.
BOOL, BYTEA, INTEGERS, FLOATS = 16, 17, {20, 21, 23, 26}, {700, 701}
EXACT = 2 ** 53  # past it, JSON readers round whole numbers

# Tables and views people made: not Postgres's own, a partition, or an extension's.
TABLES = """
FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition
  AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
  AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend d
                  WHERE d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass
                    AND d.objid = c.oid AND d.deptype = 'e')"""
READABLE = TABLES + """
  AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
  AND pg_catalog.has_table_privilege(c.oid, 'SELECT')"""
# Whether this login, or a role it can become, could change anything.
WRITES = f"""
WITH me AS (SELECT r.oid, r.rolsuper, r.rolname FROM pg_catalog.pg_roles r
            WHERE pg_catalog.pg_has_role(r.oid, 'MEMBER'))
SELECT NOT pg_catalog.pg_is_in_recovery() AND (
  EXISTS (SELECT 1 FROM me WHERE rolsuper OR rolname IN
          ('pg_write_all_data', 'pg_write_server_files', 'pg_execute_server_program')
          OR pg_catalog.has_database_privilege(me.oid, pg_catalog.current_database(), 'CREATE'))
  OR EXISTS (SELECT 1 FROM me, pg_catalog.pg_namespace n
             WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
               AND pg_catalog.has_schema_privilege(me.oid, n.oid, 'CREATE'))
  OR EXISTS (SELECT 1 FROM me, LATERAL (SELECT c.oid {TABLES}) t
             WHERE pg_catalog.has_table_privilege(me.oid, t.oid,
                                                  'INSERT, UPDATE, DELETE, TRUNCATE')
                OR pg_catalog.has_any_column_privilege(me.oid, t.oid, 'INSERT, UPDATE')))"""


class Changed(Error):
    """Someone else changed the database between trying it and saving it."""

    code = 409

    def __init__(self):
        super().__init__("This database was changed meanwhile. Look at it again, then try "
                         "again.", reason="changed")


class Unreachable(Error):
    """The server didn't answer, or didn't let us in."""

    code = 502


# What the agent and its apps get


def environ(agent, base: dict | None = None) -> dict[str, str]:
    """`base` (else this process's environment) with the addresses of the agent's databases,
    under the names its agent.toml gives them, and without another agent's: a tlon started by
    an agent has that agent's. One that isn't on this machine, or can't be read, is left out."""
    env = dict(os.environ if base is None else base)
    for name in env.pop(MARK, "").split(","):
        if vault.NAME.fullmatch(name):
            env.pop(name, None)
    given = []
    for entry in _remote(agent):
        for name in (entry["url"], entry["read_url"]):
            with contextlib.suppress(vault.Locked):
                if name and (value := vault.get(agent.name, name)):
                    env[name] = value
                    given.append(name)
    if given:
        env[MARK] = ",".join(given)
    return env


def _remote(agent) -> list[dict]:
    return [{"id": id_, **spec} for id_, spec in agent.data.items() if spec.get("url")]


def secrets_in(folder: Path) -> set[str]:
    """The names of secrets anywhere in a folder's agent.toml, even one that doesn't load."""
    try:
        text = (folder / "agent.toml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(re.findall(rf"{vault.PREFIX}({vault.NAME.pattern})(?![A-Z0-9_])", text))


def forget(agent: str, names: set[str]) -> list[str]:
    """Delete the addresses of an agent that's gone; the names of those that couldn't be."""
    kept = []
    for name in sorted(names):
        try:
            vault.forget(agent, name)
        except vault.Locked:
            kept.append(name)
    return kept


# Looking at one


def _failure(exc: Failed, **extra) -> Error:
    kind = Error if exc.kind in ASKING else Unreachable
    text = str(exc)
    if "." in text.split(" ")[0] or text.startswith("localhost"):  # a host's name stays as it is
        text = text if text.endswith((".", "…")) else text + "."
        return kind(text, reason=exc.kind, **extra)
    return kind(text[:1].upper() + text[1:] + ("" if text.endswith((".", "…")) else "."),
                reason=exc.kind, **extra)


def probe(address: Address, unverified: bool = False) -> dict:
    """Sign in and look: the server's version, how many tables this login can read, whether it
    could write, and how the connection is encrypted. Raises Failed."""
    with postgres.connect(address, unverified=unverified) as session:
        _begin(session)
        return {"where": address.where, "version": session.version.split(" ")[0],
                "database": session.run("SELECT pg_catalog.current_database()").one(),
                "tables": int(session.run(f"SELECT count(*) {READABLE}").one()),
                "writes": session.run(WRITES).one() == "t", "tls": session.tls}


def _begin(session: Session, seconds: float = TIMEOUT) -> None:
    """Start the read-only transaction, with a query, after which it can't be made to write."""
    session.extend(seconds + postgres.CONNECT_TIME)
    session.run("BEGIN READ ONLY")
    session.run(f"SET LOCAL statement_timeout = {int(seconds * 1000)}")
    session.run("SELECT 1")
    session.run("SAVEPOINT here")


@dataclass
class State:
    """What the last look at a database found."""

    declared: tuple[str | None, ...]  # its addresses' names and `certificate`, as looked at
    status: str = "checking"  # or "ok", "failed"
    found: dict | None = None  # `probe`'s, from the last look that worked
    error: str | None = None
    reason: str | None = None
    since: float | None = None  # when it started failing
    at: float = 0.0  # when it was last looked at (monotonic)
    busy: bool = False


_STATES: dict[tuple[str, str], State] = {}
_STATES_LOCK = threading.Lock()
_SAVING = threading.Lock()  # an address and its line in agent.toml change together


def _state(agent, entry: dict) -> State:
    """Its state (hold `_STATES_LOCK`); a new one if agent.toml says something else now."""
    key = agent.name, entry["id"]
    declared = entry["url"], entry["read_url"], entry["certificate"]
    state = _STATES.get(key)
    if state is None or state.declared != declared:
        state = _STATES[key] = State(declared)
    return state


def _starting(agent, entry: dict) -> State:
    """The state a look or a visit starts from, and reports to. If the database is changed or
    disconnected meanwhile, that one isn't its state any more, so an old address's failure
    is never shown as the new one's."""
    with _STATES_LOCK:
        return _state(agent, entry)


def _worked(state: State, found: dict | None = None) -> None:
    with _STATES_LOCK:
        state.found = found or state.found
        state.error, state.reason, state.since = None, None, None
        state.at = time.monotonic()
        # Without a look that worked there's nothing to show: the list takes one.
        state.status = "ok" if state.found else "checking"


def _broke(state: State, error: Error) -> None:
    with _STATES_LOCK:
        state.since = state.since or time.time()
        state.status, state.at = "failed", time.monotonic()
        state.error, state.reason = str(error), error.extra.get("reason")


def _address(agent, entry: dict) -> Address:
    """The address the tab reads through: the read-only one if the database has one."""
    try:
        value = vault.get(agent.name, entry["read_url"] or entry["url"])
        if value is None:
            raise Unreachable(NO_ADDRESS, reason="no_address")
        return Address.parse(value)
    except vault.Locked as exc:
        raise Unreachable(str(exc), reason="locked") from None
    except Failed as exc:
        raise _failure(exc) from None


def look(agent, entry: dict) -> None:
    """Look at a database now, and remember what was found."""
    state = _starting(agent, entry)
    try:
        found = probe(_address(agent, entry), bool(entry["certificate"]))
    except Failed as exc:
        _broke(state, _failure(exc))
    except Error as exc:
        _broke(state, exc)
    else:
        _worked(state, found)


def _look_later(agent, entry: dict, state: State) -> None:
    """`look` in the background, once at a time (`state.busy` is set)."""
    def work() -> None:
        try:
            look(agent, entry)
        except Exception as exc:  # a bug: say so, rather than look again with every list
            _broke(state, Error(f"tlon failed: {type(exc).__name__}", reason="failed"))
        finally:
            with _STATES_LOCK:
                state.busy = False

    threading.Thread(target=work, daemon=True).start()


def describe(agent, entry: dict) -> dict:
    """The database as `GET …/data` lists it, at once: a look it needs runs meanwhile."""
    with _STATES_LOCK:
        state = _state(agent, entry)
        old = state.status == "checking" or time.monotonic() - state.at > STALE
        start = old and not state.busy
        if start:
            state.busy = True
        found = state.found or {}
        login = None
        if found:
            login = "can-write" if found["writes"] else "read-only"
        shown = {"id": entry["id"], "title": entry["title"], "description": entry["description"],
                 "kind": "postgres", "path": "", "origin": "declared", "exists": True,
                 "size": None, "mtime": None, "tables": found.get("tables"),
                 "error": state.error, "status": state.status, "reason": state.reason,
                 "since": databases._iso(state.since) if state.since else None,
                 "where": found.get("where"), "version": found.get("version"),
                 "tls": found.get("tls"), "login": login,
                 "read_address": bool(entry["read_url"])}
    if start:
        _look_later(agent, entry, state)
    return shown


def check(agent, id_: str) -> dict:
    """POST …/data/<id>/check: look now, and say what was found."""
    entry = _entry(agent, id_)
    look(agent, entry)
    return describe(agent, entry)


def _entry(agent, id_: str) -> dict:
    entry = databases._entry(agent, id_)
    if not entry.get("url"):
        raise Error(f"{id_} is a file, not a connection", reason="not_remote")
    return entry


# Browsing


@contextlib.contextmanager
def _reading(agent, entry: dict, seconds: float = TIMEOUT):
    """A session that can only read (see the module's notes). What goes wrong connecting is
    remembered, for the list; what goes wrong in a query is the caller's."""
    state = _starting(agent, entry)
    try:
        session = postgres.connect(_address(agent, entry),
                                   unverified=bool(entry["certificate"]))
    except (Failed, Error) as exc:
        error = _failure(exc) if isinstance(exc, Failed) else exc
        _broke(state, error)
        raise error from None
    with session:
        try:
            _begin(session, seconds)
        except Failed as exc:
            raise _failure(exc) from None
        _worked(state)
        yield session


def _query_error(exc: Failed) -> Error:
    if exc.state in ("25006", "25001"):  # writing, or changing the transaction
        return Refused()
    if exc.state == "57014" or exc.kind == "timeout":
        return Error(f"The query ran longer than {TIMEOUT:g} seconds and was stopped.",
                     timeout=True)
    if exc.state == "42601" and "multiple commands" in str(exc):
        return Refused()
    return Error(str(exc)) if exc.kind == "server" else _failure(exc)


def _value(text: str | None, kind: int):
    """A value as JSON: whole numbers and floats as numbers, bytes as their size, the rest as
    the text Postgres gives (so `numeric` keeps every digit)."""
    if text is None:
        return None
    if kind in INTEGERS:
        number = int(text)
        return number if abs(number) <= EXACT else text
    if kind in FLOATS:
        return databases._value(float(text))
    if kind == BOOL:
        return "true" if text == "t" else "false"
    if kind == BYTEA:
        return {"blob": max(0, len(text) - 2) // 2}  # \x and two digits a byte
    return text


@dataclass
class Table:
    """A table or view: `name` as apps show it (`schema.name` outside `public`)."""

    oid: str
    name: str
    sql: str
    kind: str
    estimate: int  # the server's guess at its rows; -1 for none
    columns: list[dict]


def _tables(session: Session, only: str | None = None) -> dict[str, Table]:
    """Every table and view this login can read, by name: `public` first, tables before views.
    With `only`, just that one has its columns."""
    found = session.run(f"""
        SELECT c.oid, n.nspname, c.relname, c.relkind, c.reltuples::pg_catalog.int8 {READABLE}
        ORDER BY n.nspname <> 'public', n.nspname, c.relkind IN ('v', 'm'),
                 pg_catalog.lower(c.relname), c.relname LIMIT {MAX_TABLES}""")
    tables = {}
    for oid, schema, name, kind, estimate in found.rows:
        shown = name if schema == "public" else f"{schema}.{name}"
        if shown in tables:  # public has a table with a dot in its name
            shown = f"{quoted(schema)}.{quoted(name)}"
        tables[shown] = Table(oid, shown, f"{quoted(schema)}.{quoted(name)}",
                              "view" if kind in "vm" else "table",
                              int(estimate) if kind in "rpm" else -1, [])
    by_oid = {t.oid: t for t in tables.values() if only is None or t.name == only}
    if by_oid:
        columns = session.run("""
            SELECT a.attrelid, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod),
                   t.typcategory, a.atttypid
            FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
            WHERE a.attrelid = ANY ($1::pg_catalog.oid[]) AND a.attnum > 0
              AND NOT a.attisdropped ORDER BY a.attrelid, a.attnum""",
                              ("{" + ",".join(by_oid) + "}",))
        for oid, name, kind, category, type_id in columns.rows:
            by_oid[oid].columns.append({"name": name, "type": kind,
                                        "texty": category in ("S", "E"), "id": int(type_id)})
    return tables


def _count(session: Session, sql: str, params: tuple = (), seconds: float = 1.0) -> list | None:
    """The numbers of a counting query's rows, or None if it takes too long or fails."""
    if seconds < 0.05:
        return None
    try:
        session.run(f"SET LOCAL statement_timeout = {int(seconds * 1000)}")
        return [int(row[0]) for row in session.run(sql, params).rows]
    except Failed as exc:
        if exc.kind != "server":  # the connection is gone
            raise
        session.run("ROLLBACK TO SAVEPOINT here")
        return None


def _counts(session: Session, tables: list[Table]) -> dict[str, tuple[int | None, bool]]:
    """{name: (rows, whether that's an estimate)}, in `COUNT_BUDGET` seconds: big tables by the
    server's estimate, the rest counted together, or one by one if that fails."""
    end = time.monotonic() + COUNT_BUDGET
    counts = {t.name: (t.estimate if t.estimate >= 0 else None, True) for t in tables}
    small = [t for t in tables if t.estimate <= MANY]
    if small:
        together = _count(session, " UNION ALL ".join(
            f"(SELECT count(*) FROM {t.sql})" for t in small), seconds=COUNT_BUDGET / 2)
        for i, table in enumerate(small):
            rows = [together[i]] if together else _count(
                session, f"SELECT count(*) FROM {table.sql}",
                seconds=min(databases.COUNT_TIME, end - time.monotonic()))
            if rows:
                counts[table.name] = (rows[0], False)
    return {name: (rows, guess and rows is not None) for name, (rows, guess) in counts.items()}


def tables(agent, entry: dict) -> dict:
    """GET …/data/<id>/tables."""
    with _reading(agent, entry) as session:
        try:
            found = list(_tables(session).values())
            counts = _counts(session, found)
        except Failed as exc:
            raise _query_error(exc) from None
    return {"tables": [
        {"name": t.name, "kind": t.kind, "rows": counts[t.name][0],
         "estimated": counts[t.name][1],
         "columns": [{"name": c["name"], "type": c["type"]} for c in t.columns]}
        for t in found]}


def rows(agent, entry: dict, table: str, *, offset: int = 0, limit: int = PAGE, sort: str = "",
         desc: bool = False, text: str = "") -> dict:
    """GET …/data/<id>/rows: a page, in the order of its primary key unless sorted (Postgres
    has no order of its own, so pages could overlap). Only names read from the catalog go into
    the SQL; `text` is a parameter."""
    if not table:
        raise Error("pass the table's name as `table`")
    with _reading(agent, entry) as session:
        try:
            found = _tables(session, only=table).get(table)
            if found is None:
                raise Missing(f"{entry['id']} has no table {table!r}")
            if sort and sort not in (c["name"] for c in found.columns):
                raise Error(f"{table} has no column {sort!r}")
            key = [r[0] for r in session.run("""
                SELECT a.attname FROM pg_catalog.pg_index i,
                       LATERAL pg_catalog.unnest(i.indkey::pg_catalog.int2[])
                           WITH ORDINALITY k(n, place),
                       pg_catalog.pg_attribute a
                WHERE i.indrelid = $1::pg_catalog.oid AND i.indisprimary
                  AND a.attrelid = i.indrelid AND a.attnum = k.n
                ORDER BY k.place""", (found.oid,)).rows]
            # A blob only as its size: its bytes would be fetched for nothing.
            shown = ", ".join(f"pg_catalog.octet_length({quoted(c['name'])})"
                              if c["id"] == BYTEA else quoted(c["name"])
                              for c in found.columns)
            sql, params = f"FROM {found.sql}", ()
            if text:
                texty = [f"{quoted(c['name'])}::pg_catalog.text ILIKE $1"
                         for c in found.columns if c["texty"]]
                sql += " WHERE " + (" OR ".join(texty) or "false")
                if texty:
                    params = ("%" + re.sub(r"([\\%_])", r"\\\1", text) + "%",)
            order = [quoted(sort) + (" DESC NULLS LAST" if desc else "")] if sort else []
            order += [quoted(name) for name in key if name != sort]
            by = f" ORDER BY {', '.join(order)}" if order else ""
            page = session.run(f"SELECT {shown} {sql}{by} LIMIT {limit} OFFSET {offset}",
                               params)
            if not text and found.estimate > MANY:
                total, estimated = found.estimate, True
            else:
                counted = _count(session, f"SELECT count(*) {sql}", params, COUNT_BUDGET)
                total, estimated = counted[0] if counted else None, False
        except Failed as exc:
            raise _query_error(exc) from None
    kinds = [c["id"] for c in found.columns]
    return {"columns": [c["name"] for c in found.columns],
            "rows": [[({"blob": int(v)} if v is not None else None) if kind == BYTEA
                      else _value(v, kind) for v, kind in zip(row, kinds, strict=True)]
                     for row in page.rows],
            "total": total, "estimated": estimated}


def query(agent, entry: dict, sql: str) -> dict:
    """POST …/data/<id>/query."""
    if _keyword(sql) not in READING:
        raise Refused()
    with _reading(agent, entry) as session:
        started = time.monotonic()
        try:
            found = session.run(sql, limit=MAX_ROWS + 1)
        except Failed as exc:
            raise _query_error(exc) from None
        ms = round((time.monotonic() - started) * 1000)
    kinds = [kind for _, kind in found.columns]
    return {"columns": [name for name, _ in found.columns],
            "rows": [[_value(v, kind) for v, kind in zip(row, kinds, strict=True)]
                     for row in found.rows[:MAX_ROWS]],
            "truncated": len(found.rows) > MAX_ROWS, "ms": ms}


# Connecting


def _given(body: dict, key: str) -> Address | None:
    """An address in a request; None if it isn't there, or is empty."""
    if body.get(key) in (None, ""):
        return None
    try:
        return Address.parse(body[key])
    except Failed as exc:
        raise _failure(exc, field=key) from None


def _tried(url: Address, read_url: Address | None, unverified: bool) -> dict:
    """`probe` of both addresses, the read-only one's under `read`; an Error names the `field`
    that's wrong."""
    try:
        found = probe(url, unverified)
    except Failed as exc:
        raise _failure(exc, field="url") from None
    if read_url is None:
        return {**found, "read": None}
    try:
        read = probe(read_url, unverified)
    except Failed as exc:
        raise _failure(exc, field="read_url") from None
    if read["database"] != found["database"]:
        raise Error(f"The read-only address is for another database ({read['database']}, not "
                    f"{found['database']}).", reason="address", field="read_url")
    return {**found, "read": read}


def _flag(body: dict, key: str) -> bool:
    if not isinstance(value := body.get(key, False), bool):
        raise Error(f"`{key}` must be true or false", reason="bad_args")
    return value


def _servers(*addresses: Address | None) -> set[tuple[str, int]]:
    return {(a.host.lower(), a.port) for a in addresses if a}


def _accepted(agent, entry: dict | None, body: dict, *addresses: Address | None) -> bool:
    """Whether to connect though a certificate can't be verified: you accept it in this
    request, or did before for this database, and these are the servers it has already."""
    if _flag(body, "accept_unverified"):
        return True
    if entry is None or not entry["certificate"]:
        return False
    known = []
    for name in (entry["url"], entry["read_url"]):
        try:
            known.append(_kept(agent, name, "url") if name else None)
        except Error as exc:
            if exc.extra["reason"] == "locked":
                raise  # else it isn't on this machine: another server, for all we know
    return _servers(*addresses) <= _servers(*known)


def _doubted(found: dict, url: Address, read_url: Address | None) -> bool:
    """Whether `_tried` needed a certificate accepted."""
    return any(result["tls"] == "unverified" and not address.local
               for result, address in ((found, url), (found["read"], read_url)) if address)


def _body(body: dict, allowed: set[str]) -> None:
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise Error(f"unknown field `{unknown[0]}`", reason="bad_args")


def test(agent, body: dict) -> dict:
    """POST …/data/test: try the addresses, saving nothing. With `id`, the ones left out are
    that database's own."""
    _body(body, {"id", "url", "read_url", "accept_unverified"})
    entry = _entry(agent, body["id"]) if body.get("id") else None
    url, read_url = _pair(agent, entry, body)
    return _tried(url, read_url, _accepted(agent, entry, body, url, read_url))


def _pair(agent, entry: dict | None, body: dict) -> tuple[Address, Address | None]:
    """The addresses a database will have: those in the request, and for one that's connected
    already, its own where the request leaves one out (`read_url: null` drops it)."""
    url, read_url = _given(body, "url"), _given(body, "read_url")
    if entry is not None:
        if url is None:
            url = _kept(agent, entry["url"], "url")
        if "read_url" not in body and entry["read_url"]:
            read_url = _kept(agent, entry["read_url"], "read_url")
    if url is None:
        raise Error("Enter the database's address.", reason="address", field="url")
    return url, read_url


def _kept(agent, name: str, key: str) -> Address:
    try:
        value = vault.get(agent.name, name)
    except vault.Locked as exc:
        raise Error(str(exc), reason="locked") from None
    if value is None:
        raise Error(NO_ADDRESS, reason="no_address", field=key)
    try:
        return Address.parse(value)
    except Failed as exc:
        raise _failure(exc, field=key) from None


def _title(body: dict) -> str:
    try:
        title = check_title(body.get("title"))
    except AgentError as exc:
        raise Error(str(exc), reason="bad_args", field="title") from None
    if not title:
        raise Error("Give the database a name.", reason="bad_args", field="title")
    return title


def _names(id_: str) -> tuple[str, str]:
    """What a new database's addresses are called."""
    stem = id_.upper().replace("-", "_")
    stem = stem if stem[0].isalpha() else f"DB_{stem}"
    return f"{stem}_DATABASE_URL", f"{stem}_DATABASE_READ_URL"


def _used(agent, but: str | None = None) -> set[str]:
    """The secrets the agent's databases name, except the one called `but`."""
    return {name for entry in _remote(agent) if entry["id"] != but
            for name in (entry["url"], entry["read_url"]) if name}


def connect(agent, body: dict) -> dict:
    """POST …/data: connect a new database. It must answer first; then its addresses are saved,
    and agent.toml gets its `[data.<id>]`, as one commit."""
    _body(body, BODY)
    title = _title(body)
    url, read_url = _pair(agent, None, body)
    found = _tried(url, read_url, _accepted(agent, None, body))
    with _SAVING:
        agent = _again(agent)
        taken, base, n = {e["id"] for e in databases._entries(agent)}, databases.slug(title)[:60], 1
        base = id_ = base.strip("-")
        while id_ in taken or _used(agent) & set(_names(id_)):
            n += 1
            id_ = f"{base}-{n}"
        names = _names(id_)
        entry = {"id": id_, "title": title, "description": "", "url": names[0],
                 "read_url": names[1] if read_url else None,
                 "certificate": databases.UNCHECKED if _doubted(found, url, read_url) else None}
        lines = [f"[data.{id_}]", f"title = {jobs.toml_string(title)}",
                 f'url = "{vault.PREFIX}{names[0]}"']
        if read_url:
            lines.append(f'read_url = "{vault.PREFIX}{names[1]}"')
        if entry["certificate"]:
            lines.append(f'certificate = "{entry["certificate"]}"')

        def add(text: str) -> str:
            split, eol = jobs.split_lines(text.rstrip() + "\n")
            return eol.join([*split, *lines, ""])

        return _saved(agent, entry, (url, read_url), found, add, "connect", body)


def update(agent, id_: str, body: dict) -> dict:
    """PUT …/data/<id>: change a connected database's addresses or name. What's left out stays;
    `read_url: null` drops the read-only one. A new name alone doesn't ask the server."""
    _body(body, BODY)
    entry = _entry(agent, id_)
    title = _title(body) if "title" in body else entry["title"]
    pair, found = (None, None), None
    read_name, certificate = entry["read_url"], entry["certificate"]
    _flag(body, "push")
    if _flag(body, "accept_unverified") or body.get("url") or "read_url" in body:
        pair = _pair(agent, entry, body)
        found = _tried(*pair, _accepted(agent, entry, body, *pair))
        certificate = databases.UNCHECKED if _doubted(found, *pair) else None
    with _SAVING:
        agent = _again(agent)
        before, entry = entry, _entry(agent, id_)
        if any(entry[key] != before[key] for key in ("url", "read_url", "certificate")) \
                or (found and _pair(agent, entry, body) != pair):
            raise Changed()
        if found:
            read_name = None
            if pair[1]:
                read_name, n = entry["read_url"] or _names(id_)[1], 1
                while read_name in _used(agent, id_) | {entry["url"]}:
                    n += 1
                    read_name = _names(f"{id_}-{n}")[1]
        changed = {}
        if title != entry["title"]:
            changed["title"] = title
        if read_name != entry["read_url"]:
            changed["read_url"] = f"{vault.PREFIX}{read_name}" if read_name else None
        if certificate != entry["certificate"]:
            changed["certificate"] = certificate
        dropped = entry["read_url"] if not read_name else None
        entry = {**entry, "title": title, "read_url": read_name, "certificate": certificate}

        def edit(text: str) -> str:
            split, eol = jobs.split_lines(text)
            for key, value in changed.items():
                _set(split, id_, key, value)
            return eol.join(split)

        result = _saved(agent, entry, pair, found, edit if changed else None, "update", body)
        if dropped:
            forget(agent.name, {dropped} - _used(agent, id_))
        return result


def disconnect(agent, id_: str) -> dict:
    """DELETE …/data/<id>: forget its addresses and take it out of agent.toml. The database
    itself, and any login tlon made there, stay."""
    with _SAVING:
        agent = _again(agent)
        entry = _entry(agent, id_)
        names = {entry["url"], entry["read_url"]} - {None} - _used(agent, id_)
        try:  # a locked Keychain couldn't delete them either: stop before anything changes
            for name in names:
                vault.get(agent.name, name)
        except vault.Locked as exc:
            raise Error(str(exc), reason="locked") from None

        def drop(text: str) -> str:
            split, eol = jobs.split_lines(text)
            for key in ("title", "description", "certificate", "read_url", "url"):
                _set(split, id_, key, None)
            start = settings._table_header(split, f"data.{id_}")
            if start is not None:  # it keeps comments, which go with it
                _, _, end = settings._region(split, start)
                while end > start + 1 and split[end - 1].strip().startswith("#"):
                    end -= 1  # those just above the next table are its own
                del split[start:end]
            return eol.join(split)

        result = settings.edit(agent.name, agent.path, _checked(drop, {id_: None}),
                               f"{agent.name}: disconnect the {entry['title']} database")
        forget(agent.name, names)
        with _STATES_LOCK:
            _STATES.pop((agent.name, id_), None)
        return result


def _again(agent):
    """The agent as its agent.toml is now that nothing else here changes it."""
    from tlon import manifest

    try:
        return manifest.load(agent.path)
    except AgentError as exc:
        raise Error(str(exc), reason="invalid") from None


def _set(lines: list[str], id_: str, key: str, value: str | None) -> None:
    if settings._table_header(lines, f"data.{id_}") is None:
        if value is None:
            return
        raise settings.Unsafe(None, f"agent.toml has no [data.{id_}] table tlon can edit; edit "
                                    "it by hand")
    settings._set_tabled(lines, None, f"data.{id_}", key, value)


def _checked(change, expected: dict):
    """`change`, checked by parsing its result: only `[data.<id>]`'s `expected` keys may differ
    (None: the whole table goes)."""
    def checked(text: str) -> str:
        new = change(text)
        wanted = tomllib.loads(text)
        data = wanted.setdefault("data", {})
        for id_, keys in expected.items():
            if keys is None:
                data.pop(id_, None)
                continue
            table = data.setdefault(id_, {})
            for key, value in keys.items():
                if value is None:
                    table.pop(key, None)
                else:
                    table[key] = value
        try:
            after = tomllib.loads(new)
        except tomllib.TOMLDecodeError:
            after = {}
        after.setdefault("data", {})
        if after != wanted:
            raise AgentError("couldn't edit agent.toml safely; edit it by hand")
        return new

    return checked


def _saved(agent, entry: dict, pair: tuple[Address | None, Address | None],
           found: dict | None, change, verb: str, body: dict) -> dict:
    """Save the addresses, then agent.toml (if `change`s), putting back the addresses there
    were if that can't be saved; the database as the list shows it, and the commit. `found`:
    what trying it gave, None if it wasn't tried."""
    push = _flag(body, "push")
    before: dict[str, str | None] = {}
    try:
        for name, address in zip((entry["url"], entry["read_url"]), pair, strict=True):
            if name and address:
                before[name] = vault.get(agent.name, name)
                vault.put(agent.name, name, address.url())
        result = {"committed": False, "sha": None, "short": None, "pushed": False,
                  "push_error": None}
        if change:
            keys = {"title": entry["title"], "url": f"{vault.PREFIX}{entry['url']}",
                    "read_url": f"{vault.PREFIX}{entry['read_url']}" if entry["read_url"]
                    else None, "certificate": entry["certificate"]}
            result = settings.edit(agent.name, agent.path, _checked(change, {entry["id"]: keys}),
                                   f"{agent.name}: {verb} the {entry['title']} database", push)
    except BaseException as exc:
        for name, value in before.items():
            with contextlib.suppress(vault.Locked):
                if value is None:
                    vault.forget(agent.name, name)
                else:
                    vault.put(agent.name, name, value)
        if isinstance(exc, vault.Locked):
            raise Error(str(exc), reason="locked") from None
        raise
    if found:  # it was tried: what was known, and looks still running, are about the old one
        with _STATES_LOCK:
            _STATES.pop((agent.name, entry["id"]), None)
        _worked(_starting(agent, entry), found["read"] or found)
    return {"database": describe(agent, entry), **result}


# Making a read-only login


def make_reader(agent, body: dict) -> dict:
    """POST …/data/reader: make a login that can only read, with the address given. With
    `dry_run`, only the SQL that would run (`sql`, its password left out); else the new login's
    address too (`read_url`), tried and working. Nothing is saved here."""
    _body(body, {"id", "url", "dry_run", "accept_unverified"})
    entry = _entry(agent, body["id"]) if body.get("id") else None
    url, _ = _pair(agent, entry, {"url": body.get("url"), "read_url": None})
    dry = _flag(body, "dry_run")
    accepted = _accepted(agent, entry, body, url)
    password = secrets.token_urlsafe(24)
    try:
        with postgres.connect(url, unverified=accepted) as session:
            session.extend(30)
            session.run("BEGIN")
            role, statements = _reader_sql(session, url)
            shown = ";\n".join([statements[0].replace("$PASSWORD", "'(a new random password)'"),
                                *statements[1:]]) + ";"
            if dry:
                return {"sql": shown, "role": role}
            for sql in statements:
                session.run(sql.replace("$PASSWORD", literal(password)))
            user = role
            me = session.run("SELECT current_user").one()
            if me and url.user.startswith(f"{me}."):  # a pooler's `user.project`
                user = role + url.user[len(me):]
            session.run("COMMIT")
    except Failed as exc:
        exc = Failed(str(exc).replace(password, "…"), exc.kind, exc.state)
        if exc.state == "42501":
            raise Error("This address isn't allowed to make a login "
                        f"({exc}). Make one where you manage the database, and paste its "
                        "address.", reason="not_allowed", field="url") from None
        raise _failure(exc, field="url") from None
    reader = url.login(user, password)
    try:
        found = probe(reader, accepted)
    except Failed as exc:
        raise Error(f"The login {role} was made, but its address didn't work: {exc}. You can "
                    "remove it with DROP OWNED BY and DROP ROLE.", reason=exc.kind,
                    field="read_url") from None
    return {"sql": shown, "role": role, "read_url": reader.url(), "read": found}


def _reader_sql(session: Session, url: Address) -> tuple[str, list[str]]:
    """The new login's name, and the statements that make it: it may read every table this
    login may let others read, and the ones it makes later."""
    taken = {r[0] for r in session.run("SELECT rolname FROM pg_catalog.pg_roles").rows}
    role, n = READER, 1
    while role in taken:
        n += 1
        role = f"{READER}_{n}"
    who = quoted(role)
    database = session.run("SELECT pg_catalog.current_database()").one()
    statements = [f"CREATE ROLE {who} LOGIN PASSWORD $PASSWORD",
                  f"GRANT CONNECT ON DATABASE {quoted(database)} TO {who}",
                  f"ALTER ROLE {who} SET default_transaction_read_only = on"]
    found = session.run(f"""
        SELECT n.nspname, c.relname, pg_catalog.pg_has_role(c.relowner, 'USAGE'),
               pg_catalog.has_schema_privilege('public', n.oid, 'USAGE'),
               pg_catalog.has_schema_privilege(n.oid, 'CREATE') {TABLES}
          AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
        UNION ALL
        SELECT n.nspname, NULL, true, pg_catalog.has_schema_privilege('public', n.oid, 'USAGE'),
               pg_catalog.has_schema_privilege(n.oid, 'CREATE')
        FROM pg_catalog.pg_namespace n WHERE n.nspname = 'public'
        ORDER BY 1, 2""")
    schemas: dict[str, dict] = {}
    for name, table, mine, open_, creates in found.rows:
        schema = schemas.setdefault(name, {"mine": [], "others": 0, "open": open_ == "t",
                                           "creates": creates == "t"})
        if mine != "t":
            schema["others"] += 1
        elif table is not None:
            schema["mine"].append(table)
    for name, schema in schemas.items():
        if not schema["mine"] and not schema["creates"]:
            continue
        where = quoted(name)
        if not schema["open"]:
            statements.append(f"GRANT USAGE ON SCHEMA {where} TO {who}")
        if schema["others"]:
            statements += [f"GRANT SELECT ON {where}.{quoted(t)} TO {who}"
                           for t in schema["mine"]]
        else:
            statements.append(f"GRANT SELECT ON ALL TABLES IN SCHEMA {where} TO {who}")
        if schema["creates"]:
            statements.append(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {where} "
                              f"GRANT SELECT ON TABLES TO {who}")
    return role, statements
