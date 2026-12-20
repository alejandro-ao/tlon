"""Full-text search over the conversations tlon started.

An SQLite index at `<tlon home>/.cache/search.db` holds one row per searchable piece of a
conversation: your messages and steers, the agent's notes and replies, its tool calls (title
and command) and their output, and the conversation's title. Only sessions in tlon's run
history are indexed. A search first brings the index up to date (at most once a second or so
per process): a session is parsed again only when its file (path, mtime, size) or its runs
changed, and sessions whose file vanished are dropped.

FTS5 does the matching and the ranking (bm25 times a weight per piece kind and a recency
boost, all in SQL, so a page costs the same however many pieces match) when SQLite has it;
otherwise a LIKE scan over folded text finds candidates and Python checks and scores them.
Either way snippets and highlights come from the same tokenizer here, so they are plain text
with offsets, never HTML.

Words are matched as FTS5's unicode61 tokenizer sees them (letters, digits and marks), in
compatibility form (NFKC), with case and Latin accents folded by SQLite. Chinese, Japanese
and Korean characters are indexed one character a token, so a word typed in those scripts
matches anywhere inside a run of them (a phrase of characters, in order).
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

from tlon import __version__, harnesses, paths, registry, runs, status, threads, titles

# Bump when what's indexed changes (tables, pieces, tokens, turn grouping): indexes from an
# older format, or from an older tlon, are rebuilt. See `open_index`.
INDEX_FORMAT = 4  # 4: compactions between turns are turns of their own
SNIPPET = 160  # characters of a snippet
OUTPUT_HEAD, OUTPUT_TAIL = 1000, 3000  # characters of a tool's output that are indexed
ARGS_LIMIT = 1000  # characters of a tool call's command or arguments that are indexed
MISSING_RECHECK = 6 * 3600  # seconds before looking again for a session file that wasn't there
SYNC_FRESH = 1.5  # seconds a sync stays good for the next search in this process
COUNT_LIMIT = 10_000  # matches counted for the totals; past it they're "at least"
HITS_PER_CONVERSATION = 3
TITLE_MATCHES = 5

# How much a match counts, by piece kind (it multiplies bm25): titles first, then your
# messages, then the agent's words, its tool calls, and last their output.
WEIGHTS = {"title": 10.0, "user": 4.0, "steer": 4.0, "reply": 2.0, "note": 2.0, "tool": 1.0,
           "tool_output": 0.5}
RECENCY = 0.2  # a piece from today scores up to 20% more; the boost halves after a week
MY_PIECES = ("user", "steer")
AGENT_PIECES = ("reply", "note", "tool", "tool_output")
NO_OUTPUT = ("read", "write")  # file contents, not worth indexing

_LOCK = threading.RLock()  # one indexer at a time in this process; SQLite guards the rest
_SYNCED: dict[str, tuple[float, dict]] = {}  # db file → (when, conversation details)


class QueryError(ValueError):
    """A filter with a value that can't mean anything (a bad date, `from:someone`)."""


def db_file() -> Path:
    return paths.cache_dir() / "search.db"


TOKENIZER = "unicode61 remove_diacritics 2 categories 'L* N* Co M*'"


@functools.cache
def fts5_available() -> bool:
    """FTS5 with a unicode61 that takes `categories` (SQLite 3.25+)."""
    try:
        sqlite3.connect(":memory:").execute(
            f'CREATE VIRTUAL TABLE t USING fts5(a, tokenize = "{TOKENIZER}")')
        return True
    except sqlite3.Error:
        return False


# Tokens: the same rules as FTS5's unicode61 tokenizer (letters, digits and marks, so Hindi's
# vowel signs stay in their word), except that each Chinese, Japanese or Korean character is a
# token of its own (with any marks after it): they're indexed that way (`fts_text`), so a word
# in those scripts is found inside a longer run.

