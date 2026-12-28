"""`tlon serve`: the local API that apps (tlon-app) use to read and drive agents.

Reads come from the same files as the CLI. Chats (`chat.py`) keep a harness running in its RPC
mode; their live events stream as Server-Sent Events. Runs started from the API (run a job now,
retry, resume) are `tlon` CLI processes of their own, so they outlive the server.

Every route is under `/api/v1` and needs the token printed at startup, sent as
`Authorization: Bearer <token>` (or `?token=` where headers can't be set, such as
EventSource). See docs/reference/api.md for the routes and their JSON.

It binds to 127.0.0.1 and rejects other Host headers (DNS rebinding). CORS allows any
origin: the token, not the origin, is what grants access, and no cookies are involved.
Paired phones reach the same routes through a second listener, with TLS and rules of its own,
only while remote access is on (`gateway`).
"""

import functools
import hmac
import json
import os
import platform
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, quote, unquote, urlparse

from tlon import (
    AgentError,
    __version__,
    active,
    agenthome,
    apps,
    attachments,
    autocontext,
    backups,
    changes,
    connections,
    context,
    create,
    databases,
    drivers,
    exports,
    folders,
    gateway,
    harnesses,
    ideas,
    images,
    jobs,
    manifest,
    mentions,
    paths,
    places,
    recovery,
    registry,
    restores,
    runs,
    scheduler,
    scoped,
    search,
    settings,
    skills,
    status,
    subagents,
    suggestions,
    taumodels,
    threads,
    titles,
)
from tlon.chat import IDLE_LIMIT, Aborted, BadArgs, Busy, Chat, Chats
from tlon.manifest import Agent

API = "v1"
RUNS_LIMIT = 100
AROUND = 2  # turns before and after the one `around_turn` asks for
MAX_BODY = 1024 * 1024  # of JSON, beside the files' texts in it (`body_limit`)
MAX_TEXT_JSON = 6 * context.MAX_TEXT  # an editable file's text as JSON: a byte is at most \u0001
DRAIN_BYTES = 64 * 1024 * 1024  # read and dropped of a refused body, at most
DRAIN_TIME = 5  # seconds spent on that, at most
START_TIMEOUT = 15  # seconds for a started run to record itself
# Starting runs (run now, retry, resume) and opening chats on a saved session. `_STARTS` is
# held only to check that a target is free, claim it and (for a run) spawn the process, so two
# requests at once (a double click, Retry in a notification and on the page) can't both start
# one; never while a run records its start or a chat's harness starts, so unrelated starts
# don't wait on each other. A run's claims last until it has recorded its start (from then on
# runs.jsonl says it's running); a chat's, until it's open (then `Chats` has it).
_STARTS = threading.Lock()
_CLAIMS: dict[tuple[str, ...], str] = {}  # ("job", agent, job), ("session", id), ("retry", id)
_OPENING: dict[str, int] = {}  # session id: chats being opened on it


class NotFound(LookupError):
    pass


class BadRequest(ValueError):
    pass


class Forbidden(PermissionError):
    pass


