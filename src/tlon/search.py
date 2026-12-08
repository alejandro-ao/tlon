"""Full-text search over the conversations tlon started.

An SQLite index at `<tlon home>/.cache/search.db` holds one row per searchable piece of a
conversation: your messages, the agent's notes and replies, its tool calls (title and command)
and their output, and the conversation's title. Only sessions in tlon's run history are
indexed. Each search first brings the index up to date: a session is parsed again only when its
file (path, mtime, size) or its runs changed, and sessions whose file vanished are dropped.

FTS5 does the matching and bm25 the ranking when SQLite has it; otherwise a LIKE scan finds
candidates and Python checks them. Either way snippets and highlights come from the same
tokenizer here, so they are plain text with offsets, never HTML.
"""

import functools
import json
import math
import re
import sqlite3
import threading
import time
import unicodedata
from datetime import UTC, date, datetime
from pathlib import Path

from tlon import harnesses, paths, registry, runs, status, threads, titles

SCHEMA = 2
SNIPPET = 160  # characters of a snippet
OUTPUT_HEAD, OUTPUT_TAIL = 1000, 3000  # characters of a tool's output that are indexed
ARGS_LIMIT = 1000  # characters of a tool call's command or arguments that are indexed
MISSING_RECHECK = 30  # seconds before looking again for a session file that wasn't there
HITS_PER_CONVERSATION = 3
TITLE_MATCHES = 5

# How much a match counts, by piece kind (it multiplies bm25): titles first, then your
# messages, then the agent's words, its tool calls, and last their output.
WEIGHTS = {"title": 10.0, "user": 4.0, "reply": 2.0, "note": 2.0, "tool": 1.0,
           "tool_output": 0.5}
RECENCY = 0.2  # a piece from today scores up to 20% more; the boost halves after a week
AGENT_PIECES = ("reply", "note", "tool", "tool_output")
NO_OUTPUT = ("read", "write")  # file contents, not worth indexing

_LOCK = threading.RLock()  # one indexer at a time in this process; SQLite guards the rest


class QueryError(ValueError):
    """A filter with a value that can't mean anything (a bad date, `from:someone`)."""


def db_file() -> Path:
    return paths.cache_dir() / "search.db"


@functools.cache
def fts5_available() -> bool:
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        return True
    except sqlite3.Error:
        return False


# Tokens: the same rules as FTS5's unicode61 tokenizer with remove_diacritics, so the matches
# Python highlights are the ones SQLite found.

TOKEN = re.compile(r"[^\W_]+")


def fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    return [fold(t) for t in TOKEN.findall(text)]


# Queries


FILTERS = ("agent", "from", "after", "before", "in", "is", "kind")
WORD = re.compile(r'"([^"]*)"?|(\S+)')


class Term:
    """A word or quoted phrase: its folded tokens, matched in order; `prefix` lets the last
    one be the start of a word (the word you're still typing)."""

    def __init__(self, words: list[str], prefix: bool = False):
        self.words, self.prefix = words, prefix

    def fts(self) -> str:
        return '"' + " ".join(self.words) + '"' + ("*" if self.prefix else "")

    def __repr__(self):
        return f"Term({self.words!r}, prefix={self.prefix})"


class Query:
    def __init__(self, text: str = ""):
        self.text = text
        self.terms: list[Term] = []
        self.agent: str | None = None
        self.sender: str | None = None  # me or agent
        self.after: float | None = None
        self.before: float | None = None
        self.tools = False
        self.failed = False
        self.kind: str | None = None  # chat or run

    @property
    def filtered(self) -> bool:
        return any((self.agent, self.sender, self.after is not None, self.before is not None,
                    self.tools, self.failed, self.kind))

    def filters(self) -> dict:
        found = {"agent": self.agent, "from": self.sender, "after": _day(self.after),
                 "before": _day(self.before), "in": "tools" if self.tools else None,
                 "is": "failed" if self.failed else None, "kind": self.kind}
        return {k: v for k, v in found.items() if v is not None}


def _day(stamp: float | None) -> str | None:
    return None if stamp is None else datetime.fromtimestamp(stamp).date().isoformat()


