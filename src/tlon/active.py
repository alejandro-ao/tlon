"""Which conversations still expect something from you (`working`, your `turn`, or `done`), and
which of those you haven't read.

A conversation you wrote in is your turn from the end of the agent's last turn until you say
it's done; a message you send makes it active again. What you said is kept in `active.json` in
the tlon home, by session id, machine-local like titles. Everything else is worked out when
asked, from the messages in the harness's own session file and the run history. So opening,
reading, reloading or ending a chat changes nothing, a message counts wherever it was sent
from (an app, `tlon chat`, `tlon resume`: each leaves a run), and no row stays `working` once
its process is gone.

`active.json` is `{"since", "chats": {session id: {"done": bool, "at"}}}`. `since` is a day
before the file was made, and never moves: a conversation that ended before it counts as done.
`done: false` is one you moved back to active, or a job's you kept.

Your turn is also `unread` until an app says you've read it. That's another file, `read.json`,
`{"since", "chats": {session id: {"unread": bool, "at"}}}`: you read the conversation up to
`at`, or, with `unread: true`, marked it as unread then. `since` is when the file was made:
what ended before it counts as read. (It isn't in `active.json`, because an older tlon still
running, in a terminal say, would write that one back without it.)

A session file can be huge (hundreds of MB) and lists are asked for every few seconds, so
`_Scan` starts from the file's end and then reads only what was added.
"""

import copy
import functools
import json
import os
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import harnesses, jobs, paths, runs, subagents, threads

FIRST = timedelta(hours=24)  # with no file yet, what ended longer ago than this is done
TEXT = 140  # characters of `last.text`
KEPT = 2000  # characters of a reply kept to make it from
SENT = 50  # your latest messages remembered per conversation
TAILS = (256 * 1024, 4 * 1024 * 1024, 64 * 1024 * 1024)  # bytes of a file's end tried first
CHECK = 64  # bytes before where the last read stopped, to tell an added-to file from a new one
RUN_LIMIT = 12 * 3600  # seconds a headless run counts as going, as `status.RUNNING_LIMIT`
QUIET = 30 * 60  # … and a terminal's turn whose session file says nothing new
PAUSE = 2 * 60  # … and one whose last entry doesn't say whether more comes
NONE = {"state": None, "state_at": None, "last": None, "unread": False}

# The files, each with what it keeps about a conversation, and how long before it's made its
# `since` is
FILES = {"active": ("done", FIRST), "read": ("unread", timedelta())}

# Control characters, line separators, text direction overrides, half characters
BAD = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


# What you said (`active.json`) and read (`read.json`)


def _file(name: str) -> Path:
    return paths.home() / f"{name}.json"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="microseconds")


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds")


def _read(name: str) -> dict:
    """`{"since": seconds, "chats": {session id: (flag, seconds)}}`. ValueError if the file
    isn't one of ours."""
    data = json.loads(_file(name).read_text(encoding="utf-8"))
    since = threads.seconds(data.get("since")) if isinstance(data, dict) else None
    chats = data.get("chats") if since is not None else None
    if not isinstance(chats, dict):
        raise ValueError("not a list of chats")
    flag = FILES[name][0]
    return {"since": since, "chats": {
        sid: (m[flag], threads.seconds(m.get("at")) or 0.0) for sid, m in chats.items()
        if isinstance(m, dict) and isinstance(m.get(flag), bool)}}


def _write(name: str, data: dict) -> None:
    """Holding the lock: replace the file, so readers never see half of one."""
    file, flag = _file(name), FILES[name][0]
    temp = file.with_name(f".{name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(json.dumps({"since": _stamp(data["since"]), "chats": {
        sid: {flag: value, "at": _stamp(at)} for sid, (value, at) in data["chats"].items()}},
        indent=2) + "\n", encoding="utf-8")
    os.replace(temp, file)


def _new(name: str, now: float) -> dict:
    return {"since": now - FILES[name][1].total_seconds(), "chats": {}}


def _read_or_make(name: str, now: float) -> dict:
    """Holding the lock: the file, made if there's none (one that can't be read as ours is put
    aside)."""
    try:
        return _read(name)
    except FileNotFoundError:
        pass
    except ValueError:
        os.replace(_file(name), _file(name).with_name(f"{name}.json.bad"))
    data = _new(name, now)
    _write(name, data)
    return data


def load(name: str = "active") -> dict:
    """What you said about each conversation, or, of `read`, how far you read it. The first
    time, this fixes `since`."""
    now = datetime.now(UTC).timestamp()
    try:
        try:
            return _read(name)
        except (FileNotFoundError, ValueError):
            with jobs._locked(name):
                return _read_or_make(name, now)
    except OSError:  # a home that can't be written now: say it without keeping it
        return _new(name, now)