class HTTPError(Exception):
    """An error with its own status code, such as 411 or 413; `extra` keys go into the error
    JSON next to `error`."""

    def __init__(self, code: int, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


class Conflict(HTTPError):
    def __init__(self, message: str, **extra):
        super().__init__(409, message, **extra)


class Unavailable(HTTPError):
    def __init__(self, message: str, **extra):
        super().__init__(503, message, **extra)


def _now() -> datetime:
    return datetime.now(UTC)


def _known(name: str) -> None:
    if name not in registry.load():
        raise NotFound(f"unknown agent {name!r}")


def agent_status(name: str) -> dict:
    _known(name)
    return status.collect(name)["agents"][0]


def agent_home(name: str, query: dict) -> dict:
    """GET /agents/<name>/home?since=: what the agent did, made and learned lately."""
    folder = agent_folder(name)
    since = None
    if "since" in query:
        try:
            since = agenthome.parse_since(query["since"][0])
        except ValueError:
            raise BadRequest("`since` must be an ISO 8601 time, such as "
                             "2026-12-01T09:00:00Z") from None
    page = agenthome.page(name, folder, since)
    return {**page, "ideas": _scrub_ideas(page["ideas"], name)}


# Ideas for what to ask an agent next (`ideas`)


def _scrub_ideas(found: dict | None, name: str) -> dict | None:
    """The harness's own words may name folders, or hold `/command`s: folders only."""
    if found and found["error"]:
        found = {**found, "error": scrub(found["error"], *_folder_of(name), others=False)}
    return found


def new_ideas(name: str) -> dict:
    """POST /agents/<name>/ideas: start the short run that only writes ideas. It never waits
    for the agent's jobs and chats, nor they for it."""
    if not _agent(name).ideas:
        raise HTTPError(409, f"{name}'s ideas are off: `ideas = false` in its agent.toml",
                        reason="off")

    def check() -> None:
        if ("ideas", name) in _CLAIMS or ideas.busy(name):
            raise HTTPError(409, f"{name} is already looking for ideas", reason="busy")

    start_run(name, ["run", name, "--ideas"], check=check, claims=[("ideas", name)])
    return {**ideas.view(_agent(name)), "making": True, "error": None}


def use_idea(name: str, idea: str) -> dict:
    """POST /agents/<name>/ideas/<id>/used: a message that began from it was sent."""
    agent = _agent(name)
    ideas.use(name, idea)
    return _scrub_ideas(ideas.view(agent), name)


def agent_runs(name: str, limit: int = RUNS_LIMIT) -> list[dict]:
    _known(name)
    now = _now()
    mine = [r for r in runs.history() if r.get("agent") == name]
    return [status.run_summary(r, now) for r in reversed(mine[-limit:])]


def agent_threads(name: str, chats: Chats | None = None) -> list[dict]:
    """The agent's conversations: runs grouped by harness session, newest first. A run, its
    retries and later resumes share one session, so they are one thread. Every recorded run
    counts, however old, except chats that never sent a message (`runs.unsent`). Each says
    whether it still expects something from you (`active`)."""
    _known(name)
    now = _now()
    groups: dict[str, list[dict]] = {}
    for run in runs.history():
        if run.get("agent") == name and run.get("session_id"):
            groups.setdefault(run["session_id"], []).append(run)
    custom, state = titles.custom(), _states(chats)
    threads = []
    for session_id, group in groups.items():
        if runs.unsent(group):
            continue
        first, last = group[0], status.run_summary(group[-1], now)
        threads.append({
            "session_id": session_id,
            "harness": first.get("harness"),
            **_title(custom, first, session_id),
            "kinds": sorted({r.get("job") or r.get("mode") or "-" for r in group}),
            "runs": len(group),
            "started_at": first["started_at"],
            "last_at": last["ended_at"] or last["started_at"],
            "last_status": last["status"],
            **state(group),
        })
    return sorted(threads, key=lambda t: t["last_at"], reverse=True)


def _states(chats: Chats | None):
    """A function from a conversation's runs to its `state`, `state_at`, `last` and `unread`,
    with the folders left out of its texts, as in an agent's ideas."""
    said, seen = active.load(), active.load("read")
    held = {c.session_id: c for c in chats.all()} if chats else {}
    folders = functools.cache(lambda name: tuple(_folder_of(name)))

    def state(group: list[dict]) -> dict:
        name = group[0].get("agent")
        return active.view(group, said, held.get(group[0]["session_id"]), _why_failed,
                           lambda text: _shown(text, folders(name), paths.home()), seen)

    return state


@functools.lru_cache(maxsize=512)
def _shown(text: str, folders: tuple, home: Path) -> str:
    """A text `scrub`bed of folders only, kept for the next time the list is asked for."""
    return scrub(text, *folders, others=False)


def _title(custom: dict, first: dict, session_id: str) -> dict:
    """A conversation's `title`, `title_is_custom` and `title_source` (`custom`, or where its
    automatic title came from: `model`, `prompt`, `message`, `job`)."""
    if session_id in custom:
        return {"title": custom[session_id], "title_is_custom": True, "title_source": "custom"}
    title, source = _auto_title(first, session_id)
    return {"title": title, "title_is_custom": False, "title_source": source}


def _auto_title(first: dict, session_id: str) -> tuple[str, str]:
    """The automatic title and its source (see `titles.automatic`); the session's file, its
    name in the harness's index and its first message are read only when needed."""
    named = opening = ""
    if titles.needs_name(first) or titles.needs_opening(first):
        file = harnesses.saved_session(first.get("harness"), session_id)
        named = titles.saved_name(first, session_id, file) if file else ""
        if titles.needs_opening(first, named):
            opening = _opening(first.get("harness"), session_id, file)
    return titles.automatic(first, opening, named), titles.source(first, opening, named)


def _opening(harness_name: str | None, session_id: str, file: Path | None = None) -> str:
    """The first message of a saved session: the title of a chat, which has no prompt."""
    harness = harnesses.ADAPTERS.get(harness_name or "")
    file = file or (harness.session_file(session_id) if harness else None)
    if not file:
        return ""
    stat = file.stat()
    return _opening_of(harness_name, str(file), stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=256)
def _opening_of(harness_name: str, file: str, mtime_ns: int, size: int) -> str:
    """Cached per file version: a session is parsed again only when it changes."""
    return titles.opening(_messages_of(harness_name, file, mtime_ns, size))


@functools.lru_cache(maxsize=32)
def _messages_of(harness_name: str, file: str, mtime_ns: int, size: int) -> list[dict]:
    """A session file's messages, parsed once per file version. Callers must not change
    them."""
    text = Path(file).read_text(encoding="utf-8", errors="replace")
    return harnesses.ADAPTERS[harness_name].messages(text)


def _session(session_id: str) -> tuple[list[dict], Path | None, list[dict]]:
    """A recorded session: its runs, the harness's file and its messages."""
    group = [r for r in runs.history() if r.get("session_id") == session_id]
    if not group:
        raise NotFound(f"no run recorded session {session_id!r}")
    harness_name = group[0].get("harness", "")
    harness = harnesses.ADAPTERS.get(harness_name)
    file = harness.session_file(session_id) if harness else None
    messages = []
    if file:
        stat = file.stat()
        messages = _messages_of(harness_name, str(file), stat.st_mtime_ns, stat.st_size)
    return group, file, messages


def server_info() -> dict:
    """GET /server: which machine this is, for apps that connect to several."""
    return {"hostname": socket.gethostname(), "os": platform.system().lower(),
            "home": str(Path.home()), "version": __version__}


def download_file(path: str) -> tuple[BinaryIO, Path]:
    """A file in any agent's folder, opened, for `/files/download`. `path` is absolute,
    `~/…` (your home folder) or relative to the tlon home; then the `/raw` rules apply in the
    agent's folder that holds it (the innermost, if folders nest)."""
    if not path or "\x00" in path:
        raise HTTPError(400, "send the file's `path`", reason="bad_args")
    full = os.path.expanduser(path) if path == "~" or path.startswith("~/") else path
    full = os.path.normpath(full if os.path.isabs(full) else paths.home() / full)
    found = []
    for name, root in registry.load().items():
        for base in {root.resolve(), Path(os.path.normpath(root.absolute()))}:
            if Path(full).is_relative_to(base):
                found.append((len(base.parts), name))
    if not found:
        raise HTTPError(403, f"{path!r} isn't in an agent's folder", reason="outside")
    try:
        return raw_file(max(found)[1], full)
    except HTTPError as exc:  # its words name the path as asked, as `/raw`'s do
        raise HTTPError(exc.code, str(exc).replace(repr(full), repr(path))
                        .replace(full, path), **exc.extra) from None


def agent_folder(name: str) -> Path:
    _known(name)
    return registry.load()[name]


def raw_file(name: str, path: str) -> tuple[BinaryIO, Path]:
    """A file in the agent's folder, opened, for `/raw`: attachments, files a thread mentions.
    NotFound for an unknown agent; HTTPError with a `reason` for the file."""
    root = agent_folder(name)
    try:
        return attachments.open_file(root, path)
    except attachments.Linked:
        raise HTTPError(403, f"{path!r} has other hard links: tlon doesn't serve it",
                        reason="linked") from None
    except attachments.Outside:
        raise HTTPError(403, f"{path!r} isn't in {name}'s folder", reason="outside") from None
    except FileNotFoundError as exc:
        raise HTTPError(404, str(exc).strip("'\""), reason="missing") from None
    except OSError:  # its message may name the real path: say only what was asked
        raise HTTPError(500, f"couldn't read {path!r}", reason="unreadable") from None


def image_file(name: str, path: str) -> tuple[BinaryIO, str, int]:
    """An image from anywhere in the user's home folder, opened, for `/image`: its stream,
    type and size. The agent must exist, but doesn't limit where the image is."""
    _known(name)
    try:
        return images.open_image(path)
    except OSError:  # its message may name the real path: say nothing of where
        raise HTTPError(500, "couldn't read that file", reason="unreadable") from None


def agent_dir(name: str, path: str, offset: int = 0) -> dict:
    """A folder of the agent's folder, for `/dir`: the same rules as `/raw`."""
    root = agent_folder(name)
    try:
        return folders.listing(root, path, offset)
    except attachments.Outside:
        raise Forbidden(f"{path!r} isn't in {name}'s folder") from None
    except FileNotFoundError as exc:
        raise NotFound(str(exc)) from None
    except OSError:  # its message may name the real path: say only what was asked
        raise HTTPError(500, f"couldn't list {path!r}") from None


def _skill(work, name: str, skill: str, *args):
    """Run a `skills` function on one of the agent's skills, its refusals as this module's
    errors, without absolute paths."""
    try:
        return _context(work, _agent(name), skill, *args)
    except skills.NotFound as exc:
        raise HTTPError(404, str(exc), reason="missing") from None
    except skills.Outside as exc:
        raise HTTPError(403, str(exc), reason=exc.reason) from None
    except OSError:  # its message may name the real path: say only what was asked
        raise HTTPError(500, f"couldn't read {args[0] if args else skill!r}",
                        reason="unreadable") from None


def _auto(work, name: str, path: str, *args):
    """Run an `autocontext` function on one of the things the agent reads automatically, its
    refusals as this module's errors."""
    try:
        return _context(work, _agent(name), path, *args)
    except skills.NotFound as exc:
        raise HTTPError(404, str(exc), reason="missing") from None
    except skills.Outside as exc:
        raise HTTPError(403, str(exc), reason=exc.reason) from None
    except OSError:  # its message may name the real path: say only what was asked
        verb = "save" if work is autocontext.save else "read"
        raise HTTPError(500, f"couldn't {verb} {path!r}", reason="failed" if verb == "save"
                        else "unreadable") from None


def _data(work, name: str, *args):
    """Run a `databases` function on the agent, its refusals as this module's errors."""
    agent = _agent(name)
    try:
        return work(agent, *args)
    except databases.Error as exc:
        shows_one = exc.extra.get("reason") == "address"  # `postgres://…` isn't a path here
        raise HTTPError(exc.code, scrub(str(exc), (agent.path, name), others=not shows_one),
                        **exc.extra) from None


def _connection(work, name: str, *args):
    """`_data`, for the `connections` that change agent.toml: git's refusals too."""
    try:
        roots = _folder_of(name)
        return scrub_push(_data(work, name, *args), *roots)
    except context.Refused as exc:
        reason = {context.Busy: "busy", context.Failed: "failed"}.get(type(exc), "bad_args")
        raise HTTPError(exc.code, _scrubbed(exc, name), **{"reason": reason, **exc.extra}) \
            from None


def _backup(work, *args):
    """Run a `backups`, `restores` or `recovery` function, its refusals as errors with a
    `reason` (`places.Failed`'s kind, for a place that can't be used)."""
    try:
        return work(*args)
    except databases.Error as exc:  # looking inside a copy
        raise HTTPError(exc.code, str(exc), **exc.extra) from None
    except (backups.Error, places.Failed, recovery.WrongKey) as exc:
        code, reason = 409, "key"
        if isinstance(exc, backups.Error):
            code, reason = exc.code, exc.reason
        elif isinstance(exc, places.Failed):
            code, reason = 400, exc.kind
        elif isinstance(exc, recovery.Typo):
            code, reason = 400, "typo"
        elif isinstance(exc, recovery.OtherKey):
            reason = "other_key"
        raise HTTPError(code, backups.sentences(str(exc)), reason=reason) from None


def set_backups(body: dict) -> dict:
    """PUT /backups: save, start the first backup of what was turned on, and say how it is."""
    warning = _backup(backups.configure, body)
    _backup(backups.start_asked)
    return {**_backup(backups.overview), **({"warning": warning} if warning else {})}


def run_backup(body: dict) -> dict:
    names = body.get("agents")
    if names is not None and (not isinstance(names, list)
                              or not all(isinstance(n, str) for n in names)):
        raise BadRequest("`agents` must be a list of agents' names")
    _backup(backups.start, names)
    return {}


def save_key(body: dict) -> dict:
    """PUT /backups/key: a key you have, this machine's or (`machine`) another one's."""
    machine = _optional_text(body, "machine")
    if machine is not None and not places.MACHINE.fullmatch(machine):
        raise BadRequest("`machine` must be a machine's name in the backups")
    return {"key": _backup(recovery.remember, body.get("key"), machine)}


def restore_backup(name: str, body: dict) -> dict:
    """POST /backups/agents/<name>/restore: a database's copy, or the files that are missing."""
    machine = _optional_text(body, "machine")
    if body.get("files") is True and "database" not in body:
        return _backup(restores.restore_files, name, machine, _optional_text(body, "copy"))
    return _backup(restores.restore_database, name, _text(body, "database"),
                   _text(body, "copy"), machine)


def look_inside(name: str, body: dict) -> dict:
    return _backup(restores.LOOKS.open, name, _text(body, "database"), _text(body, "copy"),
                   _optional_text(body, "machine"))


def _in_look(work, look: str, *args):
    return _backup(lambda: work(restores.LOOKS.agent(look), *args))


def data_download(name: str, database: str) -> tuple[BinaryIO, Path]:
    """A consistent copy of one of the agent's databases, opened, for `/data/<id>/download`."""
    try:
        return _data(databases.download, name, database)
    except BadRequest as exc:  # its agent.toml has a problem
        raise HTTPError(400, str(exc)) from None


def skill_raw(name: str, skill: str, path: str) -> tuple[BinaryIO, Path]:
    """A file of one of the agent's skills, opened, for `/skills/<skill>/raw`."""
    return _skill(skills.open_file, name, skill, path)


def _root(agent_name: str | None) -> Path | None:
    """The agent's folder, so tool paths inside it read as relative ones."""
    agent = registry.load().get(agent_name or "")
    return Path(agent) if agent else None


def thread(session_id: str, since: int = 0, from_turn: int = 0, with_steps: bool = True,
           to_turn: int | None = None, around_turn: int | None = None) -> dict:
    """A conversation as the harness saved it, with the tlon runs that took part: as a flat
    list of steps (`since` skips the ones the client has; `with_steps=False` sends none) and
    as turns (`from_turn` skips finished turns the client has, `to_turn` stops before that
    turn, and `around_turn` sends the turns around one: two before it and two after, for
    opening a conversation at a search match)."""
    now = _now()
    group, file, messages = _session(session_id)
    root = _root(group[0].get("agent"))
    steps = threads.steps(messages, root)
    summaries = [status.run_summary(r, now) for r in group]
    live = any(s["status"] == "running" for s in summaries)
    turns = threads.turns(messages, root, live, [r["started_at"] for r in summaries])
    if around_turn is not None:
        from_turn, to_turn = max(0, around_turn - AROUND), around_turn + AROUND + 1
    end = len(turns) if to_turn is None else max(from_turn, min(to_turn, len(turns)))
    sent = turns[from_turn:end]
    if any(t["files"] for t in sent):
        agent = _agent_or_none(group[0].get("agent"))
        context_files = context.ContextFiles(agent) if agent else None
        files = {}
        if root is not None:
            keys = {changes.key_of(f["path"], root, context_files)
                    for t in sent for f in t["files"]}
            files = changes.files_of(turns, messages, root, context_files, _signature_of(file),
                                     only=keys - {None}, agent_name=agent.name if agent else "")
        changes.annotate(sent, files, root, context_files)
    custom = titles.custom()
    return {
        "session_id": session_id,
        "agent": group[0].get("agent"),
        "harness": group[0].get("harness"),
        **_title(custom, group[0], session_id),
        "file": str(file) if file else None,
        "runs": summaries,
        "live": live,
        "total": len(steps),
        "since": since,
        "steps": steps[since:] if with_steps else [],
        "turn_total": len(turns),
        "from_turn": from_turn,
        "to_turn": end,
        "turns": sent,
        "subagents": subagents.listing(file),
    }


def thread_subagent(session_id: str, subagent_id: str) -> dict:
    """GET /threads/<session_id>/subagents/<id>: one subagent's conversation, from Tau's
    files."""
    group, file, _ = _session(session_id)
    try:
        return subagents.conversation(file, subagent_id, _root(group[0].get("agent")))
    except LookupError as exc:
        raise NotFound(str(exc)) from None


def _run_subagents(run: dict) -> list[dict]:
    """The subagents a run's agent started while that run was going."""
    harness = harnesses.ADAPTERS.get(run.get("harness", ""))
    if not harness or not run.get("session_id"):
        return []
    start = threads.seconds(run.get("started_at"))
    end = threads.seconds(run.get("ended_at"))  # None: still going
    found = []
    for summary in subagents.listing(harness.session_file(run["session_id"])):
        at = threads.seconds(summary.get("created_at"))
        if at is None or start is None or (start <= at and (end is None or at <= end)):
            found.append(summary)
    return found


def _agent_or_none(name: str | None) -> Agent | None:
    """The agent of a conversation, if it's still registered and its agent.toml loads."""
    try:
        return registry.get(name or "")
    except AgentError:
        return None


ABSOLUTE = re.compile(r"(?<![\w.~])/[^\s'\"]+")
PATH_END = r"""[/\s'"`:,;)\]]|$"""  # what may follow a whole path in a message


def _signature_of(file: Path | None) -> tuple | None:
    """A session file as a cache key: its path, mtime and size."""
    try:
        info = file.stat() if file else None
    except OSError:
        return None
    return (str(file), info.st_mtime_ns, info.st_size) if info else None


def scrub(message: str, *roots, others: bool = True) -> str:
    """A message without absolute paths: known folders (even with spaces in them) become
    short names, `~` for the home folder; whatever is left, `…` (unless `others` is False:
    then only the known folders are replaced, for messages that may hold `/command`s or
    URLs). A known folder is replaced only as a whole path: `/Users/al` in `/Users/alice`
    stays."""
    known = {}
    for root, name in [*roots, (Path.home(), "~"), (paths.home(), "~/.tlon")]:
        if root:
            for spelling in {str(root), os.path.realpath(root)}:
                known.setdefault(spelling.rstrip("/"), name)
    for spelling in sorted(known, key=len, reverse=True):
        if len(spelling) > 1:
            whole = re.compile(rf"(?<![\w.~/]){re.escape(spelling)}(?={PATH_END})")
            message = whole.sub(lambda _, name=known[spelling]: name, message)
    return ABSOLUTE.sub("…", message) if others else message


def _folder_of(name: str | None) -> list[tuple[Path, str]]:
    """The registered agent's folder, named by the agent, for `scrub`; none if unknown."""
    try:
        folder = registry.load().get(name or "") if name else None
    except AgentError:  # config.toml doesn't parse
        folder = None
    return [(Path(folder).expanduser(), name)] if folder else []


def _scrubbed(exc: Exception, name: str | None) -> str:
    """An error's message without absolute paths; the agent's folder is its name."""
    return scrub(str(exc), *_folder_of(name))


def _changes_of(session_id: str):
    """A conversation's changed files, ready to reconstruct: its agent (or None), folder,
    context files, turns (as the thread route groups them, `running` included) and a
    function that loads the files (only those it's given keys of)."""
    try:
        group, file, messages = _session(session_id)
    except NotFound as exc:
        raise HTTPError(404, str(exc).strip("'\""), reason="unknown_session") from None
    root = _root(group[0].get("agent"))
    if root is None:
        raise HTTPError(404, f"{group[0].get('agent')!r} isn't a registered agent anymore",
                        reason="unknown_agent")
    agent = _agent_or_none(group[0].get("agent"))
    context_files = context.ContextFiles(agent) if agent else None
    now = _now()
    live = any(status.run_summary(r, now)["status"] == "running" for r in group)
    turns = threads.turns(messages, root, live, [r["started_at"] for r in group])

    def load(paths: list) -> dict:
        keys = {changes.key_of(p, root, context_files) for p in paths} - {None}
        return changes.files_of(turns, messages, root, context_files, _signature_of(file),
                                only=keys, agent_name=agent.name if agent else "")

    return agent, root, context_files, turns, load


def _changes(root: Path, work, *args):
    """Run a `changes` answer; its refusals (and git's) as errors with a `reason` and no
    absolute path."""
    try:
        return work(*args)
    except changes.Refused as exc:
        raise HTTPError(exc.code, scrub(str(exc), (root, ".")), reason=exc.reason) from None
    except context.Refused as exc:
        reason = {context.Busy: "busy", context.Invalid: "bad_args",
                  context.NotFound: "missing"}.get(type(exc), "failed")
        extra = {"reason": reason, **exc.extra}
        if "files" in extra:
            extra["files"] = [changes.public(f) if os.path.isabs(f) else f
                              for f in extra["files"]]
        raise HTTPError(exc.code, scrub(str(exc), (root, "the agent's folder")),
                        **extra) from None


def _turn_of(turns: list[dict], raw) -> dict:
    """A `turn` argument: an int, or a string of digits (from a query)."""
    if isinstance(raw, bool) or not (isinstance(raw, int) or (
            isinstance(raw, str) and re.fullmatch(r"\d{1,9}", raw))):
        n = -1
    else:
        n = int(raw)
    if not 0 <= n < len(turns):
        raise HTTPError(400, f"`turn` must be a turn of this conversation (0 to "
                             f"{len(turns) - 1})", reason="bad_args")
    return turns[n]


def thread_file(session_id: str, query: dict) -> dict:
    """GET /threads/<id>/files?path=&turn=&scope=turn|chat"""
    scope = query.get("scope", ["turn"])[0]
    if scope not in ("turn", "chat"):
        raise HTTPError(400, "`scope` must be turn or chat", reason="bad_args")
    agent, root, context_files, turns, load = _changes_of(session_id)
    turn = None
    if scope == "turn" or "turn" in query:
        turn = _turn_of(turns, query.get("turn", [None])[0])["index"]
    path = _path(query)
    return _changes(root, changes.file_change, load([path]), root, context_files, path, scope,
                    turn)


def thread_learned(session_id: str, n: str) -> dict:
    """GET /threads/<id>/turns/<n>/learned"""
    agent, root, context_files, turns, load = _changes_of(session_id)
    turn = _turn_of(turns, n)
    files = load([f["path"] for f in turn["files"]])
    return _changes(root, changes.learned, agent.name if agent else "", files, root,
                    context_files, turn)


def thread_undo(session_id: str, body: dict) -> dict:
    """POST /threads/<id>/files/undo {path, turn, token, push}"""
    agent, root, context_files, turns, load = _changes_of(session_id)
    if agent is None:
        raise HTTPError(404, "the conversation's agent.toml doesn't load", reason="unknown_agent")
    turn = _turn_of(turns, body.get("turn"))
    files = load([body.get("path")])
    return _changes(root, changes.undo, agent, session_id, files, root, context_files, turn,
                    body)


def edit_thread(session_id: str, body: dict, chats: Chats | None = None) -> dict:
    """PATCH /threads/<session_id>: its `title` (empty or null goes back to the automatic one),
    whether you're `done` with it, whether it's `unread` (and `until` when you read it), or
    several: then none changes if one can't."""
    now = _now().timestamp()  # a message sent from here on counts as newer
    group = [r for r in runs.history() if r.get("session_id") == session_id]
    if not group:
        raise NotFound(f"no run recorded session {session_id!r}")
    if not body.keys() & {"title", "done", "unread"}:
        raise BadRequest("send `title`: the new title, or \"\" for the automatic one; or `done` "
                         "or `unread`: true or false")
    for flag in ("done", "unread"):
        if flag in body and not isinstance(body[flag], bool):
            raise BadRequest(f"`{flag}` must be true or false")
    until = _until(body, now)
    try:
        if "title" in body:
            titles.clean(body["title"])
        if "done" in body:
            _set_done(group, body["done"], now, chats)
        if "unread" in body and (not body["unread"]
                                 or _states(chats)(group)["state"] == "turn"):
            active.read(session_id, body["unread"], until)
        if "title" in body:
            titles.rename(session_id, body["title"])
            search.changed()  # its title piece is out of date
    except ValueError as exc:
        raise BadRequest(str(exc)) from None
    return {"session_id": session_id, "agent": group[0].get("agent"),
            **_title(titles.custom(), group[0], session_id), **_states(chats)(group)}


def _until(body: dict, now: float) -> float:
    """Up to when you've read a conversation: its `state_at` as the app showed it, or now."""
    if "until" not in body:
        return now
    until = threads.seconds(body["until"]) if isinstance(body["until"], str) else None
    if until is None or body.get("unread") is not False:
        raise BadRequest("`until` goes with `unread`: false, and is a time, as in `state_at`")
    return min(max(until, 0.0), now)


def _set_done(group: list[dict], done: bool, now: float, chats: Chats | None) -> None:
    """Keep that you're done with a conversation, or that it's still active, if that changes
    anything. A job's that you kept and never wrote in goes back to no state. You've read it,
    then."""
    session_id, state = group[0]["session_id"], _states(chats)(group)["state"]
    if done and state == "working":
        raise Conflict("the agent is still working in this conversation", reason="busy")
    if done and state == "turn":
        active.mark(session_id, True if active.wrote(group) else None, now)
        active.read(session_id, False, now)
    elif not done and not runs.unsent(group) and (state in ("done", None)
                                                  or active.load()["chats"].get(session_id,
                                                                                (False,))[0]):
        active.mark(session_id, False, now)
        active.read(session_id, False, now)


def search_route(query: dict) -> dict:
    group = query.get("group", ["message"])[0]
    try:
        return search.search(query.get("q", [""])[0], _int(query, "limit", 20, 1, 200),
                             _int(query, "offset", 0, 0, 100_000), group,
                             query.get("agent", [""])[0] or None)
    except search.QueryError as exc:
        raise BadRequest(str(exc)) from None
    except search.sqlite3.Error as exc:  # the index is locked or broken
        raise HTTPError(500, f"search index error: {exc}") from None


def thread_call(session_id: str, call_id: str) -> dict:
    """One tool call of a conversation, with its whole arguments and output."""
    group, _, messages = _session(session_id)
    call = threads.find_call(messages, call_id, _root(group[0].get("agent")))
    if call is None:
        raise NotFound(f"no tool call {call_id!r} in session {session_id!r}")
    return call


STDERR_TAIL = 4000  # characters of a run's stderr that run details include
STDERR_WINDOW = 256 * 1024  # bytes read from the end of a job's shared stderr file


def run_detail(ref: str) -> dict:
    try:
        run = runs.find(ref)
    except AgentError as exc:
        raise NotFound(str(exc)) from None
    now = _now()
    detail = status.run_summary(run, now)
    detail.update(agent=run.get("agent"), prompt=run.get("prompt"),
                  session_id=run.get("session_id"), final_text="", transcript=[])
    log = Path(run["log"]) if run.get("log") else None
    harness = harnesses.ADAPTERS.get(run.get("harness", ""))
    if log and log.is_file() and harness:
        output = log.read_text(encoding="utf-8", errors="replace")
        detail["final_text"] = harness.final_text(output)
        detail["transcript"] = harness.transcript(output)
    history = runs.history()
    detail["stderr"] = _stderr_tail(run, history)
    detail["error"] = _error_line(detail) if detail["status"] == "failed" else None
    detail["retries"] = [status.run_summary(r, now, read_log=False)
                         for r in _automatic_retries(run, history)]
    detail["attempt"] = _attempt(run, history)
    detail["subagents"] = _run_subagents(run)
    return detail


def _attempt(run: dict, history: list[dict]) -> int:
    """Which attempt of its job's run this is: 1, or 2 for its first automatic retry, …"""
    by_id = {r["run_id"]: r for r in history}
    n, seen = 1, {run["run_id"]}
    while run.get("retry") and run.get("resumed_from") in by_id \
            and run["resumed_from"] not in seen:
        run = by_id[run["resumed_from"]]
        seen.add(run["run_id"])
        n += 1
    return n


def _stderr_tail(run: dict, history: list[dict]) -> str:
    """The end of a run's own part of its stderr. A run started from the API writes to its
    own file, and so do the automatic retries that follow it; scheduled runs share their
    job's (launchd appends every run, and every skipped one, to one file). Either way the
    run's part goes from its "run <id> started" line to the next run's (or skip's) line; a
    shared file without that line has nothing of it."""
    agent = run.get("agent") or ""
    by_id = {r["run_id"]: r for r in history}
    first, seen = run, {run["run_id"]}
    while first.get("retry") and first.get("resumed_from") in by_id \
            and first["resumed_from"] not in seen:
        first = by_id[first["resumed_from"]]
        seen.add(first["run_id"])
    own = paths.logs_dir() / agent / f"{first['run_id']}.err.log"
    if own.is_file():
        file, shared = own, False
    elif first.get("job"):
        file, shared = paths.logs_dir() / agent / f"{first['job']}.err.log", True
    else:
        return ""
    try:
        with file.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - STDERR_WINDOW))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    owner = not shared and first is run  # what it wrote before its start line is its own too
    return _section(text, agent, run["run_id"], owner)[-STDERR_TAIL:].strip("\n")