def _start_of(value: str, name: str) -> float:
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise QueryError(f"`{name}:` needs a date like 2026-12-01, not {value!r}") from None
    return datetime(day.year, day.month, day.day).astimezone().timestamp()  # local midnight


def parse(text: str) -> Query:
    """Free text, `"exact phrases"` and filters (`agent:`, `from:me|agent`, `after:` and
    `before:` dates, `in:tools`, `is:failed`, `kind:chat|run`). Anything else is text."""
    query = Query(text)
    found = list(WORD.finditer(text))
    for n, match in enumerate(found):
        phrase, word = match.group(1), match.group(2)
        if phrase is not None:
            words = tokens(phrase)
            if words:
                query.terms.append(Term(words))
            continue
        key, colon, value = word.partition(":")
        key = key.lower()
        if colon and value and key in FILTERS:
            _filter(query, key, value)
            continue
        words = tokens(word)
        if words:
            # The last word, still being typed, also matches longer words.
            last = n == len(found) - 1 and not text[-1:].isspace()
            query.terms.append(Term(words, prefix=last))
    return query


def _filter(query: Query, key: str, value: str) -> None:
    low = value.lower()
    if key == "agent":
        query.agent = value
    elif key == "from":
        if low not in ("me", "agent"):
            raise QueryError("`from:` is `from:me` or `from:agent`")
        query.sender = low
    elif key == "after":
        query.after = _start_of(value, "after")
    elif key == "before":
        query.before = _start_of(value, "before")
    elif key == "in":
        if low not in ("tools", "tool"):
            raise QueryError("`in:` is `in:tools` (include what tools returned)")
        query.tools = True
    elif key == "is":
        if low != "failed":
            raise QueryError("`is:` is `is:failed`")
        query.failed = True
    elif key == "kind":
        if low not in ("chat", "run"):
            raise QueryError("`kind:` is `kind:chat` or `kind:run`")
        query.kind = low


# Matching, snippets and highlights


def spans(text: str, terms: list[Term]) -> list[tuple[int, int]]:
    """Where the terms occur in `text`, as sorted, merged (start, end) character offsets."""
    if not terms:
        return []
    found_tokens = [(m.start(), m.end(), fold(m.group())) for m in TOKEN.finditer(text)]
    found = []
    for term in terms:
        n, words = len(term.words), term.words
        for i in range(len(found_tokens) - n + 1):
            if all(found_tokens[i + j][2] == words[j] for j in range(n - 1)):
                last = found_tokens[i + n - 1][2]
                if last == words[-1] or (term.prefix and last.startswith(words[-1])):
                    found.append((found_tokens[i][0], found_tokens[i + n - 1][1]))
    merged: list[list[int]] = []
    for start, end in sorted(found):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(a, b) for a, b in merged]


def marks(text: str, terms: list[Term]) -> list[list[int]]:
    """Where the terms occur in `text`, in UTF-16 code units (see `snippet`)."""
    return [[_utf16(text, s), _utf16(text, e)] for s, e in spans(text, terms)]


def _utf16(text: str, index: int) -> int:
    """A string index as JavaScript counts it (UTF-16 code units)."""
    return len(text[:index].encode("utf-16-le")) // 2