def mark(session_id: str, done: bool | None, at: float) -> None:
    """Keep what you said at that time; None forgets it. Other processes may be writing too."""
    with jobs._locked("active"):
        data = _read_or_make("active", at)
        if done is None:
            data["chats"].pop(session_id, None)
        else:
            data["chats"][session_id] = (done, at)
        _write("active", data)


def read(session_id: str, unread: bool, at: float) -> None:
    """Keep that you read the conversation up to then (never less far than before), or marked
    it as unread then."""
    with jobs._locked("read"):
        data = _read_or_make("read", at)
        was = data["chats"].get(session_id)
        if not unread and was and not was[0]:
            at = max(at, was[1])
        if was != (unread, at):
            data["chats"][session_id] = (unread, at)
            _write("read", data)


def sent(session_id: str) -> None:
    """A message went to the conversation from an app: it's active again. (Its session file
    says so too, once it's saved.) Never fails."""
    try:
        if load()["chats"].get(session_id, (False,))[0]:
            mark(session_id, False, datetime.now(UTC).timestamp())
    except OSError:
        pass


# What the session file says


class _Scan:
    """The end of a session file: when you last wrote, and how the agent's last turn went.
    Entries are taken in the order they were saved, not by branch: a compaction starts a new
    branch in Claude Code, and the newest entry is on the current one."""

    def __init__(self, harness: str):
        self._step = self._claude if harness == "claude" else self._pi
        self._version: tuple | None = None
        self._offset, self._before = 0, b""
        self._reset()

    def _reset(self) -> None:
        self.sent: list[float] = []  # when you wrote, oldest first
        self.began: float | None = None  # the last turn
        self.last: float | None = None  # its newest message
        self.kind: str | None = None  # how it ended: `reply`, `failed` or `stopped`
        self.text = ""  # its last words, or why it failed
        self.open = False  # it hasn't ended
        self.unsure = False  # its last entry doesn't say whether more comes
        self._worked = False  # the agent did something in it
        self._command: float | None = None  # a `/command` of yours, which may start a turn

    def update(self, file: Path) -> None:
        stat = file.stat()
        version = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if version == self._version:
            return
        with file.open("rb") as stream:
            if self._version and self._version[0] == stat.st_ino \
                    and stat.st_size >= self._offset and self._same(stream):
                self._take(stream)
            else:
                for length in (*TAILS, stat.st_size):
                    self._reset()
                    start = max(0, stat.st_size - length)
                    stream.seek(max(0, start - 1))
                    if start:
                        stream.readline()  # the rest of a line cut in two
                    self._offset = stream.tell()
                    self._take(stream)
                    if self.sent or not start:
                        break
        self._version = version

    def _same(self, stream) -> bool:
        stream.seek(self._offset - len(self._before))
        return stream.read(len(self._before)) == self._before

    def _take(self, stream) -> None:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                if not line.endswith(b"\n"):
                    break  # still being written: read again next time
                entry = None
            self._offset += len(line)
            if isinstance(entry, dict):
                self._step(entry)
        stream.seek(max(0, self._offset - CHECK))
        self._before = stream.read(min(CHECK, self._offset))

    # Entries

    def _pi(self, entry: dict) -> None:
        """Tau's and pi's. A background subagent's report is a `custom_message`: not yours."""
        raw = threads._pi_message(entry)
        message = threads.pi_message(raw) if raw else None
        if message is None:
            return
        at = threads.seconds(threads.iso(entry.get("timestamp")))
        match message["role"]:
            case "user":
                if not message["text"].startswith(TERMINAL_COMMAND):
                    self._said(at)
            case "assistant":
                self._answered(at, message)
            case "result":
                self._goes_on(at)
            case "error":
                self._ended(at, "failed", message["text"])

    def _claude(self, entry: dict) -> None:
        message = entry.get("message")
        if entry.get("type") not in ("user", "assistant") or not isinstance(message, dict) \
                or any(entry.get(k) for k in ("isSidechain", "isMeta", "isCompactSummary")):
            return
        at = threads.seconds(threads.iso(entry.get("timestamp")))
        if entry["type"] == "assistant":
            failed = bool(entry.get("isApiErrorMessage"))
            if message.get("model") == "<synthetic>" and not failed:
                return  # "No response requested.", when it opens a session that was cut short
            if self._command is not None:
                self._said(self._command)
            found = threads.claude_assistant(message)
            if failed:
                self._ended(at, "failed", _words(found))
            else:
                self._answered(at, found, message.get("stop_reason") is None)
            return
        content = message.get("content")
        said = threads.claude_user(content)
        if said is None:
            if isinstance(content, list) and any(isinstance(p, dict) and p.get("type")
                                                 == "tool_result" for p in content):
                self._goes_on(at)
            return
        origin = entry.get("origin") if isinstance(entry.get("origin"), dict) else {}
        text = threads.plain(content).lstrip()
        if said.get("control"):
            return
        if text.startswith(threads.INTERRUPTED):
            self._ended(at, "stopped")
        elif origin.get("kind") in NOT_YOURS or text.startswith("<task-notification>"):
            self._begins(at)
        elif text.startswith(("<command-", "<bash-")):
            self._command = at  # `/exit` and `!ls` start no turn; `/my-command` does
        else:
            self._said(at)

    # What they come to

    def _said(self, at: float | None) -> None:
        self.sent = [*self.sent, at or 0.0][-SENT:]
        self._begins(at)

    def _begins(self, at: float | None) -> None:
        if not (self.open and self._worked):  # else it's read before the agent's next step
            self.began, self.text, self._worked = at, "", False
        self.kind, self._command = None, None
        self._goes_on(at)

    def _goes_on(self, at: float | None) -> None:
        self.open, self.unsure = True, False
        self.last = at or self.last

    def _ended(self, at: float | None, kind: str, text: str = "") -> None:
        self.kind, self.open, self.unsure = kind, False, False
        self.text = text.strip()[:KEPT] or self.text
        self.last = at or self.last

    def _answered(self, at: float | None, message: dict, unsure: bool = False) -> None:
        self._worked = True
        words, stop = _words(message), message["stop"]
        kinds = {p["type"] for p in message["parts"]}
        if stop == "error":
            self._ended(at, "failed", message.get("error") or "the model call failed")
        elif stop == "aborted":
            self._ended(at, "stopped", words)
        elif stop == "end" and "tool" not in kinds:
            self._ended(at, "reply", words)
            self.unsure = unsure or kinds == {"thinking"}  # Claude Code saves block by block
        else:
            self.text = words.strip()[:KEPT] or self.text
            self._goes_on(at)