def _section(text: str, agent: str, run_id: str, owner: bool) -> str:
    """The lines of `text` that belong to this run (see `_stderr_tail`). The `owner` of a
    file also has what comes before its start line, or the whole file if it has none."""
    lines = text.splitlines()
    name = re.escape(agent)
    start = re.compile(rf"^{name}: run {re.escape(run_id[:8])} started")
    found = next((i for i in range(len(lines) - 1, -1, -1) if start.match(lines[i])), None)
    if found is None and not owner:
        return ""
    # Another run's start, a skipped start (paused, or not due), or a catch-up's first line.
    other = re.compile(rf"^{name}: (run \w+ started|\S+ .*, so this (scheduled run|catch-up) "
                       rf"was skipped|\S+ missed .*; running it now to catch up)")
    after = -1 if found is None else found
    end = next((i for i in range(after + 1, len(lines)) if other.match(lines[i])), len(lines))
    return "\n".join(lines[0 if owner else found:end])


def _why_failed(run: dict) -> str:
    """`_error_line` of a failed run that's over."""
    return _why_failed_of(run["run_id"], run.get("log") or "")


@functools.lru_cache(maxsize=256)
def _why_failed_of(run_id: str, log: str) -> str:
    """Kept by run: it's over, so its log and stderr stay as they are."""
    history = runs.history()
    run = next(r for r in history if r["run_id"] == run_id)
    harness = harnesses.ADAPTERS.get(run.get("harness", ""))
    try:
        steps = harness.transcript(Path(log).read_text(encoding="utf-8", errors="replace"))
    except (AttributeError, OSError):  # no such harness, or no log
        steps = []
    return _error_line({"agent": run.get("agent") or "", "transcript": steps,
                        "stderr": _stderr_tail(run, history), "exit_code": run["exit_code"]})