CJK = ("\u1100-\u11ff\u2e80-\u2fdf\u3005-\u3007\u3021-\u3029\u3031-\u3035"
       "\u3038-\u303c\u3040-\u30ff\u3100-\u312f\u3130-\u318f\u31a0-\u31bf"
       "\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\ua960-\ua97f\uac00-\ud7ff"
       "\uf900-\ufaff\uff66-\uffdc\U00020000-\U0003ffff")


@functools.cache
def _marks() -> str:
    """Every Unicode mark (Mn, Mc, Me) as a regex class body. Marks are all below U+20000
    but for the variation selectors at U+E0100."""
    found, start, last = [], None, None
    for cp in (*range(0x20000), *range(0xE0000, 0xE1000)):
        if unicodedata.category(chr(cp))[0] == "M":
            if start is None or cp != last + 1:
                if start is not None:
                    found.append((start, last))
                start = cp
            last = cp
    found.append((start, last))
    return "".join(f"\\U{a:08x}-\\U{b:08x}" for a, b in found)


@functools.cache
def _token() -> re.Pattern:
    marks = _marks()
    return re.compile(f"(?:(?=[^\\W_])[{CJK}])[{marks}]*|(?:[^\\W_{CJK}]|[{marks}])+")


@functools.cache
def _cjk() -> re.Pattern:
    return re.compile(f"(?:(?=[^\\W_])[{CJK}])[{_marks()}]*")


def fts_text(text: str) -> str:
    """Text as the FTS table (and a query) gets it: in compatibility form (NFKC: "ﬁ" is "fi",
    "Ａ" is "A", "²" is "2"), with Chinese, Japanese and Korean characters spaced out so each
    is a token. SQLite then folds case and accents."""
    if text.isascii():  # most of it: nothing to change
        return text
    return _cjk().sub(r" \g<0> ", unicodedata.normalize("NFKC", text))


def fold(text: str) -> str:
    """A token as highlights compare it: compatibility forms, accents and case folded."""
    if text.isascii():
        return text.lower()
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def tokens(text: str) -> list[str]:
    """The tokens of `text`, as written (SQLite folds them for matching, `fold` for
    highlights); ones that fold to nothing (a lone accent) are left out."""
    return [t for t in _token().findall(text) if fold(t)]


# Queries


FILTERS = ("agent", "from", "after", "before", "in", "is", "kind")
WORD = re.compile(r'"([^"]*)"?|(\S+)')


class Term:
    """A word or quoted phrase: its tokens as typed, matched in order; `prefix` lets the last
    one be the start of a word (the word you're still typing). SQLite matches the tokens as
    typed (its tokenizer folds case and accents the same way on both sides); highlights compare
    them folded (`folded`)."""

    def __init__(self, words: list[str], prefix: bool = False):
        self.words, self.prefix = words, prefix
        self.folded = [fold(w) for w in words]

    def fts(self) -> str:
        phrase = " ".join(fts_text(" ".join(self.words)).split()).replace('"', '""')
        return f'"{phrase}"' + ("*" if self.prefix else "")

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
        return datetime(day.year, day.month, day.day).astimezone().timestamp()  # local midnight
    except (ValueError, OverflowError, OSError):  # not a date, or one the clock can't hold
        raise QueryError(f"`{name}:` needs a date like 2026-12-01, not {value!r}") from None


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
    found_tokens = [(m.start(), m.end(), fold(m.group())) for m in _token().finditer(text)]
    found = []
    for term in terms:
        n, words = len(term.folded), term.folded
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


def _format() -> dict:
    """What this tlon writes in an index: its format, tlon's version (a new tlon may group
    turns differently) and the engine."""
    return {"format": INDEX_FORMAT, "tlon": __version__,
            "engine": f"fts5 {TOKENIZER}" if fts5_available() else "like"}


def _age(found: dict) -> tuple:
    """How new an index's format is, to compare with this tlon's."""
    version = tuple(int(n) for n in re.findall(r"\d+", str(found.get("tlon", "")))[:3])
    return found.get("format", 0) if isinstance(found.get("format"), int) else 0, version