TERMINAL_COMMAND = "Terminal command executed by the user."  # Tau: a `!command`'s output
NOT_YOURS = ("task-notification", "peer")  # Claude Code: who a message came from


def _words(message: dict) -> str:
    return "".join(p["text"] or "" for p in message["parts"] if p["type"] == "text")


_SCANS: dict[Path, _Scan] = {}
_SCANS_LOCK = threading.Lock()


def forget() -> None:
    """Drop what was read of session files (tests, whose homes come and go)."""
    with _SCANS_LOCK:
        _SCANS.clear()
        harnesses._FOUND.clear()


def _scan(harness: str | None, session_id: str, before: float = 0.0) -> _Scan | bool | None:
    """The conversation's session file, read as far as it goes now; None if there's none, and
    False (without reading it) if it hasn't changed since `before`."""
    file = harnesses.saved_session(harness, session_id)
    if file is None:
        return None
    with _SCANS_LOCK:
        try:
            if file.stat().st_mtime <= before:
                return False
            scan = _SCANS.setdefault(file, _Scan(harness))
            scan.update(file)
            return copy.copy(scan)  # another request may read on meanwhile
        except OSError:
            return None


# The state


def _typed(run: dict) -> bool | None:
    """Whether you wrote in this run: None if only its messages can tell."""
    if run.get("mode") == "chat":
        return run.get("sent") if run.get("via") == "api" else None
    if run.get("mode") == "resume" and not run.get("retry"):
        return True if run.get("prompt") else None
    return False


def _headless(run: dict) -> bool:
    return run.get("mode") == "run" or bool(run.get("mode") == "resume" and run.get("prompt"))


def _start(run: dict) -> float:
    return threads.seconds(run["started_at"]) or 0.0


def _end(run: dict) -> float | None:
    """The end of a run (its second is over by then), None if it recorded none."""
    at = threads.seconds(run.get("ended_at"))
    return None if at is None else at + 1