def _error_line(detail: dict) -> str:
    """Why a failed run failed, in one line: its last error step, else the last line of its
    stderr that isn't tlon's own bookkeeping (run started, exited, resuming), else tlon's
    "exited with" line, else its exit code."""
    for step in reversed(detail["transcript"]):
        text = str(step.get("text") or "").strip()
        if step.get("kind") == "error" and text:
            return text.splitlines()[0][:300]
    own = re.compile(rf"^{re.escape(detail['agent'])}: (run \w+ started|continue with|resuming run"
                     rf"|\S+ exited with|\S+ is paused)")
    lines = [line.strip().removeprefix("tlon: ") for line in detail["stderr"].splitlines()
             if line.strip()]
    for line in reversed(lines):
        if not own.match(line):
            return line[:300]
    for line in reversed(lines):
        exited = re.match(rf"^{re.escape(detail['agent'])}: (\S+ exited with \d+)", line)
        if exited:
            return exited.group(1)
    return f"exit {detail['exit_code']}"


def _automatic_retries(run: dict, history: list[dict]) -> list[dict]:
    """The automatic retries that followed a run (each resumes the one before), in order."""
    chain, previous = [], run["run_id"]
    while True:
        nxt = next((r for r in history if r.get("retry") and r.get("resumed_from") == previous),
                   None)
        if nxt is None:
            return chain
        chain.append(nxt)
        previous = nxt["run_id"]


def agent_file(name: str, relative: str) -> dict:
    """Only files the agent loads: its context files and its skills' SKILL.md."""
    try:
        agent = registry.get(name)
    except AgentError as exc:  # unknown, or its agent.toml has a problem: no paths
        raise NotFound(_scrubbed(exc, name)) from None
    return _context(context.read, agent, relative)


REMOTE = re.compile(r"\b[\w+.-]+://\S+|\b[\w.-]+@[\w.-]+:[^\s'\"]+")


def scrub_push(result, *roots):
    """A save's answer with its `push_error` (git's own words) free of paths and remote
    addresses (which may hold a token)."""
    if isinstance(result, dict) and result.get("push_error"):
        error = REMOTE.sub("the remote", result["push_error"])
        result = {**result, "push_error": scrub(error, *roots)}
    return result


def _context(work, agent: Agent, *args):
    """Run a `context` function on an agent, its refusals as this module's errors, without
    absolute paths (they name the repository: the agent's folder or the tlon home)."""
    roots = [(agent.path, agent.name)]
    try:
        return scrub_push(work(agent, *args), *roots)
    except context.NotFound as exc:
        raise NotFound(scrub(str(exc), *roots)) from None
    except context.Invalid as exc:
        raise BadRequest(scrub(str(exc), *roots)) from None
    except context.Conflict as exc:
        raise Conflict(scrub(str(exc), *roots), **exc.extra) from None
    except context.Busy as exc:
        raise Unavailable(scrub(str(exc), *roots), **exc.extra) from None
    except context.Refused as exc:
        raise HTTPError(exc.code, scrub(str(exc), *roots), **exc.extra) from None


def _path(query: dict) -> str:
    return query.get("path", [""])[0]


def context_get(name: str, rest: list[str], query: dict):
    """GET /agents/<name>/context, /history, /commits and /commits/<sha>."""
    agent = _agent(name)
    match rest:
        case ["context"]:
            return _context(context.overview, agent)
        case ["history"]:
            return _context(context.history, agent, _path(query),
                            _int(query, "limit", 50, 1, 500))
        case ["commits"]:
            return _context(context.commits, agent, _int(query, "limit", 20, 1, 500),
                            query.get("by", [""])[0] or None,
                            bool(_int(query, "context", 0, 0, 1)))
        case ["commits", sha]:
            return _context(context.commit, agent, sha)
    raise NotFound("not found")


def _int(query: dict, key: str, default: int, low: int, high: int) -> int:
    raw = query.get(key, [str(default)])[0]
    try:
        value = int(raw)
    except ValueError:
        raise BadRequest(f"`{key}` must be a whole number") from None
    if not low <= value <= high:
        raise BadRequest(f"`{key}` must be from {low} to {high}")
    return value


def open_chat(chats: Chats, name: str, body: dict) -> dict:
    """Start a chat with an agent, or continue one of its conversations (`session_id`), on
    the agent's model or on `model` (`provider/id`) and `thinking`, for this conversation only.
    A conversation a headless run is working in can't be opened (409 `running`): two harness
    processes would write one session file."""
    try:
        agent = registry.get(name)
    except AgentError as exc:
        raise NotFound(_scrubbed(exc, name)) from None
    if harnesses.get(agent.harness).driver is None:
        raise BadRequest(f"chatting from apps doesn't support {agent.harness} yet; "
                         "only Tau and Claude Code agents for now")
    unknown = sorted(set(body) - {"session_id", "model", "thinking"})
    if unknown:
        raise BadRequest(f"unknown field `{unknown[0]}`; send session_id, model or thinking")
    model, thinking = body.get("model"), body.get("thinking")
    if model is not None and not manifest.is_model(model):
        raise BadRequest("`model` must be `provider/id`")
    if thinking is not None and (not isinstance(thinking, str) or not thinking.strip()):
        raise BadRequest("`thinking` must be a thinking level, such as `high`")
    session_id = body.get("session_id")
    if session_id is not None:
        if not isinstance(session_id, str) or not any(
                r.get("session_id") == session_id and r.get("agent") == name
                for r in runs.history()):
            raise NotFound(f"{name} has no recorded session {session_id!r}")
        with _STARTS:
            # Joining a chat this server has open (or is opening) on it: `Chats` shares it.
            if not (any(c.session_id == session_id for c in chats.all())
                    or _OPENING.get(session_id)):
                _no_run_in(session_id)
            _OPENING[session_id] = _OPENING.get(session_id, 0) + 1
    try:
        return chats.open(name, session_id, model, thinking).info()
    except BadArgs as exc:  # a thinking level the model doesn't have
        raise HTTPError(400, str(exc), reason="bad_args") from None
    except AgentError as exc:  # the harness's own words may hold `/command`s: folders only
        raise AgentError(scrub(str(exc), *_folder_of(name), others=False)) from None
    finally:
        if session_id is not None:
            with _STARTS:
                _OPENING[session_id] -= 1
                if not _OPENING[session_id]:
                    del _OPENING[session_id]


def _no_run_in(session_id: str) -> None:
    """409 `running` if a run is working in the session: one this server is starting, or a
    recorded one still running (started here, by the CLI or by launchd). This server's own
    chats don't count: `Chats` gives one chat per session."""
    run_id = _CLAIMS.get(("session", session_id))
    if run_id is None:
        busy = _running(lambda r: r.get("session_id") == session_id
                        and not (r.get("mode") == "chat" and r.get("pid") == os.getpid()))
        run_id = busy["run_id"] if busy else None
    if run_id:
        raise HTTPError(409, f"run {run_id[:8]} is working in this conversation; open it "
                             "again once that run ends", reason="running", run_id=run_id)


# Agent settings and Tau's models


def _registered(name: str) -> Path:
    """A registered agent's folder (its agent.toml may not load); 404 `unknown_agent`."""
    folder = registry.load().get(name)
    if folder is None:
        raise HTTPError(404, f"unknown agent {name!r}", reason="unknown_agent")
    return Path(folder).expanduser()


def _settings(name: str, work, *args):
    """Run a `settings` function on the agent's folder; its refusals as errors with a
    `reason` and no absolute path."""
    root = _registered(name)
    try:
        return scrub_push(work(name, root, *args), (root, name), (root.resolve(), name))
    except context.Refused as exc:
        reason = {context.Busy: "busy", context.Failed: "failed"}.get(type(exc), "bad_args")
        extra = {"reason": reason, **exc.extra}
        raise HTTPError(exc.code, scrub(str(exc), (root, name), (root.resolve(), name)),
                        **extra) from None


def agent_settings(name: str) -> dict:
    result = _settings(name, settings.read)
    if "error" in result:
        root = _registered(name)
        result["error"] = scrub(result["error"], (root, name), (root.resolve(), name))
    return result