def snippet(text: str, terms: list[Term], size: int = SNIPPET) -> tuple[str, list[list[int]]]:
    """About `size` characters of `text` around its first match, on one line, and where the
    matches are in it: [[start, end], …] in UTF-16 code units, so `snippet.slice(start, end)`
    in JavaScript is the matched text."""
    flat = " ".join(text.split())
    found = spans(flat, terms)
    if len(flat) <= size:
        start, end = 0, len(flat)
    else:
        first = found[0][0] if found else 0
        start = max(0, first - size // 3)
        if start:
            space = flat.rfind(" ", 0, start + 1)
            start = space + 1 if space >= 0 and first - space < size // 2 else start
        end = min(len(flat), start + size)
        if end < len(flat):
            space = flat.rfind(" ", start, end)
            last = next((e for s, e in found if s >= first), 0)
            end = space if space > max(start, last) else end
    lead = "…" if start else ""
    shown = lead + flat[start:end].strip() + ("…" if end < len(flat) else "")
    shift = len(lead) - start - (len(flat[start:end]) - len(flat[start:end].lstrip()))
    highlights = []
    for s, e in found:
        if e <= start or s >= end:
            continue
        a, b = max(s, start) + shift, min(e, end) + shift
        highlights.append([_utf16(shown, a), _utf16(shown, b)])
    return shown, highlights


# The index


def _connect() -> sqlite3.Connection:
    file = db_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(file, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _version() -> str:
    return f"{SCHEMA}:{'fts5' if fts5_available() else 'like'}"


def _create(conn: sqlite3.Connection) -> None:
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE 'pieces_fts_%'").fetchall():
        conn.execute(f'DROP TABLE IF EXISTS "{name}"')
    conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY, agent TEXT, harness TEXT, file TEXT, mtime_ns INTEGER,
            size INTEGER, fingerprint TEXT, checked REAL, auto_title TEXT, title TEXT,
            last_ts REAL);
        CREATE TABLE pieces (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, agent TEXT, run_id TEXT,
            turn INTEGER, kind TEXT NOT NULL, call_id TEXT, item_id TEXT, tool_title TEXT,
            at TEXT, ts REAL, text TEXT NOT NULL);
        CREATE INDEX pieces_session ON pieces (session_id);
        CREATE INDEX pieces_ts ON pieces (ts);
    """)
    if fts5_available():
        conn.execute("CREATE VIRTUAL TABLE pieces_fts USING fts5(text, "
                     "tokenize = 'unicode61 remove_diacritics 2')")
    conn.execute("INSERT INTO meta VALUES ('version', ?)", (_version(),))
    conn.commit()


def open_index() -> sqlite3.Connection:
    """A connection to the index, created (or rebuilt, if it's from another schema version or
    unreadable) as needed. Each caller gets its own connection."""
    with _LOCK:
        for attempt in (1, 2):
            conn = _connect()
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                                        "AND name = 'meta'").fetchone()
                row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone() \
                    if has_meta else None
                if row is None or row[0] != _version():
                    _create(conn)
                return conn
            except sqlite3.DatabaseError:
                conn.close()
                if attempt == 2:
                    raise
                for suffix in ("", "-wal", "-shm"):  # unreadable: start over
                    Path(f"{db_file()}{suffix}").unlink(missing_ok=True)
    raise AssertionError("unreachable")


def _sessions(history: list[dict]) -> dict[str, list[dict]]:
    """Runs grouped by harness session, in start order."""
    groups: dict[str, list[dict]] = {}
    for run in history:
        if run.get("session_id"):
            groups.setdefault(run["session_id"], []).append(run)
    return groups


def conversation(group: list[dict], now: datetime) -> dict:
    """What a search result says about its conversation, from its runs."""
    first = group[0]
    summaries = [status.run_summary(r, now, read_log=False) for r in group]
    last = summaries[-1]
    return {"agent": first.get("agent"), "harness": first.get("harness"),
            "kind": "chat" if first.get("mode") == "chat" else "run", "job": first.get("job"),
            "started_at": first["started_at"], "last_at": last["ended_at"] or last["started_at"],
            "last_status": last["status"],
            "live": any(s["status"] == "running" for s in summaries),
            "run_starts": [r["started_at"] for r in group]}


def _file_of(harness_name: str, session_id: str, stored: str | None) -> Path | None:
    if stored and Path(stored).is_file():
        return Path(stored)
    harness = harnesses.ADAPTERS.get(harness_name or "")
    return harness.session_file(session_id) if harness else None


def _run_for(at: str | None, group: list[dict]) -> str:
    """The run a turn belongs to: the last one that started before it."""
    when = threads.seconds(at)
    found = group[0]["run_id"]
    for run in group:
        start = threads.seconds(run["started_at"])
        if when is not None and start is not None and start <= when + 1:
            found = run["run_id"]
    return found


def _capped(text: str) -> str:
    if len(text) <= OUTPUT_HEAD + OUTPUT_TAIL:
        return text
    return f"{text[:OUTPUT_HEAD]}\n…\n{text[-OUTPUT_TAIL:]}"


def tool_text(call: dict) -> str:
    """What a tool call is searched by: its title, and its command or arguments."""
    title, args, kind = call.get("title") or "", call.get("args") or {}, call.get("kind")
    if kind == "shell":
        command = next((args[k] for k in ("command", "cmd") if isinstance(args.get(k), str)), "")
        extra = command.strip()[:ARGS_LIMIT]
    elif kind in ("read", "write", "edit"):
        extra = call.get("path") or ""
    else:
        values = [v.strip()[:300] for k, v in args.items()
                  if k != "description" and isinstance(v, str) and v.strip()]
        extra = " · ".join(values)[:ARGS_LIMIT]
    return title if not extra or extra in title else f"{title}\n{extra}"


def pieces_of(turns: list[dict], group: list[dict]) -> list[dict]:
    """A conversation's searchable pieces, by turn."""
    found = []
    for turn in turns:
        run_id = _run_for(turn["started_at"], group)

        def add(kind, text, at, item_id, call_id=None, tool_title=None, turn=turn,
                run_id=run_id):
            if text and text.strip():
                found.append({"run_id": run_id, "turn": turn["index"], "kind": kind,
                              "call_id": call_id, "item_id": item_id, "tool_title": tool_title,
                              "at": at, "text": text})

        def said(item):
            names = " ".join(f["name"] for f in item.get("attachments") or [])
            return "\n".join(t for t in (item.get("text") or "", names) if t)

        if turn["user"]:
            add("user", said(turn["user"]), turn["user"]["at"], turn["user"]["id"])
        for item in turn["work"]:
            if item["type"] == "steer":
                add("user", said(item), item["at"], item["id"])
            elif item["type"] == "text":
                add("note", item["text"], item["at"], item["id"])
            elif item["type"] == "tool":
                add("tool", tool_text(item), item["at"], item["id"], item["call_id"],
                    item["title"])
                if item["kind"] not in NO_OUTPUT and "image" not in item:
                    add("tool_output", _capped(item.get("output") or ""),
                        item.get("ended_at") or item["at"], item["id"], item["call_id"],
                        item["title"])
        if turn["reply"]:
            add("reply", turn["reply"]["text"], turn["reply"]["at"], turn["reply"]["id"])
    return found


def _insert(conn: sqlite3.Connection, session_id: str, agent: str | None, piece: dict) -> None:
    cursor = conn.execute(
        "INSERT INTO pieces (session_id, agent, run_id, turn, kind, call_id, item_id, "
        "tool_title, at, ts, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, agent, piece.get("run_id"), piece.get("turn"), piece["kind"],
         piece.get("call_id"), piece.get("item_id"), piece.get("tool_title"), piece.get("at"),
         threads.seconds(piece.get("at")) if piece.get("at") else piece.get("ts"),
         piece["text"]))
    if fts5_available():
        conn.execute("INSERT INTO pieces_fts (rowid, text) VALUES (?, ?)",
                     (cursor.lastrowid, piece["text"]))