def _state(conn: sqlite3.Connection) -> str:
    """`current` (written by this tlon), `stale` (missing, or from an older format or tlon:
    rebuild it) or `newer` (a newer tlon's: leave it alone, see `open_index`)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
                        ).fetchone():
        return "stale"
    row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    try:
        found = json.loads(row[0]) if row else {}
    except ValueError:
        found = {}
    found = found if isinstance(found, dict) else {}
    ours = _format()
    if found == ours:
        return "current"
    return "newer" if _age(found) > _age(ours) else "stale"


def _create(conn: sqlite3.Connection) -> None:
    """Drop whatever is there and create empty tables, in the caller's transaction."""
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE 'pieces_fts_%' AND name NOT LIKE 'titles_fts_%'").fetchall():
        conn.execute(f'DROP TABLE IF EXISTS "{name}"')
    for statement in (
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, agent TEXT, harness TEXT, "
            "file TEXT, mtime_ns INTEGER, size INTEGER, fingerprint TEXT, checked REAL, "
            "auto_title TEXT, title TEXT, last_ts REAL)",
            # `folded`: the text folded for the LIKE scan, only without FTS5.
            "CREATE TABLE pieces (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, agent TEXT, "
            "run_id TEXT, turn INTEGER, kind TEXT NOT NULL, call_id TEXT, item_id TEXT, "
            "tool_title TEXT, at TEXT, ts REAL, text TEXT NOT NULL, folded TEXT)",
            "CREATE INDEX pieces_session ON pieces (session_id)",
            "CREATE INDEX pieces_ts ON pieces (ts)"):
        conn.execute(statement)
    if fts5_available():  # titles apart: matching them doesn't wade through every message
        for table in ("pieces_fts", "titles_fts"):
            conn.execute(f'CREATE VIRTUAL TABLE {table} USING fts5(text, tokenize = "{TOKENIZER}")')
    conn.execute("INSERT INTO meta VALUES ('version', ?)", (json.dumps(_format()),))


def _broken(exc: sqlite3.DatabaseError) -> bool:
    """Whether an error says the file isn't a usable database (not that it's busy)."""
    return str(getattr(exc, "sqlite_errorname", "")).startswith(("SQLITE_CORRUPT",
                                                                  "SQLITE_NOTADB"))


def open_index() -> sqlite3.Connection:
    """A connection to the index, created (or rebuilt) as needed. Each caller gets its own.

    An index from an older format or tlon is rebuilt in one transaction, after checking again
    once the write lock is held (another process may have just done it). One from a newer tlon
    (an old `tlon serve` still running after an upgrade) is left as it is: this process
    searches it without updating it (`sync` skips), so two versions never take turns
    rebuilding it. A file that isn't a database, or is corrupt, is deleted and made again (its
    -wal and -shm files are left to SQLite); a busy or locked one is an error, never deleted."""
    with _LOCK:
        for attempt in (1, 2):
            conn = _connect()
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                if _state(conn) == "stale":
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        if _state(conn) == "stale":
                            _create(conn)
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise
                return conn
            except sqlite3.DatabaseError as exc:
                conn.close()
                if attempt == 2 or not _broken(exc):
                    raise
                db_file().unlink(missing_ok=True)
    raise AssertionError("unreachable")


def _sessions(history: list[dict]) -> dict[str, list[dict]]:
    """Runs grouped by harness session, in start order; not a chat that never sent a
    message (`runs.unsent`): it's no conversation yet."""
    groups: dict[str, list[dict]] = {}
    for run in history:
        if run.get("session_id"):
            groups.setdefault(run["session_id"], []).append(run)
    return {sid: group for sid, group in groups.items() if not runs.unsent(group)}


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
                add("steer", said(item), item["at"], item["id"])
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
    fts = fts5_available()
    cursor = conn.execute(
        "INSERT INTO pieces (session_id, agent, run_id, turn, kind, call_id, item_id, "
        "tool_title, at, ts, text, folded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, agent, piece.get("run_id"), piece.get("turn"), piece["kind"],
         piece.get("call_id"), piece.get("item_id"), piece.get("tool_title"), piece.get("at"),
         threads.seconds(piece.get("at")) if piece.get("at") else piece.get("ts"),
         piece["text"], None if fts else fold(piece["text"])))
    if fts:
        conn.execute(f"INSERT INTO {_fts_table(piece['kind'])} (rowid, text) VALUES (?, ?)",
                     (cursor.lastrowid, fts_text(piece["text"])))