def tau_models(query: dict) -> dict:
    """GET /tau/models: what Tau offers, run in the agent's folder (else the tlon home)."""
    name = query.get("agent", [""])[0]
    refresh = bool(_int(query, "refresh", 0, 0, 1))
    if name:
        folder = _registered(name)
        try:
            harness = tomllib.loads((folder / "agent.toml").read_text(encoding="utf-8")) \
                .get("harness", "tau")
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            harness = "tau"  # can't tell: Tau's models don't depend on agent.toml
        if harness != "tau":
            raise HTTPError(400, f"{name} runs on {harness}; only Tau agents have Tau's "
                                 "models", reason="not_tau")
    else:
        folder = paths.home() if paths.home().is_dir() else Path.home()
    try:
        found = taumodels.models(folder.resolve(), refresh)
    except taumodels.Failed as exc:
        roots = [(folder, name), (folder.resolve(), name)] if name else []
        raise HTTPError(502, scrub(str(exc), *roots), reason="tau_failed",
                        stderr=scrub(exc.stderr, *roots)) from None
    return {**found, "scoped": {"models": scoped.for_all()}}


# Actions: runs, pausing and editing jobs


def _agent(name: str) -> Agent:
    _known(name)
    try:
        return registry.get(name)
    except AgentError as exc:  # its agent.toml has a problem
        raise BadRequest(scrub(str(exc), (agent_folder(name), name))) from None


def _job_of(name: str, job: str) -> Agent:
    agent = _agent(name)
    if job not in agent.jobs:
        raise NotFound(f"{name} has no job {job!r}")
    return agent


def _find_run(ref: str) -> dict:
    try:
        return runs.find(ref)
    except AgentError as exc:
        raise NotFound(str(exc)) from None


def _running(match) -> dict | None:
    """The newest run that `match`es and is still running."""
    now = _now()
    return next((r for r in reversed(runs.history()) if match(r)
                 and status.run_summary(r, now, read_log=False)["status"] == "running"), None)


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BadRequest(f"`{key}` must be a non-empty string")
    return value


def start_run(agent: str, args: list[str], stdin: str | None = None,
              timeout: float = START_TIMEOUT, check=None,
              claims: list[tuple[str, ...]] | None = None) -> dict:
    """Start `tlon <args>` in the background with a new run id, and return the run once it
    has recorded its start. It runs in its own session, so it outlives this server; its
    stderr goes to `logs/<agent>/<run_id>.err.log`.

    `check` (raising if the run's target is busy) and the spawn happen holding `_STARTS`,
    and `claims` mark its targets busy until the run has recorded its start; the wait for
    that is outside the lock."""
    run_id = runs.new_id()
    err = paths.logs_dir() / agent / f"{run_id}.err.log"
    err.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-P", "-m", "tlon.cli", *args, "--run-id", run_id]
    claims = claims or []
    with _STARTS:
        if check:
            check()
        with err.open("w", encoding="utf-8") as stderr:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True, text=True)
        for key in claims:
            _CLAIMS[key] = run_id
    try:
        return _started(agent, proc, run_id, err, stdin, timeout)
    finally:
        with _STARTS:
            for key in claims:
                if _CLAIMS.get(key) == run_id:
                    del _CLAIMS[key]


def _started(agent: str, proc: subprocess.Popen, run_id: str, err: Path, stdin: str | None,
             timeout: float) -> dict:
    """Send the run its prompt and wait for it to record its start (see `start_run`)."""
    if stdin is not None:
        try:
            proc.stdin.write(stdin)
            proc.stdin.close()
        except OSError:  # it ended early; its stderr says why
            pass
    threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it ends
    deadline = time.monotonic() + timeout
    while True:
        ended = proc.poll() is not None
        run = next((r for r in reversed(runs.history(ideas=True)) if r["run_id"] == run_id),
                   None)
        if run:
            detail = status.run_summary(run, _now(), read_log=False)
            detail.update(agent=run.get("agent"), session_id=run.get("session_id"))
            return detail
        if ended:
            lines = [line for line in err.read_text(encoding="utf-8").splitlines()
                     if line.strip()]
            reason = lines[-1].removeprefix("tlon: ") if lines else f"exit {proc.returncode}"
            # The CLI's own words may hold `/login`-style commands or URLs: folders only.
            raise AgentError(scrub(f"the run didn't start: {reason}", *_folder_of(agent),
                                   others=False))
        if time.monotonic() > deadline:
            # Stop it (and its harness: same process group), so it can't start late, unseen.
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:  # it just ended
                pass
            raise AgentError(scrub(f"the run didn't start within {timeout:g}s, so it was "
                                   f"stopped; see {err}"))
        time.sleep(0.05)


def run_job(name: str, job: str) -> dict:
    _job_of(name, job)
    return start_run(name, ["run", name, "--job", job], check=lambda: _job_free(name, job),
                     claims=[("job", name, job)])


def _job_free(name: str, job: str) -> None:
    """409 if the job has a run: one this server is starting, or one still running."""
    run_id = _CLAIMS.get(("job", name, job))
    if run_id is None:
        busy = _running(lambda r: r.get("agent") == name and r.get("job") == job)
        run_id = busy["run_id"] if busy else None
    if run_id:
        raise HTTPError(409, f"{job} is already running (run {run_id[:8]})")


def run_prompt(name: str, body: dict) -> dict:
    _agent(name)
    return start_run(name, ["run", name, "-p", "-"], _text(body, "prompt"))


def retry_run(chats: Chats, ref: str) -> dict:
    from tlon import cli  # cli imports this module

    run = _find_run(ref)
    if status.run_summary(run, _now(), read_log=False)["status"] == "running":
        raise HTTPError(409, f"run {run['run_id'][:8]} is still running")
    _agent(run.get("agent", ""))
    try:
        first, job = cli.retry_plan(run)
    except AgentError as exc:
        raise BadRequest(_scrubbed(exc, run.get("agent"))) from None
    claims = [("retry", run["run_id"])]
    if job:
        claims.append(("job", first["agent"], job))
    elif first.get("mode") == "resume":
        claims.append(("session", first.get("session_id")))

    def check() -> None:
        again = _CLAIMS.get(("retry", run["run_id"]))
        if again is None:
            found = _running(lambda r: r.get("retry_of") == run["run_id"])
            again = found["run_id"] if found else None
        if again:
            raise HTTPError(409, f"run {run['run_id'][:8]} is already being retried "
                                 f"(run {again[:8]})")
        if job:
            _job_free(first["agent"], job)
        elif first.get("mode") == "resume":
            _session_free(chats, first.get("session_id"))

    return start_run(run["agent"], ["retry", run["run_id"]], check=check, claims=claims)


def _session_free(chats: Chats, session_id: str | None) -> None:
    """409 if a chat has the session open (or is opening it), or a run is working in it."""
    if any(c.session_id == session_id for c in chats.all()) or _OPENING.get(session_id or ""):
        raise HTTPError(409, "the conversation is open in a chat; send the message there")
    run_id = _CLAIMS.get(("session", session_id or ""))
    if run_id is None:
        busy = _running(lambda r: r.get("session_id") == session_id)
        run_id = busy["run_id"] if busy else None
    if run_id:
        raise HTTPError(409, f"the conversation is busy with run {run_id[:8]}")


def resume_run(chats: Chats, ref: str, body: dict) -> dict:
    run = _find_run(ref)
    message = _text(body, "message")
    _agent(run.get("agent", ""))
    if not run.get("session_id"):
        raise BadRequest(f"run {run['run_id'][:8]} has no recorded session to resume")
    return start_run(run["agent"], ["resume", run["run_id"], "-p", "-"], message,
                     check=lambda: _session_free(chats, run["session_id"]),
                     claims=[("session", run["session_id"])])


def pause(name: str, job: str | None, flag: bool) -> dict:
    """Pause or resume one job, or every job of the agent."""
    agent = _job_of(name, job) if job else _agent(name)
    if not agent.jobs:
        raise BadRequest(f"{name} has no jobs")
    names = jobs.set_paused(agent, [job] if job else None, flag)
    warning = jobs.pause_warning(agent, names) if flag else None
    if job:
        result = status.job_summary(agent, job)
    else:
        result = {"paused": flag,
                  "jobs": [status.job_summary(agent, j) for j in sorted(agent.jobs)]}
    return {**result, "warning": warning} if warning else result


def edit_job(name: str, job: str, body: dict) -> dict:
    """PATCH /agents/<name>/jobs/<job>: `schedule`, `prompt`, `retries`, and `push` (true
    unless false: apps from before it existed expect job edits to be pushed)."""
    agent = _job_of(name, job)
    fields = {k: v for k, v in body.items() if k != "push"}
    try:
        push = context._push_flag({"push": body.get("push", True)})
        result = jobs.edit(agent, job, fields, push)
    except context.Invalid as exc:
        raise HTTPError(400, str(exc), reason="bad_args") from None
    except AgentError as exc:  # a bad field, or the edit wouldn't load: no paths
        raise BadRequest(_scrubbed(exc, name)) from None
    except context.Refused as exc:  # git can't take the commit now: as settings saves say it
        reason = {context.Busy: "busy", context.Failed: "failed"}.get(type(exc), "bad_args")
        raise HTTPError(exc.code, _scrubbed(exc, name), **{"reason": reason, **exc.extra}) \
            from None
    roots = _folder_of(name)
    result = scrub_push(result, *roots)
    if result.get("warning"):  # launchctl's words: may name the plist's path
        result = {**result, "warning": scrub(result["warning"], *roots)}
    return {"job": status.job_summary(registry.get(name), job), **result}


NEW_FIELDS = {"name", "title", "mission", "description", "harness", "model", "thinking", "dream",
              "path", "push", "look"}


def _optional_text(body: dict, key: str) -> str | None:
    value = body.get(key)
    if value is not None and not isinstance(value, str):
        raise BadRequest(f"`{key}` must be a string")
    return value


def create_agent(body: dict) -> dict:
    """POST /agents: `tlon new` from the app. `name` is required; `mission` (empty: the agent
    asks for it in its first chat), `title` (the name apps show; default the name),
    `description` (one line), `harness` (default: config.toml's,
    or tau), `model` (the harness's; default config.toml's), `thinking` (Tau agents; default
    Tau's), `dream` (default true), `path` (absolute or `~/…`; default the home's agents/
    folder), `push` (default true) and `look` (every part; default: generated) are
    optional. Returns the agent as `GET /agents/<name>`
    does, plus `committed`, `pushed`, `push_error` and, if launchd couldn't take its dream
    job, `warning`."""
    unknown = sorted(set(body) - NEW_FIELDS)
    if unknown:
        raise BadRequest(f"unknown field `{unknown[0]}`")
    name = _text(body, "name")
    mission, description = _optional_text(body, "mission"), _optional_text(body, "description")
    title = _optional_text(body, "title") or ""
    harness, path = _optional_text(body, "harness") or None, _optional_text(body, "path") or None
    model = _optional_text(body, "model") or None
    thinking = _optional_text(body, "thinking") or None
    description = (description or "").strip()
    if "\n" in description or "\r" in description:
        raise BadRequest("`description` must be one line")
    dream, push = body.get("dream", True), body.get("push", True)
    for key, value in (("dream", dream), ("push", push)):
        if not isinstance(value, bool):
            raise BadRequest(f"`{key}` must be true or false")
    if path and not Path(path).expanduser().is_absolute():
        raise BadRequest("`path` must be absolute, or start with ~/")
    home = (paths.home(), "~/.tlon")
    try:
        # Its commit moves HEAD on the simple path: never in the middle of a temp-index one.
        with context.WRITING:
            agent, note = create.create(name, mission=mission, description=description,
                                        path=path, dream=dream, harness=harness, push=False,
                                        model=model, thinking=thinking, title=title,
                                        parts=body.get("look"))
    except create.Exists as exc:
        raise Conflict(scrub(str(exc), home), reason="exists") from None
    except AgentError as exc:  # a bad name, harness, model or thinking level
        raise BadRequest(scrub(str(exc), home)) from None
    committed = note.startswith("committed")
    pushed, error = context._push(paths.home()) if push and committed else (False, None)
    result = {"committed": committed, "pushed": pushed, "push_error": error}
    if agent.jobs and scheduler.available():
        try:
            backend = scheduler.require()
            for job in agent.jobs:
                backend.install(agent, job, scheduler.executable(), scheduler.durable_path())
        except AgentError as exc:  # it's created; `tlon schedule` can install the job later
            result["warning"] = str(exc)
    roots = [(agent.path, agent.name), home]
    result = scrub_push(result, *roots)
    if result.get("warning"):
        result["warning"] = scrub(result["warning"], *roots)
    return {**agent_status(agent.name), **result}