def _newest(group: list[dict], scan: _Scan | None) -> float | None:
    """When you last wrote in the conversation; None if you never did. A message sent during a
    job, a one-off run or an automatic retry is tlon's prompt, not yours."""
    sent = [_start(r) for r in group if _typed(r) and (_headless(r) or not scan)]
    tlons = [(_start(r), _end(r)) for r in group if _typed(r) is False and _headless(r)]
    starts = [_start(r) for r in group]
    for at in reversed(scan.sent if scan else []):
        if not any(start <= at <= (min((s for s in starts if s > start), default=at)
                                   if end is None else end) for start, end in tlons):
            sent.append(at)
            break
    if not sent and any(_typed(r) for r in group):
        sent = [_start(r) for r in group if _typed(r)]
    return max(sent, default=None)


def wrote(group: list[dict]) -> bool:
    """Whether you wrote in the conversation (its runs)."""
    if any(_typed(r) for r in group):
        return True
    return any(_typed(r) is None for r in group) and _newest(
        group, _scan(group[0].get("harness"), group[0]["session_id"]) or None) is not None


def _working(group: list[dict], scan: _Scan | None, now: float, chat) -> float | None:
    """Since when the agent is on its turn, None if it isn't. `chat` is the one this server
    holds on the conversation, which knows; for other processes, a run that's going."""
    at = threads.seconds(chat.replying) if chat else None
    if at is not None:
        return at
    for run in reversed(group):
        if "exit_code" in run or run.get("pid") == os.getpid():
            continue
        start = _start(run)
        recent = now - start < RUN_LIMIT
        if not recent and not (run.get("pid") and run.get("pid_start")):
            continue
        if _headless(run):
            if recent and runs.alive(run.get("pid"), run.get("pid_start")):
                return start
            continue
        if scan is None or scan.last is None or scan.last < start:
            continue  # opened, and nothing said since
        quiet = now - scan.last
        if (scan.open and quiet < QUIET) or (scan.unsure and quiet < PAUSE):
            since = scan.began or scan.last
            if since < start:  # one cut short before this run: yours came later
                since = min((at for at in scan.sent if at >= start), default=start)
        else:
            since = _delegated(run, start, now)
        if since is not None and runs.alive(run.get("pid"), run.get("pid_start")):
            return since
    return None


def _delegated(run: dict, start: float, now: float) -> float | None:
    """Since when subagents work in the background of a terminal's Tau conversation."""
    if run.get("harness") != "tau":
        return None
    file = harnesses.saved_session("tau", run["session_id"])
    going = [at for s in subagents.listing(file) if s["status"] in subagents.ACTIVE
             and (at := threads.seconds(s["created_at"])) and at >= start
             and now - at < RUN_LIMIT]
    return min(going, default=None)


def _unread(group: list[dict], seen: dict, at: float) -> bool:
    """Whether you haven't read the turn that ended `at`. In a terminal you saw it, if you left
    after it."""
    unread, upto = seen["chats"].get(group[0]["session_id"], (False, 0.0))
    if not unread and _iso(at) <= _iso(max(upto, seen["since"])):  # as apps are told it
        return False
    left = [end for r in group if r.get("via") != "api" and not _headless(r)
            and r.get("exit_code") in (0, 130) and _start(r) <= at + 1
            and (end := _end(r)) is not None and end >= at]
    return not left or (unread and max(left) <= upto)


def view(group: list[dict], said: dict, chat=None, why: Callable[[dict], str] | None = None,
         show: Callable[[str], str] | None = None, seen: dict | None = None) -> dict:
    """`state`, `state_at`, `last` and `unread` of a conversation (its runs, oldest first).
    `said` is `load()`'s and `seen` `load("read")`'s, `chat` the open chat this server holds on
    it, if any. `why` says why a run failed, and `show` takes what mustn't be shown out of a
    text."""
    session_id = group[0]["session_id"]
    done, marked = said["chats"].get(session_id, (None, 0.0))
    typed = [_typed(r) for r in group]
    if runs.unsent(group) or (done is None and not any(t is not False for t in typed)):
        return dict(NONE)
    # Most conversations are done, and nothing happened in them since: don't read those.
    until = {True: marked, None: said["since"], False: 0.0}[done]
    started = max(_start(r) for r in group)
    settled = started + 1 <= until and not (chat and chat.replying)
    if settled and (done or any(typed) or group[0].get("mode") == "chat"):
        if all((_end(r) or until + 1) <= until for r in group):
            return _done(group, done, until)
        scan = _scan(group[0].get("harness"), session_id, until)
        if not scan:
            return _done(group, done, until)
    else:
        scan = _scan(group[0].get("harness"), session_id)
    newest = _newest(group, scan)
    if newest is None and done is None:
        return dict(NONE)
    now = datetime.now(UTC).timestamp()
    since = _working(group, scan, now, chat)
    if since is not None:
        return {**NONE, "state": "working", "state_at": _iso(since)}
    if done and (newest or 0.0) <= marked:
        return _done(group, done, until)
    last = _last(group, scan, newest or 0.0, why)
    if done is None and max(newest, last["at"]) <= until:
        return _done(group, done, until)
    text = plain(last["text"])
    at = _iso(last["at"])
    return {"state": "turn", "state_at": at, "last": {
        "kind": last["kind"], "text": cut(show(text) if show else text), "at": at},
        "unread": _unread(group, seen or load("read"), last["at"])}