def _delete(conn: sqlite3.Connection, session_id: str, kinds: str = "messages") -> None:
    """Remove a session's message pieces, or its title (`kinds="title"`)."""
    where = "kind = 'title'" if kinds == "title" else "kind != 'title'"
    if fts5_available():
        conn.execute(f"DELETE FROM pieces_fts WHERE rowid IN (SELECT id FROM pieces "
                     f"WHERE session_id = ? AND {where})", (session_id,))
    conn.execute(f"DELETE FROM pieces WHERE session_id = ? AND {where}", (session_id,))


def _forget(conn: sqlite3.Connection, session_id: str) -> None:
    _delete(conn, session_id)
    _delete(conn, session_id, "title")
    conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))


def sync(conn: sqlite3.Connection | None = None, history: list[dict] | None = None) -> dict:
    """Bring the index up to date with the run history and the session files; returns each
    conversation's details (see `conversation`) by session id."""
    own = conn is None
    conn = conn or open_index()
    history = runs.history() if history is None else history
    now = datetime.now(UTC)
    groups = _sessions(history)
    details = {sid: conversation(group, now) for sid, group in groups.items()}
    custom = titles.custom()
    known_agents = registry.load()
    try:
        with _LOCK:
            stored = {row["session_id"]: row for row in conn.execute("SELECT * FROM sessions")}
            conn.execute("BEGIN IMMEDIATE")
            for session_id in stored.keys() - groups.keys():
                _forget(conn, session_id)
            for session_id, group in groups.items():
                _sync_one(conn, session_id, group, details[session_id],
                          stored.get(session_id), custom, known_agents)
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    return details