def agent_apps(servers: apps.Servers | None, action: str, name: str, *args):
    """`apps.Servers.<action>` on the agent (and app); its refusals with a `reason`."""
    agent = _agent(name)
    try:
        return getattr(servers or apps.Servers(), action)(agent, *args)
    except apps.Refused as exc:
        raise HTTPError(exc.code, str(exc), reason=exc.reason) from None


def post(chats: Chats, parts: list[str], body: dict, query: dict | None = None,
         app_servers: apps.Servers | None = None):
    """The JSON for a POST under /api/v1."""
    query = query or {}
    match parts:
        case ["agents"]:
            return create_agent(body)
        case ["agents", name, "apps", app_id, ("start" | "stop" | "touch") as action]:
            return agent_apps(app_servers, action, name, app_id)
        case ["agents", name, "files", ("diff" | "merge") as action]:
            work = context.preview if action == "diff" else context.merge
            return _context(work, _agent(name), _path(query), body)
        case ["agents", name, "commits", sha, "revert"]:
            return _context(context.revert, _agent(name), sha, body)
        case ["agents", name, "chats"]:
            return open_chat(chats, name, body)
        case ["agents", name, "runs"]:
            return run_prompt(name, body)
        case ["agents", name, "ideas"]:
            return new_ideas(name)
        case ["agents", name, "ideas", idea, "used"]:
            return use_idea(name, idea)
        case ["agents", name, ("pause" | "resume") as action]:
            return pause(name, None, action == "pause")
        case ["agents", name, "jobs", job, "run"]:
            return run_job(name, job)
        case ["agents", name, "jobs", job, ("pause" | "resume") as action]:
            return pause(name, job, action == "pause")
        case ["agents", name, "data"]:
            return _connection(connections.connect, name, body)
        case ["agents", name, "data", "test"]:
            return _data(connections.test, name, body)
        case ["agents", name, "data", "reader"]:
            return _data(connections.make_reader, name, body)
        case ["agents", name, "data", database, "check"]:
            return _data(connections.check, name, database)
        case ["agents", name, "data", database, "query"]:
            return _data(databases.query, name, database, body.get("sql"))
        case ["backups", "run"]:
            return run_backup(body)
        case ["backups", "key"]:
            return {"key": _backup(recovery.ensure)}
        case ["backups", "agents", name, "restore"]:
            return restore_backup(name, body)
        case ["backups", "agents", name, "look"]:
            return look_inside(name, body)
        case ["backups", "looks", look, "query"]:
            return _in_look(databases.query, look, "copy", body.get("sql"))
        case ["runs", ref, "retry"]:
            return retry_run(chats, ref)
        case ["runs", ref, "resume"]:
            return resume_run(chats, ref, body)
        case ["threads", session_id, "files", "undo"]:
            return thread_undo(session_id, body)
        case ["chats", chat_id, "messages"]:
            text = body.get("text", "")
            files = body.get("attachments") or []
            if not isinstance(text, str) or not (text.strip() or files):
                raise BadRequest("`text` must be a non-empty string")
            auto_title = body.get("auto_title", True)
            if not isinstance(auto_title, bool):
                raise BadRequest("`auto_title` must be true or false")
            chat = _chat(chats, chat_id)
            paths = _message_files(chat.agent.path, files) if files else []
            if paths:
                text = threads.attach(text, paths)
            images = [chat.agent.path / p for p in paths
                      if Path(p).suffix.lower() in threads.IMAGE_TYPES]
            return {"sent": chat.say(text, auto_title=auto_title, images=images)}
        case ["chats", chat_id, "abort"]:
            return _chat(chats, chat_id).abort()
        case ["chats", chat_id, "model"]:
            chat = _model_chat(chats, chat_id)
            try:
                return chat.set_model(_text(body, "provider"), _text(body, "model"))
            except drivers.BadModel as exc:
                raise BadRequest(str(exc)) from None
        case ["chats", chat_id, "commands", name]:
            return run_command(_chat(chats, chat_id), name, body)
        case ["chats", chat_id, "subagents"]:
            return _subagent_call(lambda: _tau_chat(chats, chat_id).set_subagents(
                body.get("enabled")))
        case ["chats", chat_id, "subagents", subagent_id, "steer"]:
            return _subagent_call(lambda: _tau_chat(chats, chat_id).steer_subagent(
                subagent_id, body.get("text")))
        case ["chats", chat_id, "subagents", subagent_id, "stop"]:
            return _subagent_call(lambda: _tau_chat(chats, chat_id).stop_subagent(subagent_id))
    raise NotFound("not found")


def _tau_chat(chats: Chats, chat_id: str) -> Chat:
    chat = _chat(chats, chat_id)
    if chat.harness.name != "tau":
        raise BadRequest(f"{chat.harness.name} chats have no subagents")
    return chat


def _subagent_call(call):
    """A subagent request to the chat's Tau: a bad argument is a 400, a subagent Tau doesn't
    know a 404, a Tau without subagents a 409."""
    try:
        return call()
    except ValueError as exc:
        raise BadRequest(str(exc)) from None
    except AgentError as exc:
        message = str(exc)
        if message.startswith("Unknown subagent"):
            raise NotFound(message) from None
        if "already finished" in message:
            raise HTTPError(409, message, reason="finished") from None
        if message.startswith("Unknown command"):
            raise HTTPError(409, "this Tau has no subagents; update Tau",
                            reason="unsupported") from None
        raise


def _export_name(chat: Chat) -> str:
    """The export's file name: the conversation's title, else its session id."""
    session_id = chat.session_id or chat.id
    title = titles.custom().get(session_id)
    if not title:
        first = next((r for r in runs.history() if r.get("session_id") == session_id), {})
        title, source = _auto_title({"harness": chat.harness.name, **first}, session_id)
        if source == "job":  # nothing better than "chat": the session id says more
            title = ""
    return exports.file_name(title, session_id)


def _command_args(name: str, body: dict) -> dict:
    allowed = {"compact": {"instructions"}, "thinking": {"level"}}.get(name, set())
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise HTTPError(400, f"/{name} takes no `{unknown[0]}`", reason="bad_args")
    for key, value in body.items():
        if value is not None and not isinstance(value, str):
            raise HTTPError(400, f"`{key}` must be a string", reason="bad_args")
    return {k: v.strip() for k, v in body.items() if isinstance(v, str) and v.strip()}


def run_command(chat: Chat, name: str, body: dict) -> dict:
    """A slash command tlon runs for the app (`/session`, `/compact`, ...)."""
    if name not in chat.commands:
        raise HTTPError(400, f"unknown command /{name}" + (
            f" (this chat has: {', '.join('/' + c for c in chat.commands)})"
            if chat.commands else f"; {chat.harness.name} chats have none"),
            reason="unknown_command")
    args = _command_args(name, body)
    try:
        match name:
            case "session":
                return chat.session()
            case "compact":
                return chat.compact(args.get("instructions"))
            case "thinking":
                if "level" in args:
                    return chat.set_thinking(args["level"])
                return chat.thinking_levels()
            case "export":
                try:
                    return chat.export(_export_name(chat))
                except PermissionError:
                    raise Conflict("tlon can't write to your Downloads folder",
                                   reason="no_access") from None
                except exports.Taken as exc:
                    raise Conflict(str(exc), reason="taken") from None
            case "reload":
                return chat.reload()
    except BadArgs as exc:
        raise HTTPError(400, str(exc), reason="bad_args") from None
    except Aborted as exc:
        raise Conflict(str(exc), reason="aborted") from None
    except exports.NoDownloads as exc:
        raise Conflict(str(exc), reason="no_downloads") from None
    raise NotFound("not found")


def post_status(parts: list[str]) -> int:
    """201 for a new agent or chat, 202 for a run started in the background, else 200."""
    match parts:
        case ["agents"] | ["agents", _, "chats"] | ["agents", _, "data"]:
            return 201
        case ["agents", _, "runs"] | ["agents", _, "jobs", _, "run"] | ["runs", _, "retry"] \
                | ["runs", _, "resume"] | ["backups", "run"] | ["agents", _, "ideas"]:
            return 202
    return 200


def body_limit(parts: list[str]) -> int:
    """The most bytes of JSON a route takes: more where a file's whole text is sent, so any
    file that's `editable` can be saved (`context.MAX_TEXT` still limits the text itself)."""
    match parts:
        case ["agents", _, "files", "merge"]:  # `base` and `text`
            return MAX_BODY + 2 * MAX_TEXT_JSON
        case ["agents", _, "files"] | ["agents", _, "files", "diff"] \
                | ["agents", _, "skills", _, "files"] | ["agents", _, "context", "auto"]:
            return MAX_BODY + MAX_TEXT_JSON
    return MAX_BODY


def put(parts: list[str], body: dict, query: dict, chats: Chats):
    """The JSON for a PUT under /api/v1."""
    match parts:
        case ["agents", name, "files"]:
            return _context(context.save, _agent(name), _path(query), body)
        case ["agents", name, "skills", skill, "files"]:
            return _skill(skills.save, name, skill, _path(query), body)
        case ["agents", name, "context", "auto"]:
            return _auto(autocontext.save, name, _path(query), body)
        case ["agents", name, "settings"]:
            return _settings(name, settings.save, body)
        case ["agents", name, "data", database]:
            return _connection(connections.update, name, database, body)
        case ["backups"]:
            return set_backups(body)
        case ["backups", "key"]:
            return save_key(body)
        case ["settings"]:
            unknown = sorted(set(body) - {"subagents", "suggestions", "scoped_models"})
            if unknown:
                raise BadRequest(f"unknown field `{unknown[0]}`; send subagents, suggestions "
                                 "or scoped_models")
            for key in ("subagents", "suggestions"):
                if key in body and not isinstance(body[key], bool):
                    raise BadRequest(f"`{key}` must be true or false")
            models = body.get("scoped_models")
            if "scoped_models" in body and (not isinstance(models, list) or not all(
                    manifest.is_model(m) for m in models)):
                raise BadRequest("`scoped_models` must be a list of `provider/id` models")
            try:
                if "subagents" in body:
                    subagents.set_default(body["subagents"])
                if "suggestions" in body:
                    suggestions.set_enabled(body["suggestions"])
                    for chat in chats.all():
                        chat.suggestions_switched()
                if "scoped_models" in body:
                    scoped.set_for_all(models)
            except context.Refused as exc:
                raise HTTPError(exc.code, scrub(str(exc), (paths.home(), "your tlon home")),
                                **{"reason": "failed", **exc.extra}) from None
            return app_settings()
    raise NotFound("not found")