def _done(group: list[dict], done: bool | None, until: float) -> dict:
    """You marked it at `until`; or it ended before `since`: then when it last ended or
    started before that, which later runs don't move."""
    if not done:
        times = [t for r in group for t in (_start(r), threads.seconds(r.get("ended_at")))
                 if t is not None and t <= until]
        until = max(times, default=until)
    return {**NONE, "state": "done", "state_at": _iso(until)}


def _last(group: list[dict], scan: _Scan | None, newest: float, why) -> dict:
    """How the agent's last turn ended. A headless run can fail without saving why."""
    if scan and scan.last is not None:
        last = {"kind": "stopped" if scan.open else scan.kind or "stopped", "text": scan.text,
                "at": scan.last}
    else:  # its session file is gone
        run = next((r for r in reversed(group) if _typed(r) is not False), group[-1])
        last = {"kind": "reply", "text": "", "at": (threads.seconds(run.get("ended_at"))
                                                    or _start(run))}
    # (Runs are kept to the second, so one you wrote in after it has the last word.)
    run = next((r for r in reversed(group) if _headless(r) or _typed(r)), None)
    if run and _headless(run) and run.get("exit_code") not in (None, 0, 130) \
            and max(newest, last["at"]) <= (_end(run) or 0.0) and last["kind"] != "failed":
        last = {"kind": "failed", "at": max(last["at"], threads.seconds(run["ended_at"])),
                "text": why(run) if why else f"exit {run['exit_code']}"}
    return last


# A reply as one plain line

KEEP = re.compile(r"(`+)(.+?)\1|\\([\\`*_{}\[\]()#+.!|~>-])", re.S)  # code, and `\*`
PLAIN = [(re.compile(pattern, re.M | re.S), new) for pattern, new in (
    (r"<!--.*?-->", " "),
    (r"</?(?:a|b|br|code|details|div|em|h[1-6]|hr|i|img|kbd|li|ol|p|pre|span|strong|sub|"
     r"summary|sup|table|td|th|tr|u|ul)(?:\s[^<>]*)?/?>", " "),
    (r"^[ \t>]*([-*_])[ \t]*(?:\1[ \t]*){2,}$", ""),  # a rule
    (r"^[ \t]*={3,}[ \t]*$", ""),  # under a heading
    (r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-*:?[ \t]*)*$", ""),  # under a table's head
    (r"^[ \t]*\|([^\n]*)\|[ \t]*$", r"\1"),  # a table's row
    (r"^[ \t]*(?:>[ \t]?)+", ""),
    (r"^[ \t]*#{1,6}[ \t]+", ""),
    (r"^[ \t]*[-*+][ \t]+(?:\[[ xX]\][ \t]+)?", ""),
    (r"!?\[([^\[\]]*)\]\((?:<[^<>]*>|[^()\s]*(?:\([^()]*\)[^()\s]*)*)(?:\s+\"[^\"]*\")?\)", r"\1"),
    (r"<((?:https?|mailto):[^<>\s]+)>", r"\1"),
    (r"(\*\*|~~)(?=\S)(.+?)(?<=\S)\1", r"\2"),
    (r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"\1"),
    (r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", r"\1"),
    (r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)", r"\1"),
)]


@functools.lru_cache(maxsize=512)
def plain(text: str) -> str:
    """Markdown as plain text on one line, without its marks. What's in code stays as it is."""
    text = re.sub(r"^[ \t>]*(?:```|~~~)[^\n]*$", "", text[:KEPT], flags=re.M)
    kept: list[str] = []

    def keep(match: re.Match) -> str:
        kept.append(match[3] or match[2].strip())
        return f"\x00{len(kept) - 1}\x00"

    text = KEEP.sub(keep, text.replace("\x00", ""))
    for pattern, new in PLAIN:
        text = pattern.sub(new, text)
    text = re.sub("\x00(\\d+)\x00", lambda m: kept[int(m[1])], text)
    return " ".join(BAD.sub(" ", text).split())


def cut(text: str) -> str:
    return text if len(text) <= TEXT else text[:TEXT - 1].rstrip() + "…"