def _sync_one(conn, session_id: str, group: list[dict], detail: dict, row, custom: dict,
              known_agents: dict) -> None:
    """Index one conversation again if its file or its runs changed, and keep its title
    piece in step with its title."""
    agent = detail["agent"]
    root = known_agents.get(agent or "")
    fingerprint = json.dumps([detail["run_starts"], detail["live"], str(root or "")])
    stamp = time.time()
    if row is None:
        conn.execute("INSERT INTO sessions (session_id, agent, harness, auto_title, title) "
                     "VALUES (?, ?, ?, '', '')", (session_id, agent, detail["harness"]))
        row = {"file": None, "mtime_ns": None, "size": None, "fingerprint": None,
               "checked": None, "auto_title": "", "title": "", "last_ts": None}
    auto_title, last_ts, changed = row["auto_title"], row["last_ts"], False
    recently = row["checked"] is not None and stamp - row["checked"] < MISSING_RECHECK
    if row["file"] or row["fingerprint"] != fingerprint or not recently or detail["live"]:
        # (A session with no file that was looked for moments ago isn't looked for again.)
        file = _file_of(detail["harness"], session_id, row["file"])
        try:
            info = file.stat() if file else None
        except OSError:
            info = None
        if info is None:
            changed = bool(row["file"]) or row["fingerprint"] != fingerprint
            if changed:
                _delete(conn, session_id)
            auto_title = titles.automatic(group[0])
            last_ts = threads.seconds(detail["last_at"])
            conn.execute("UPDATE sessions SET file = NULL, mtime_ns = NULL, size = NULL, "
                         "fingerprint = ?, checked = ?, auto_title = ?, last_ts = ? "
                         "WHERE session_id = ?",
                         (fingerprint, stamp, auto_title, last_ts, session_id))
        elif (str(file), info.st_mtime_ns, info.st_size, fingerprint) != (
                row["file"], row["mtime_ns"], row["size"], row["fingerprint"]):
            changed = True
            messages, pieces = _read(file, detail, group, root)
            _delete(conn, session_id)
            for piece in pieces:
                _insert(conn, session_id, agent, piece)
            prompt = titles.first_line(group[0].get("prompt"))
            auto_title = titles.automatic(group[0], "" if prompt else titles.opening(messages))
            times = [t for t in (threads.seconds(p["at"]) for p in pieces) if t is not None]
            last_ts = max(times) if times else threads.seconds(detail["last_at"])
            conn.execute("UPDATE sessions SET file = ?, mtime_ns = ?, size = ?, "
                         "fingerprint = ?, checked = ?, auto_title = ?, last_ts = ? "
                         "WHERE session_id = ?",
                         (str(file), info.st_mtime_ns, info.st_size, fingerprint, stamp,
                          auto_title, last_ts, session_id))
    title = custom.get(session_id) or auto_title or "-"
    if changed or title != row["title"]:
        _delete(conn, session_id, "title")
        _insert(conn, session_id, agent, {"kind": "title", "text": title, "ts": last_ts})
        conn.execute("UPDATE sessions SET title = ? WHERE session_id = ?", (title, session_id))


def _read(file: Path, detail: dict, group: list[dict], root) -> tuple[list[dict], list[dict]]:
    """A session file's messages and pieces, grouped into turns exactly as the thread route
    groups them, so a piece's turn is an index into the thread's `turns`. A file that can't be
    read or parsed has none."""
    try:
        text = file.read_text(encoding="utf-8", errors="replace")
        messages = harnesses.ADAPTERS[detail["harness"]].messages(text)
        turns = threads.turns(messages, Path(root) if root else None, detail["live"],
                              detail["run_starts"], limit=None)
        return messages, pieces_of(turns, group)
    except Exception:  # a broken session mustn't break search for every other one
        return [], []