def app_settings() -> dict:
    """GET /settings: tlon's defaults the app edits, and the harness new agents get."""
    harness = registry.defaults().get("harness", "tau")
    return {"subagents": subagents.default_enabled(),
            "subagents_depth": subagents.DEFAULT_DEPTH,
            "suggestions": suggestions.enabled(),
            "scoped_models": scoped.for_all(),
            "harness": harness if harness in harnesses.NAMES else "tau",
            "harnesses": list(harnesses.NAMES)}


def patch(parts: list[str], body: dict, chats: Chats | None = None):
    """The JSON for a PATCH under /api/v1."""
    match parts:
        case ["agents", name, "settings"]:  # the same as PUT: only the fields sent change
            return _settings(name, settings.save, body)
        case ["agents", name, "jobs", job]:
            return edit_job(name, job, body)
        case ["threads", session_id]:
            return edit_thread(session_id, body, chats)
    raise NotFound("not found")


def _message_files(root: Path, given) -> list[str]:
    try:
        return attachments.message_paths(root, given)
    except (ValueError, OSError) as exc:  # not a list of paths, no such file, outside
        raise BadRequest(scrub(str(exc), (root, "."))) from None


def _chat(chats: Chats, chat_id: str) -> Chat:
    try:
        chat = chats.get(chat_id)
    except LookupError as exc:
        raise NotFound(str(exc)) from None
    if chat.closed:
        raise HTTPError(404, f"chat {chat_id!r} has ended; open the conversation again",
                        reason="ended")
    return chat


def _model_chat(chats: Chats, chat_id: str) -> Chat:
    chat = _chat(chats, chat_id)
    if not chat.harness.rpc_models:
        raise BadRequest(f"{chat.harness.name} chats can't switch models")
    return chat


def route(parts: list[str], query: dict, chats: Chats | None = None,
          max_upload: int = attachments.DEFAULT_LIMIT, app_servers: apps.Servers | None = None):
    """The JSON for a GET under /api/v1; `parts` are the path segments after it."""
    match parts:
        case []:
            return {"name": "tlon", "api": API, "version": __version__,
                    "max_upload_bytes": max_upload, "home": str(paths.home()),
                    "idle_limit_s": int(chats.idle_limit) if chats else IDLE_LIMIT}
        case ["status"]:
            return status.collect()
        case ["server"]:
            return server_info()
        case ["agents", name]:
            return agent_status(name)
        case ["agents", name, "home"]:
            return agent_home(name, query)
        case ["agents", name, "runs"]:
            return agent_runs(name, _int(query, "limit", RUNS_LIMIT, 1, 1000))
        case ["agents", name, "threads"]:
            return agent_threads(name, chats)
        case ["agents", name, "files"]:
            return agent_file(name, _path(query))
        case ["agents", name, "settings"]:
            return agent_settings(name)
        case ["agents", name, "apps"]:
            return {"apps": agent_apps(app_servers, "items", name)}
        case ["agents", name, "apps", app_id]:
            return agent_apps(app_servers, "item", name, app_id)
        case ["agents", name, "apps", app_id, "log"]:
            return agent_apps(app_servers, "log", name, app_id,
                              _int(query, "lines", apps.LOG_LINES, 1, apps.MAX_LOG_LINES))
        case ["tau", "models"]:
            return tau_models(query)
        case ["agents", name, "dir"]:
            return agent_dir(name, _path(query), _int(query, "offset", 0, 0, 10**9))
        case ["agents", name, "skills", skill, "dir"]:
            return _skill(skills.listing, name, skill, _path(query),
                          _int(query, "offset", 0, 0, 10**9))
        case ["agents", name, "skills", skill, "files"]:
            return _skill(skills.read, name, skill, _path(query))
        case ["agents", name, "context", "auto"]:
            return _auto(autocontext.read, name, _path(query))
        case ["agents", name, "context", "auto", "dir"]:
            return _auto(autocontext.listing, name, _path(query),
                         _int(query, "offset", 0, 0, 10**9))
        case ["agents", name, "paths"]:
            return mentions.search(agent_folder(name), query.get("q", [""])[0],
                                   _int(query, "limit", mentions.DEFAULT_LIMIT, 1,
                                        mentions.MAX_LIMIT))
        case ["agents", name, *rest] if rest and rest[0] in ("context", "history", "commits"):
            return context_get(name, rest, query)
        case ["agents", name, "data", *rest]:
            return _data(databases.get, name, rest, query)
        case ["backups"]:
            return _backup(backups.overview)
        case ["backups", "hf"]:
            return places.hf_status()
        case ["backups", "key"]:
            return {"key": _backup(recovery.get)}
        case ["backups", "agents", name, "copies"]:
            return _backup(restores.copies, name, query.get("machine", [None])[0])
        case ["backups", "looks", look, ("tables" | "rows") as what]:
            return _in_look(databases.get, look, ["copy", what], query)
        case ["runs", ref]:
            return run_detail(ref)
        case ["threads", session_id]:
            return thread(session_id, _int(query, "since", 0, 0, 10**7),
                          _int(query, "from_turn", 0, 0, 10**7),
                          bool(_int(query, "steps", 1, 0, 1)),
                          _int(query, "to_turn", 0, 0, 10**7) if "to_turn" in query else None,
                          _int(query, "around_turn", 0, 0, 10**7) if "around_turn" in query
                          else None)
        case ["search"]:
            return search_route(query)
        case ["settings"]:
            return app_settings()
        case ["threads", session_id, "subagents"]:
            return {"subagents": subagents.listing(_session(session_id)[1])}
        case ["threads", session_id, "subagents", subagent_id]:
            return thread_subagent(session_id, subagent_id)
        case ["threads", session_id, "calls", call_id]:
            return thread_call(session_id, call_id)
        case ["threads", session_id, "files"]:
            return thread_file(session_id, query)
        case ["threads", session_id, "turns", n, "learned"]:
            return thread_learned(session_id, n)
        case ["chats"] if chats:
            return [c.info() for c in chats.all()]
        case ["chats", chat_id] if chats:
            try:
                return chats.get(chat_id).info()
            except LookupError as exc:
                raise NotFound(str(exc)) from None
        case ["chats", chat_id, "models"] if chats:
            return _model_chat(chats, chat_id).models()
    raise NotFound("not found")


def _disposition(kind: str, name: str) -> str:
    """`inline` or `attachment`, with the name as ASCII (for old clients) and as UTF-8."""
    plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
    return f"{kind}; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"