def _fts_table(kind: str) -> str:
    return "titles_fts" if kind == "title" else "pieces_fts"


def _delete(conn: sqlite3.Connection, session_id: str, kinds: str = "messages") -> None:
    """Remove a session's message pieces, or its title (`kinds="title"`)."""
    where = "kind = 'title'" if kinds == "title" else "kind != 'title'"
    if fts5_available():
        conn.execute(f"DELETE FROM {_fts_table(kinds)} WHERE rowid IN (SELECT id FROM pieces "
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
            # What's stored is read once the write lock is held: another process (the CLI
            # beside `tlon serve`) may have just indexed the same sessions.
            conn.execute("BEGIN IMMEDIATE")
            if _state(conn) != "current":  # a newer tlon's index: searched as it is
                conn.rollback()
                return details
            stored = {row["session_id"]: row for row in conn.execute("SELECT * FROM sessions")}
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
    # A name a chat heard later counts as a change (only when there is one, so other
    # conversations keep the fingerprint they were indexed with).
    heard = titles.model_title(group[0])
    fingerprint = json.dumps([detail["run_starts"], detail["live"], str(root or ""),
                              *([heard] if heard else [])])
    stamp = time.time()
    if row is None:
        conn.execute("INSERT INTO sessions (session_id, agent, harness, auto_title, title) "
                     "VALUES (?, ?, ?, '', '')", (session_id, agent, detail["harness"]))
        row = {"file": None, "mtime_ns": None, "size": None, "fingerprint": None,
               "checked": None, "auto_title": "", "title": "", "last_ts": None}
    auto_title, last_ts, changed = row["auto_title"], row["last_ts"], False
    recently = row["checked"] is not None and stamp - row["checked"] < MISSING_RECHECK
    if row["file"] or row["fingerprint"] != fingerprint or not recently or detail["live"]:
        # (A session with no file is looked for again only when its runs change, or after
        # a few hours: looking means globbing the harness's session folders.)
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
            named = titles.saved_name(group[0], session_id, file)
            opening = titles.opening(messages) if titles.needs_opening(group[0], named) else ""
            auto_title = titles.automatic(group[0], opening, named)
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


def _weighting(now: float) -> str:
    """SQL for a piece's weight times its recency boost (`_boost`), from its `kind` and
    `ts`."""
    weight = " ".join(f"WHEN '{k}' THEN {w}" for k, w in WEIGHTS.items())
    return (f"(CASE kind {weight} ELSE 1.0 END) * (CASE WHEN ts IS NULL THEN 1.0 ELSE "
            f"1.0 + {RECENCY} / (1.0 + max({now!r} - ts, 0) / {7 * 86400}.0) END)")


def _matching(conn, query: Query, sessions: list[str] | None, kinds: tuple[str, ...],
              scored: bool = True) -> tuple[str, list]:
    """A SELECT of the matching pieces, (id, session_id, kind, ts, score): lower scores are
    better. Without `scored` the score is 0 (cheaper, for counting)."""
    where, args = _sql_filters(query, sessions, kinds)
    weighting = _weighting(time.time())
    if not query.terms:  # filters alone: newest first
        return (f"SELECT p.id, p.session_id, p.kind, p.ts, -coalesce(p.ts, 0) AS score "
                f"FROM pieces p WHERE {where}"), args
    if fts5_available():
        expression = " ".join(t.fts() for t in query.terms)
        parts, args = [], []
        for table in dict.fromkeys(_fts_table(k) for k in kinds):
            where, more = _sql_filters(query, sessions,
                                       tuple(k for k in kinds if _fts_table(k) == table))
            score = f"bm25({table}) * {weighting}" if scored else "0"
            parts.append(f"SELECT p.id, p.session_id, p.kind, p.ts, {score} AS score "
                         f"FROM {table} JOIN pieces p ON p.id = {table}.rowid "
                         f"WHERE {table} MATCH ? AND {where}")
            args += [expression, *more]
        return " UNION ALL ".join(parts), args
    # No FTS5: LIKE finds pieces with every word somewhere in their folded text, Python keeps
    # those where the terms really are (whole words, phrases in order) and scores them.
    terms = query.terms

    def relevance(text: str) -> float:
        found = [spans(text, [t]) for t in terms]
        return 1 + math.log(sum(len(f) for f in found)) if all(found) else 0.0

    conn.create_function("tlon_relevance", 1, relevance, deterministic=True)
    likes = []
    for word in dict.fromkeys(w for t in terms for w in t.folded):
        likes.append("p.folded LIKE ? ESCAPE '\\'")
        args.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    return (f"SELECT id, session_id, kind, ts, -relevance * {weighting} AS score FROM "
            f"(SELECT p.id, p.session_id, p.kind, p.ts, tlon_relevance(p.text) AS relevance "
            f"FROM pieces p WHERE {where} AND {' AND '.join(likes)}) WHERE relevance > 0"), args


def _allowed(query: Query, details: dict) -> list[str] | None:
    """Session ids that pass the conversation filters (kind, is:failed), or None for all."""
    if not query.kind and not query.failed:
        return None
    return [sid for sid, d in details.items()
            if (not query.kind or d["kind"] == query.kind)
            and (not query.failed or d["last_status"] in ("failed", "lost"))]


def _synced(conn: sqlite3.Connection) -> dict:
    """`sync`, unless this process synced the same index moments ago (while you type, each
    key would sync again): its conversation details then."""
    key = str(db_file())
    found = _SYNCED.get(key)
    if found and time.monotonic() - found[0] < SYNC_FRESH:
        return found[1]
    details = sync(conn)
    _SYNCED[key] = (time.monotonic(), details)
    return details


def changed() -> None:
    """Make the next search sync first (after a rename, say)."""
    _SYNCED.clear()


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
        details = _synced(conn)
        result = {"query": text, "filters": query.filters(), "group": group, "limit": limit,
                  "offset": offset, "engine": "fts5" if fts5_available() else "like",
                  "total_messages": 0, "total_conversations": 0, "tool_output_matches": 0,
                  "totals_capped": False, "title_matches": [], "results": []}
        if not query.terms and not query.filtered:
            result["took_ms"] = _took(started)
            return result
        allowed = _allowed(query, details)
        kinds = {"me": MY_PIECES, "agent": AGENT_PIECES}.get(query.sender or "",
                                                            (*MY_PIECES, *AGENT_PIECES))
        shown = kinds if query.tools else tuple(k for k in kinds if k != "tool_output")
        titles_too = not query.sender and bool(query.terms)

        # Totals: counted in SQLite, up to COUNT_LIMIT matches each.
        sql, args = _matching(conn, query, allowed, (*shown, *(("title",) * titles_too)),
                              scored=False)
        rows, messages, outputs, conversations = conn.execute(
            f"SELECT count(*), coalesce(sum(kind != 'title'), 0), "
            f"coalesce(sum(kind = 'tool_output'), 0), count(DISTINCT session_id) "
            f"FROM ({sql} LIMIT ?)", [*args, COUNT_LIMIT]).fetchone()
        capped = rows >= COUNT_LIMIT
        if "tool_output" in kinds and not query.tools:
            sql, args = _matching(conn, query, allowed, ("tool_output",), scored=False)
            outputs = conn.execute(f"SELECT count(*) FROM ({sql} LIMIT ?)",
                                   [*args, COUNT_LIMIT]).fetchone()[0]
            capped = capped or outputs >= COUNT_LIMIT
        result.update(total_messages=messages, total_conversations=conversations,
                      tool_output_matches=outputs, totals_capped=capped)

        def about(session_ids) -> dict[str, dict]:
            rows = {r["session_id"]: r for r in conn.execute(
                "SELECT session_id, auto_title FROM sessions WHERE session_id IN "
                "(SELECT value FROM json_each(?))", (json.dumps(list(session_ids)),))}
            out = {}
            for session_id in session_ids:
                d, row = details.get(session_id, {}), rows.get(session_id)
                title = custom.get(session_id) or (row["auto_title"] if row else "") or "-"
                out[session_id] = {"session_id": session_id, "agent": d.get("agent"),
                                   "title": title, "title_is_custom": session_id in custom,
                                   "kind": d.get("kind"), "job": d.get("job"),
                                   "last_at": d.get("last_at"),
                                   "last_status": d.get("last_status")}
            return out

        def hits(ids: list[int]) -> dict[int, dict]:
            rows = conn.execute("SELECT * FROM pieces WHERE id IN (SELECT value FROM "
                                "json_each(?))", (json.dumps(ids),)).fetchall()
            out = {}
            for row in rows:
                shown_text, found = snippet(row["text"], query.terms)
                out[row["id"]] = {"run_id": row["run_id"], "turn": row["turn"],
                                  "piece": row["kind"], "call_id": row["call_id"],
                                  "item_id": row["item_id"], "tool_title": row["tool_title"],
                                  "at": row["at"], "snippet": shown_text, "highlights": found}
            return out

        if group == "message":
            sql, args = _matching(conn, query, allowed, shown)
            page = conn.execute(f"SELECT id, session_id, score FROM ({sql}) "
                                f"ORDER BY score, id LIMIT ? OFFSET ?",
                                [*args, limit, offset]).fetchall()
            title_hits = []
            if titles_too:
                sql, args = _matching(conn, query, allowed, ("title",))
                title_hits = conn.execute(f"SELECT session_id, score FROM ({sql}) "
                                          f"ORDER BY score, id LIMIT ?",
                                          [*args, TITLE_MATCHES]).fetchall()
            known = about(dict.fromkeys([r[1] for r in page] + [r[0] for r in title_hits]))
            found = hits([r[0] for r in page])
            result["results"] = [{**known[r[1]], **found[r[0]], "score": round(-r[2], 4)}
                                 for r in page if r[0] in found]
            for session_id, score in title_hits:
                info = dict(known[session_id])
                info["title_highlights"] = marks(info["title"], query.terms)
                info["score"] = round(-score, 4)
                result["title_matches"].append(info)
        else:
            # Conversations: those whose title matches first, then by their best match.
            sql, args = _matching(conn, query, allowed, (*shown, *(("title",) * titles_too)))
            page = conn.execute(
                f"WITH m AS MATERIALIZED ({sql}) SELECT session_id, max(kind = 'title'), "
                f"min(score), sum(kind != 'title') FROM m GROUP BY session_id "
                f"ORDER BY 2 DESC, 3, session_id LIMIT ? OFFSET ?",
                [*args, limit, offset]).fetchall()
            sql, args = _matching(conn, query, [r[0] for r in page], shown)
            best = conn.execute(
                f"SELECT id, session_id, score FROM (SELECT id, session_id, score, row_number() "
                f"OVER (PARTITION BY session_id ORDER BY score, id) AS n FROM "
                f"({sql})) WHERE n <= ?", [*args, HITS_PER_CONVERSATION]).fetchall()
            found = hits([r[0] for r in best])
            known = about([r[0] for r in page])
            for session_id, titled, score, matches in page:
                info = known[session_id]
                info["title_match"] = bool(titled)
                info["title_highlights"] = marks(info["title"], query.terms) if titled else []
                info["matches"] = matches
                info["score"] = round(-score, 4)
                top = [{**found[r[0]], "score": round(-r[2], 4)}
                       for r in best if r[1] == session_id and r[0] in found]
                # The best few, in the order they were said.
                info["hits"] = sorted(top, key=lambda h: (h["turn"] or 0, h["at"] or ""))
                result["results"].append(info)
        result["took_ms"] = _took(started)
        return result
    finally:
        conn.close()


def _took(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