# Searching


def _sql_filters(query: Query, sessions: list[str] | None, kinds: tuple[str, ...]):
    where, args = [f"p.kind IN ({', '.join('?' * len(kinds))})"], list(kinds)
    if query.agent:
        where.append("p.agent = ?")
        args.append(query.agent)
    if query.after is not None:
        where.append("p.ts >= ?")
        args.append(query.after)
    if query.before is not None:
        where.append("p.ts < ?")
        args.append(query.before)
    if sessions is not None:
        where.append("p.session_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sessions))
    return " AND ".join(where), args


def _boost(ts: float | None, now: float) -> float:
    if ts is None:
        return 1.0
    weeks = max(now - ts, 0) / (7 * 86400)
    return 1.0 + RECENCY / (1.0 + weeks)


def _matches(conn, query: Query, sessions: list[str] | None,
             kinds: tuple[str, ...]) -> list[tuple[int, str, str, float]]:
    """Every matching piece: (id, session_id, kind, score), best first."""
    where, args = _sql_filters(query, sessions, kinds)
    now = time.time()
    rows: list = []
    if not query.terms:  # filters alone: newest first
        rows = conn.execute(f"SELECT p.id, p.session_id, p.kind, p.ts FROM pieces p "
                            f"WHERE {where} ORDER BY p.ts DESC", args).fetchall()
        return [(r[0], r[1], r[2], r[3] or 0.0) for r in rows]
    if fts5_available():
        expression = " ".join(t.fts() for t in query.terms)
        try:
            rows = conn.execute(
                f"SELECT p.id, p.session_id, p.kind, p.ts, bm25(pieces_fts) "
                f"FROM pieces_fts JOIN pieces p ON p.id = pieces_fts.rowid "
                f"WHERE pieces_fts MATCH ? AND {where}", [expression, *args]).fetchall()
            scored = [(r[0], r[1], r[2], -r[4] * WEIGHTS[r[2]] * _boost(r[3], now))
                      for r in rows]
            return sorted(scored, key=lambda r: r[3], reverse=True)
        except sqlite3.OperationalError:
            pass  # shouldn't happen with quoted terms; the scan below still answers
    likes = []
    for term in query.terms:
        word = max(term.words, key=len)
        likes.append("p.text LIKE ? ESCAPE '\\'")
        args.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    rows = conn.execute(f"SELECT p.id, p.session_id, p.kind, p.ts, p.text FROM pieces p "
                        f"WHERE {where} AND {' AND '.join(likes)}", args).fetchall()
    scored = []
    for r in rows:
        found = [spans(r[4], [t]) for t in query.terms]
        if all(found):
            hits = sum(len(f) for f in found)
            scored.append((r[0], r[1], r[2],
                           WEIGHTS[r[2]] * (1 + math.log(hits)) * _boost(r[3], now)))
    return sorted(scored, key=lambda r: r[3], reverse=True)


def _allowed(query: Query, details: dict) -> list[str] | None:
    """Session ids that pass the conversation filters (kind, is:failed), or None for all."""
    if not query.kind and not query.failed:
        return None
    return [sid for sid, d in details.items()
            if (not query.kind or d["kind"] == query.kind)
            and (not query.failed or d["last_status"] in ("failed", "lost"))]


def search(text: str, limit: int = 20, offset: int = 0, group: str = "message",
           agent: str | None = None) -> dict:
    """Search every conversation tlon started. `group` is `message` (one result per matching
    piece) or `conversation` (results grouped by conversation, with their top hits)."""
    started = time.monotonic()
    query = parse(text)
    if agent:
        query.agent = agent
    if group not in ("message", "conversation"):
        raise QueryError("`group` is `message` or `conversation`")
    custom = titles.custom()
    conn = open_index()
    try:
        details = sync(conn)
        result = {"query": text, "filters": query.filters(), "group": group, "limit": limit,
                  "offset": offset, "engine": "fts5" if fts5_available() else "like",
                  "total_messages": 0, "total_conversations": 0, "tool_output_matches": 0,
                  "title_matches": [], "results": []}
        if not query.terms and not query.filtered:
            result["took_ms"] = _took(started)
            return result
        allowed = _allowed(query, details)
        kinds = {"me": ("user",), "agent": AGENT_PIECES}.get(query.sender or "",
                                                            ("user", *AGENT_PIECES))
        found = _matches(conn, query, allowed, kinds)
        outputs = [m for m in found if m[2] == "tool_output"]
        messages = found if query.tools else [m for m in found if m[2] != "tool_output"]
        title_hits = [] if query.sender or not query.terms else \
            _matches(conn, query, allowed, ("title",))
        result["tool_output_matches"] = len(outputs)
        result["total_messages"] = len(messages)
        result["total_conversations"] = len({m[1] for m in messages} | {m[1] for m in title_hits})
        sessions = {r["session_id"]: r for r in conn.execute("SELECT * FROM sessions")}

        def about(session_id: str) -> dict:
            d = details.get(session_id, {})
            row = sessions.get(session_id)
            title = custom.get(session_id) or (row["auto_title"] if row else "") or "-"
            return {"session_id": session_id, "agent": d.get("agent"), "title": title,
                    "title_is_custom": session_id in custom, "kind": d.get("kind"),
                    "job": d.get("job"), "last_at": d.get("last_at"),
                    "last_status": d.get("last_status")}

        def hits(ids: list[int]) -> dict[int, dict]:
            rows = conn.execute("SELECT * FROM pieces WHERE id IN (SELECT value FROM "
                                "json_each(?))", (json.dumps(ids),)).fetchall()
            out = {}
            for row in rows:
                shown, marks = snippet(row["text"], query.terms)
                out[row["id"]] = {"run_id": row["run_id"], "turn": row["turn"],
                                  "piece": row["kind"], "call_id": row["call_id"],
                                  "item_id": row["item_id"], "tool_title": row["tool_title"],
                                  "at": row["at"], "snippet": shown, "highlights": marks}
            return out

        def titled(matched) -> list[dict]:
            out = []
            for _, session_id, _, score in matched:
                info = about(session_id)
                info["title_highlights"] = marks(info["title"], query.terms)
                info["score"] = round(score, 4)
                out.append(info)
            return out

        if group == "message":
            page = messages[offset:offset + limit]
            shown = hits([m[0] for m in page])
            result["results"] = [{**about(m[1]), **shown[m[0]], "score": round(m[3], 4)}
                                 for m in page if m[0] in shown]
            result["title_matches"] = titled(title_hits[:TITLE_MATCHES])
        else:
            by_session: dict[str, dict] = {}
            for m in title_hits:
                by_session.setdefault(m[1], {"best": m[3], "title": True, "pieces": []})
            for m in messages:
                entry = by_session.setdefault(m[1], {"best": m[3], "title": False,
                                                     "pieces": []})
                entry["pieces"].append(m)
                entry["best"] = max(entry["best"], m[3])
            ranked = sorted(by_session.items(), key=lambda kv: (kv[1]["title"], kv[1]["best"]),
                            reverse=True)
            page = ranked[offset:offset + limit]
            shown = hits([p[0] for _, e in page for p in e["pieces"][:HITS_PER_CONVERSATION]])
            for session_id, entry in page:
                info = about(session_id)
                info["title_match"] = entry["title"]
                info["title_highlights"] = marks(info["title"], query.terms) \
                    if entry["title"] else []
                info["matches"] = len(entry["pieces"])
                info["score"] = round(entry["best"], 4)
                best = [{**shown[p[0]], "score": round(p[3], 4)}
                        for p in entry["pieces"][:HITS_PER_CONVERSATION] if p[0] in shown]
                # The best few, in the order they were said.
                info["hits"] = sorted(best, key=lambda h: (h["turn"] or 0, h["at"] or ""))
                result["results"].append(info)
        result["took_ms"] = _took(started)
        return result
    finally:
        conn.close()


def _took(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