class Handler(BaseHTTPRequestHandler):
    server_version = "tlon"
    token = ""  # set by make_server
    chats: Chats
    app_servers: apps.Servers
    gateway: gateway.Gateway
    max_upload = attachments.DEFAULT_LIMIT
    upload_timeout = 60  # seconds without bytes before an upload is dropped
    body_refused = False  # answered without reading the body: `finish` drains it

    def log_message(self, format, *args):
        pass

    def _send(self, code: int, data) -> None:
        """Send JSON. As a last guard, an error's home folder and tlon home (whole paths)
        read as `~` and `~/.tlon`, whichever route it came from."""
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            data = {**data, "error": _home_short(data["error"])}
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        """The Host header names this machine's loopback (against DNS rebinding). Any port:
        a client may reach the server through an SSH tunnel from another local port."""
        host, _, port = (self.headers.get("Host") or "").rpartition(":")
        if not host or not port.isdigit():
            host = self.headers.get("Host") or ""
        return host in {"127.0.0.1", "localhost"}

    def _token_ok(self, query: dict | None) -> bool:
        """The token in the Authorization header, or in `?token=` unless `query` is None."""
        header = self.headers.get("Authorization", "")
        given = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        given = given or (query or {}).get("token", [""])[0]
        return bool(given) and hmac.compare_digest(given, self.token)

    def do_OPTIONS(self):  # CORS preflight: no token needed to ask what's allowed
        if not self._host_ok():
            return self._send(403, {"error": "tlon only answers on localhost"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _start(self) -> tuple[list[str], dict] | None:
        """Checks every request shares; the path segments after /api/v1 and the query, or
        None once an error has been sent."""
        if not self._host_ok():
            self._send(403, {"error": "tlon only answers on localhost"})
            return None
        url = urlparse(self.path)
        query = parse_qs(url.query)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        if parts[:2] != ["api", API]:
            self._send(404, {"error": f"the API is under /api/{API}"})
            return None
        if not self._token_ok(query):
            self._send(401, {"error": "missing or wrong token"})
            return None
        if (parts[2:] == ["backups", "key"] or parts[2:3] == ["remote"]) \
                and not self._token_ok(None):  # a secret, or who may use this machine
            self._send(401, {"error": "send the token in the Authorization header"})
            return None
        return parts[2:], query

    def _answer(self, code: int, work) -> None:
        """Send `work()`'s JSON, or its error."""
        self._attempt(lambda: self._send(code, work()))

    def _attempt(self, work) -> None:
        """Do `work`, or send its error. Routes scrub their own errors (`_send` also shortens
        the home folders in every one)."""
        try:
            work()
        except NotFound as exc:
            self._send(404, {"error": str(exc).strip("'\"")})
        except BadRequest as exc:
            self._send(400, {"error": str(exc)})
        except Forbidden as exc:
            self._send(403, {"error": str(exc)})
        except HTTPError as exc:
            self._send(exc.code, {"error": str(exc), **exc.extra})
        except gateway.Refused as exc:
            self._send(exc.code, {"error": str(exc), "reason": exc.reason})
        except Busy as exc:  # a command that needs the agent idle, or one holding the chat
            self._send(409, {"error": str(exc), "reason": "busy",
                             **({"command": exc.command} if exc.command else {})})
        except AgentError as exc:  # the harness failed to start or answer
            self._send(502, {"error": str(exc)})
        except OSError as exc:  # without the folders it's in
            name = Path(str(exc.filename)).name if exc.filename else ""
            self._send(500, {"error": (exc.strerror or type(exc).__name__)
                             + (f": {name}" if name else "")})
        except Exception as exc:  # a bug: answer it rather than drop the connection
            self._send(500, {"error": f"tlon failed: {type(exc).__name__}"})

    def _app_port(self, agent: str, app_id: str) -> int:
        """Where a running server app listens, for `gateway`'s tunnel."""
        return agent_apps(self.app_servers, "port", agent, app_id)

    def _remote(self, rest: list[str]) -> None:
        """The routes under `/remote`, which only this machine has: `gateway` answers them."""
        def work():
            sent = int(self.headers.get("Content-Length") or 0) or self.command == "PUT"
            body = self._body(["remote", *rest]) if sent else {}
            found = self.gateway.route(self.command, rest, body)
            if found is None:
                raise NotFound("not found")
            return found

        self._answer(200, work)

    def do_GET(self):
        started = self._start()
        if not started:
            return
        parts, query = started
        if parts[:1] == ["remote"]:
            return self._remote(parts[1:])
        if len(parts) == 3 and parts[0] == "chats" and parts[2] == "events":
            return self._events(parts[1], query)
        if len(parts) == 3 and parts[0] == "agents" and parts[2] == "raw":
            return self._raw(parts[1], query.get("path", [""])[0])
        if parts == ["files", "download"]:
            return self._download(query.get("path", [""])[0])
        if len(parts) == 5 and parts[0] == "agents" and parts[2] == "data" \
                and parts[4] == "download":
            return self._file(lambda: data_download(parts[1], parts[3]), parts[3], "attachment")
        if len(parts) == 5 and parts[0] == "agents" and parts[2] == "skills" \
                and parts[4] == "raw":
            return self._raw(parts[1], query.get("path", [""])[0],
                             lambda name, path: skill_raw(name, parts[3], path))
        if len(parts) == 3 and parts[0] == "agents" and parts[2] == "image":
            if not self._token_ok(None):  # a token in a URL can leak (history, logs, the DOM)
                return self._send(401, {"error": "send the token in the Authorization header"})
            return self._image(parts[1], query.get("path", [""])[0])
        self._answer(200, lambda: route(parts, query, self.chats, self.max_upload,
                                        self.app_servers))

    def finish(self):
        super().finish()
        if self.body_refused:
            self._drain()

    def _drain(self) -> None:
        """Read and drop what the client still sends, within limits. Closing with bytes
        unread resets the connection, and the client may lose the answer it was sent."""
        end, left = time.monotonic() + DRAIN_TIME, DRAIN_BYTES
        try:
            self.connection.shutdown(socket.SHUT_WR)  # the answer is complete
            while left > 0 and (wait := end - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                got = len(self.connection.recv(min(left, 65536)))
                if not got:
                    break
                left -= got
        except OSError:
            pass  # too slow, or gone

    def _body(self, parts: list[str]) -> dict:
        self.body_refused = True  # until it's read
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            raise BadRequest("send JSON with Content-Type: application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0:  # read(-1) would read without a limit
            raise BadRequest("Content-Length must be a whole number")
        if length > body_limit(parts):
            raise BadRequest("request body too large")
        self.body_refused = False
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise BadRequest("the body isn't valid JSON") from None
        if not isinstance(body, dict):
            raise BadRequest("the body must be a JSON object")
        return body

    def do_POST(self):
        started = self._start()
        if not started:
            return
        parts, query = started
        if parts[:1] == ["remote"]:
            return self._remote(parts[1:])
        if len(parts) == 3 and parts[0] == "agents" and parts[2] == "attachments":
            return self._answer(201, lambda: self._upload(parts[1], query.get("name", [""])[0]))
        self._answer(post_status(parts),
                     lambda: post(self.chats, parts, self._body(parts), query, self.app_servers))

    def do_PUT(self):
        started = self._start()
        if not started:
            return
        if started[0][:1] == ["remote"]:
            return self._remote(started[0][1:])
        self._answer(200, lambda: put(started[0], self._body(started[0]), started[1],
                                       self.chats))

    def do_PATCH(self):
        started = self._start()
        if not started:
            return
        self._answer(200, lambda: patch(started[0], self._body(started[0]), self.chats))

    def _upload(self, agent: str, name: str) -> dict:
        """Save the raw request body as one of the agent's attachments."""
        self.close_connection = True  # an error may leave the body unread
        root = agent_folder(agent)
        if not name.strip():
            raise BadRequest("pass the file's name as `?name=`")
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length") is None:
            raise HTTPError(411, "send the file as the body, with Content-Length")
        try:
            length = int(self.headers["Content-Length"])
        except ValueError:
            raise BadRequest("Content-Length must be a whole number") from None
        if length < 0:
            raise BadRequest("Content-Length must be a whole number")
        if length > self.max_upload:
            raise HTTPError(413, f"the file is over the {_size(self.max_upload)} limit")
        self.connection.settimeout(self.upload_timeout)
        try:
            return attachments.save(root, name, self.rfile, length, self.max_upload)
        except (attachments.Incomplete, TimeoutError) as exc:
            raise BadRequest(str(exc) or "the upload stalled") from None
        except attachments.Outside as exc:
            raise Forbidden(scrub(str(exc), (root, "."))) from None

    def _raw(self, agent: str, path: str, opener=raw_file) -> None:
        """A file's bytes, with its type, for previews and opening."""
        self._file(lambda: opener(agent, path), path, "inline")

    def _download(self, path: str) -> None:
        """A file's bytes as a download, found by its path alone."""
        self._file(lambda: download_file(path), path, "attachment")

    def _file(self, open_it, path: str, disposition: str) -> None:
        try:
            stream, file = open_it()
        except NotFound as exc:
            return self._send(404, {"error": str(exc), "reason": "unknown_agent"})
        except HTTPError as exc:
            return self._send(exc.code, {"error": str(exc), **exc.extra})
        except Exception as exc:  # a bug: answer it rather than drop the connection
            return self._send(500, {"error": f"tlon failed: {type(exc).__name__}",
                                    "reason": "failed"})
        try:
            size = os.fstat(stream.fileno()).st_size
        except OSError:
            stream.close()
            return self._send(500, {"error": f"couldn't read {path!r}", "reason": "unreadable"})
        kind = attachments.mime(file)
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", _disposition(disposition, file.name))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if kind.startswith("text/html") or "xml" in kind or "javascript" in kind:
                self.send_header("Content-Security-Policy", "sandbox")  # never runs as a page
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
            self.end_headers()
            try:
                if attachments.copy(stream, self.wfile, size) < size:
                    self.close_connection = True  # it shrank: end the response by closing
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _image(self, agent: str, path: str) -> None:
        """An image from the user's home folder, for markdown that shows one from outside the
        agent's folder. Every error has a `reason` and never an absolute path."""
        try:
            stream, kind, size = image_file(agent, path)
        except NotFound as exc:
            return self._send(404, {"error": str(exc), "reason": "unknown_agent"})
        except images.Refused as exc:
            return self._send(exc.code, {"error": str(exc), "reason": exc.reason})
        except HTTPError as exc:
            return self._send(exc.code, {"error": str(exc), **exc.extra})
        except Exception as exc:  # a bug: answer it rather than drop the connection
            return self._send(500, {"error": f"tlon failed: {type(exc).__name__}",
                                    "reason": "failed"})
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(size))  # no file name: it may be a link's
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            # An SVG shown on its own can't run script or load anything.
            self.send_header("Content-Security-Policy",
                             "sandbox; default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                if attachments.copy(stream, self.wfile, size) < size:
                    self.close_connection = True  # it shrank: end the response by closing
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_DELETE(self):
        started = self._start()
        if not started:
            return
        parts = started[0]
        if parts[:1] == ["remote"]:
            return self._remote(parts[1:])

        def end():
            match parts:
                case ["agents", name, "data", database]:
                    return _connection(connections.disconnect, name, database)
                case ["backups", "place"]:
                    _backup(backups.disconnect)
                    return _backup(backups.overview)
                case ["backups", "agents", name, "plain"]:
                    _backup(backups.delete_plain, name)
                    return {}
                case ["backups", "looks", look]:
                    _backup(restores.LOOKS.close, look)
                    return {}
            if len(parts) != 2 or parts[0] != "chats":
                raise NotFound("not found")
            try:
                self.chats.close(parts[1])
            except LookupError as exc:
                raise NotFound(str(exc)) from None
            return {}

        self._answer(200, end)

    def _events(self, chat_id: str, query: dict) -> None:
        """A chat's events as Server-Sent Events, from `?after=<seq>` on; `id:` is the seq,
        so a reconnecting EventSource resumes where it stopped (Last-Event-ID)."""
        try:
            chat = self.chats.get(chat_id)
            after = int(self.headers.get("Last-Event-ID") or query.get("after", ["0"])[0])
        except LookupError as exc:
            return self._send(404, {"error": str(exc).strip("'\"")})
        except ValueError:
            return self._send(400, {"error": "`after` must be a whole number"})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            for batch in chat.stream(after):
                if not batch:
                    self.wfile.write(b": ping\n\n")
                for event in batch:
                    self.wfile.write(f"id: {event['seq']}\ndata: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the app went away; the chat goes on


def _home_short(message: str) -> str:
    """`scrub` of only the home folder and the tlon home: safe for any message."""
    return scrub(message, others=False)


def _size(n: int) -> str:
    mb = n / (1024 * 1024)
    return f"{mb:g} MB" if mb >= 1 else f"{n} bytes"


class Server(ThreadingHTTPServer):
    daemon_threads = True  # open event streams don't keep the process alive


def make_server(port: int, token: str, chats: Chats | None = None,
                max_upload: int = attachments.DEFAULT_LIMIT,
                app_servers: apps.Servers | None = None) -> Server:
    handler = type("TokenHandler", (Handler,), {"token": token, "chats": chats or Chats(),
                                                "max_upload": max_upload,
                                                "app_servers": app_servers or apps.Servers()})
    handler.gateway = gateway.Gateway(handler)  # closed until its `start`
    try:
        return Server(("127.0.0.1", port), handler)
    except OSError as exc:
        raise AgentError(f"can't listen on port {port} ({exc.strerror}); "
                         "pick another with --port") from None


def info_file() -> Path:
    """Where a running server leaves its URL and token, so an app can attach to it."""
    return paths.cache_dir() / "serve.json"


def serve(port: int, max_upload: int = attachments.DEFAULT_LIMIT,
          idle_limit: float = IDLE_LIMIT) -> int:
    token = os.environ.get("TLON_SERVE_TOKEN") or secrets.token_urlsafe(24)
    server = make_server(port, token, Chats(idle_limit), max_upload=max_upload)
    info = {"url": f"http://127.0.0.1:{server.server_address[1]}/api/{API}", "token": token,
            "api": API, "pid": os.getpid()}
    file = info_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(info, out)
    # One JSON line on stdout for a parent process (the app) to read; the rest on stderr.
    print(json.dumps(info), flush=True)
    print(f"tlon serve: {info['url']} (token in {file}; Ctrl-C to stop)", file=sys.stderr)

    def stop(signum, frame):  # an app stops its server with SIGTERM: clean up as for Ctrl-C
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    restores.LOOKS.forget_others()
    # A closed terminal too (unless started with nohup), so the app servers it started stop.
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, stop)
    server.RequestHandlerClass.gateway.start()  # listens only if remote access is on
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # a second one mustn't
            signal.signal(sig, signal.SIG_IGN)  # cut cleanup short
        server.server_close()
        server.RequestHandlerClass.gateway.close()
        server.RequestHandlerClass.app_servers.stop_all()  # apps never outlive the server
        server.RequestHandlerClass.chats.close_all()  # ends each chat's run record
        restores.LOOKS.clear(everything=True)
        try:
            if json.loads(file.read_text()).get("pid") == os.getpid():
                file.unlink()
        except (OSError, ValueError):
            pass
    return 0
