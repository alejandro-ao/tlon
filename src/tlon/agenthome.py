"""An agent's Home (`GET /agents/<name>/home`): what it did, made and learned lately, and ideas
for what to ask it next (`ideas`).

Only facts tlon already has: the run history, the harnesses' session files, and git. Each part
stands on its own (`_part`): one that fails is empty, never an error.

Sessions can be huge (100 MB), so none is read whole: the last reply and the files written come
from the end of each (`TAIL`), of the newest conversations (`SESSIONS`) only, and what a
session's file says is kept until the file changes. See docs/reference/api.md for the JSON.
"""

import functools
import re
import shlex
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

from tlon import (
    AgentError,
    apps,
    attachments,
    changes,
    context,
    harnesses,
    ideas,
    registry,
    runs,
    status,
    threads,
    titles,
)
from tlon.manifest import Agent

SHOWN = 5  # rows of each part
SINCE = timedelta(days=7)  # without `since`
LEARNED = timedelta(days=30)
GRACE = timedelta(minutes=2)  # a dream's commit may land just after its run ends
SUMMARY = 200  # characters of a reply's first line
SESSIONS = 60  # the newest conversations looked at for files
TAIL = 1024 * 1024  # bytes of a session's end looked at for files
REPLY_TAIL = 256 * 1024  # … and for its last reply, at first
OPENING = 256 * 1024  # bytes of a session's start looked at for its first message
GIT_TIMEOUT = 10.0
# How the names of the tools that write files end in a session's JSON (`write`, `Write`, `edit`,
# `MultiEdit`, …). Inside a string the quote would be escaped, so few other lines match.
WRITERS = (b'rite"', b'dit"', b'str_replace"')
LINK = re.compile(r"\]\(<?([^()<>\s]+)>?\)")


def page(name: str, folder: Path, since: datetime | None = None,
         now: datetime | None = None) -> dict:
    """The agent's Home. Its agent.toml may not load: then `made` and `learned` are empty,
    and `ideas` is None."""
    now = now or datetime.now(UTC)
    since = since or now - SINCE
    folder = folder.expanduser().resolve()
    try:
        agent = registry.get(name)
    except AgentError:
        agent = None
    groups = _part(lambda: _conversations(name), {})
    with ThreadPoolExecutor(3) as pool:  # these mostly wait for git
        hatched = pool.submit(_part, lambda: _hatched(folder), None)
        learned = pool.submit(_part, lambda: _learned(agent, now) if agent else [], [])
        asks = pool.submit(_part, lambda: ideas.view(agent, now) if agent else None, None)
        did = _part(lambda: _did(name, folder, groups, since, now), [])
        made = _part(lambda: _made(agent, groups, now) if agent else [], [])
        return {"since": since.isoformat(timespec="seconds"), "hatched": hatched.result(),
                "conversations": len(groups), "did": did, "made": made,
                "learned": learned.result(), "ideas": asks.result()}


def parse_since(raw: str) -> datetime:
    """`?since=`: ISO 8601, UTC if it says no offset. ValueError if it isn't."""
    # A `+` that wasn't escaped in the URL arrives as a space.
    when = datetime.fromisoformat(re.sub(r"(:\d\d(?:\.\d+)?) (\d\d:?\d\d)$", r"\1+\2", raw))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _part[T](work: Callable[[], T], empty: T) -> T:
    """One part of the page, or `empty` if it can't be worked out: a page with a gap beats no
    page."""
    try:
        return work()
    except Exception:
        return empty


def _conversations(name: str) -> dict[str, list[dict]]:
    """The agent's runs by session, oldest first, as its list of chats counts them."""
    groups: dict[str, list[dict]] = {}
    for run in runs.history():
        if run.get("agent") == name and run.get("session_id"):
            groups.setdefault(run["session_id"], []).append(run)
    return {sid: group for sid, group in groups.items() if not runs.unsent(group)}


def _hatched(folder: Path) -> str | None:
    """When the agent was made: when its agent.toml was (last) added to git."""
    info = folder.stat()
    return _added(folder, info.st_dev, info.st_ino)


@functools.lru_cache(maxsize=256)
def _added(folder: Path, dev: int, ino: int) -> str | None:
    """Kept for as long as it's the same folder: one made again is another folder."""
    def look(*args: str, merges: bool = False) -> list[dict]:
        return context._log(folder, "-n1", "--diff-filter=A", *args, specs=["agent.toml"],
                            merges=merges, stats=False, timeout=GIT_TIMEOUT)

    # A folder brought in from another repository (`git subtree add`) is added by the merge itself
    found = look() or look("--first-parent", "-m", merges=True)
    if not found:
        raise LookupError("not in git yet")  # (not kept, unlike None)
    return _iso(_when(found[0]["authored"]))


# What it did


def _did(name: str, folder: Path, groups: dict[str, list[dict]], since: datetime,
         now: datetime) -> list[dict]:
    """The newest things that finished: a job's or prompt's run (its retries and resumes are
    one), and a conversation. Not what's running or about to be retried, what you stopped, or
    a chat opened without a message."""
    rows = []
    for sid, group in groups.items():
        chatted = [r for r in group if r.get("mode") == "chat"]
        worked = [r for r in group if r.get("mode") != "chat"]
        sent = [r for r in chatted if r.get("sent") is not False and "exit_code" in r]
        if sent and _ended(sent[-1]) >= since:
            rows.append((_ended(sent[-1]), "chat", sid, group, sent))
        if worked and "exit_code" in worked[-1] and _ended(worked[-1]) >= since:
            last = status.run_summary(worked[-1], now, read_log=False)
            if last["status"] != "stopped" and not last["retrying"]:
                job = worked[0].get("job")
                rows.append((_ended(worked[-1]), "dream" if job == "dream" else "run", sid,
                             group, worked))
    rows = sorted(rows, key=lambda row: row[0], reverse=True)[:SHOWN]
    dreams = [part[0] for _, kind, _, _, part in rows if kind == "dream"]
    commits = _part(lambda: _dreams(name, folder, dreams), []) if dreams else []
    custom = titles.custom()
    out = []
    for ended, kind, sid, group, part in rows:
        last = part[-1]
        file = _part(lambda last=last, sid=sid: _file(last, sid), None)
        out.append({
            "kind": kind,
            "title": custom.get(sid) or (_job_title(part[0]["job"]) if part[0].get("job") else
                                         _part(lambda g=group, s=sid, f=file: _title(g[0], s, f),
                                               "") or kind),
            "at": last["ended_at"],
            "ok": last["exit_code"] == 0,
            "run_id": last["run_id"],
            "session_id": sid,
            "sha": _made_during(commits, part[0], ended) if kind == "dream" else None,
            "summary": _part(lambda r=last, f=file, e=ended: _summary(r, f, e), None),
        })
    return out


def _ended(run: dict) -> datetime:
    return _when(run.get("ended_at") or run["started_at"])


def _when(stamp: str) -> datetime:
    when = datetime.fromisoformat(stamp)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _file(run: dict, session_id: str) -> Path | None:
    harness = harnesses.ADAPTERS.get(run.get("harness") or "")
    return harness.session_file(session_id) if harness else None


def _job_title(job: str) -> str:
    """`daily-posts` as people write it: "Daily posts"."""
    words = job.replace("-", " ").strip()
    return words[:1].upper() + words[1:]


def _title(first: dict, session_id: str, file: Path | None) -> str:
    """The conversation's automatic title, as its list of chats says it (`titles.automatic`),
    reading only the start of a session that has to be read."""
    named = titles.saved_name(first, session_id, file) if file else ""
    opening = ""
    if file and titles.needs_opening(first, named):
        info = file.stat()
        opening = _opening(first["harness"], str(file), info.st_mtime_ns, info.st_size)
    return titles.automatic(first, opening, named)


@functools.lru_cache(maxsize=256)
def _opening(harness: str, file: str, mtime_ns: int, size: int) -> str:
    with open(file, "rb") as stream:
        start = stream.read(OPENING)
        messages = harnesses.ADAPTERS[harness].messages(start.decode("utf-8", "replace"))
        found = titles.opening(messages)
        if not found and size > OPENING:  # a first message with a big image in it
            whole = (start + stream.read()).decode("utf-8", "replace")
            found = titles.opening(harnesses.ADAPTERS[harness].messages(whole))
    return found


def _summary(run: dict, file: Path | None, ended: datetime) -> str | None:
    """The first line of the run's last reply; None if it ended without one."""
    if file is None:
        return None
    info = file.stat()
    return _reply(run["harness"], str(file), info.st_mtime_ns, info.st_size,
                  _when(run["started_at"]).timestamp(), ended.timestamp() + 1)  # (whole seconds)


@functools.lru_cache(maxsize=256)
def _reply(harness: str, file: str, mtime_ns: int, size: int, start: float,
           end: float) -> str | None:
    """The last thing said in the session between two times, if it's the agent's reply (not
    a tool call, an error or your message), from the session's end back, as far as `TAIL`."""
    for length in (REPLY_TAIL, TAIL):
        messages = harnesses.ADAPTERS[harness].messages(
            _tail(file, length).decode("utf-8", "replace"))
        for m in reversed(messages):
            at = threads.seconds(m.get("at"))
            if at is not None and at > end:
                continue  # said after this run
            if at is not None and at < start:
                return None
            if m["role"] == "compaction" or m.get("control"):
                continue
            if m["role"] != "assistant" or m["stop"] != "end":
                return None
            text = "".join(p["text"] for p in m["parts"] if p["type"] == "text")
            line = titles.first_line(text, SUMMARY + 1)
            return (line if len(line) <= SUMMARY else line[:SUMMARY - 1] + "…") or None
        if size <= length:
            return None
    return None


def _tail(file: str, length: int) -> bytes:
    """The last `length` bytes of a file, from the start of a line."""
    with open(file, "rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - length))
        data = stream.read(length)
    return data if size <= length else data[data.find(b"\n") + 1:]


def _dreams(name: str, folder: Path, firsts: list[dict]) -> list[dict]:
    """The agent's dream commits since the first of these runs, newest first."""
    start = min(_when(run["started_at"]) for run in firsts)
    return context._log(folder, "--basic-regexp", f"--grep=^DREAM({name})",
                        f"--since={int(start.timestamp())}", specs=["."], stats=False,
                        keep=lambda c: c["subject"].startswith(f"DREAM({name})"),
                        timeout=GIT_TIMEOUT)


def _made_during(commits: list[dict], first: dict, ended: datetime) -> str | None:
    start = _when(first["started_at"])
    return next((c["sha"] for c in commits
                 if start <= _when(c["authored"]) <= ended + GRACE), None)


# What it made


def _made(agent: Agent, groups: dict[str, list[dict]], now: datetime) -> list[dict]:
    """The newest files its conversations wrote that are still in its folder, and its declared
    apps. Not its own files: context, skills, agent.toml, hidden files, uploads."""
    own = context.ContextFiles(agent)
    skills = str(agent.skills) if agent.skills else None
    rows, app_files, app_folders = _apps(agent)

    def shown(raw: str) -> str | None:
        """The file as a path in the agent's folder, if it's one to show."""
        key = changes.key_of(raw, agent.path, own)
        if key is None or Path(key).is_absolute() or key == "agent.toml" or key in app_files:
            return None
        parts = Path(key).parts
        if not parts or any(p.startswith(".") for p in parts) or parts[0] == attachments.FOLDER \
                or parts[:2] in app_folders or key in own:
            return None
        if skills and (agent.path / key).is_relative_to(skills):
            return None
        try:
            attachments.resolve(agent.path, key)
        except (OSError, ValueError):  # gone, or not in its folder
            return None
        return key

    found: dict[str, datetime] = {}
    # Newest first, by when each last had a run going.
    recent = sorted(((now if "exit_code" not in g[-1] else _ended(g[-1]), sid, g)
                     for sid, g in groups.items()), key=lambda row: row[0], reverse=True)
    for last, sid, group in recent[:SESSIONS]:
        newest = sorted(found.values(), reverse=True)[:SHOWN]
        if len(newest) == SHOWN and newest[-1] > last + GRACE:
            break  # nothing older can be among them
        for raw, at, wrote in _part(lambda s=sid, g=group: _written(g[0], s), ()):
            key = shown(raw)
            when = _when(at)
            if key and (wrote or _fresh(agent.path / key, group, when)):
                found[key] = max(when, found.get(key, when))
    rows += [{"kind": "file", "title": Path(key).name, "path": key, "app": None, "at": _iso(at)}
             for key, at in found.items()]
    rows.sort(key=lambda row: _when(row["at"]) if row["at"] else datetime.min.replace(tzinfo=UTC),
              reverse=True)
    return rows[:SHOWN]


def _apps(agent: Agent) -> tuple[list[dict], set[str], set[tuple[str, ...]]]:
    """The declared apps as rows, dated by their page, or by the newest file their command
    names; those files; and the folders that hold apps' code."""
    rows, files, folders = [], set(), set()
    for app_id, spec in agent.apps.items():
        folders.add(("apps", app_id))
        times = []
        for word in [spec["page"]] if "page" in spec else shlex.split(spec["server"]):
            try:
                real = attachments.resolve(agent.path, word)
                times.append(real.stat().st_mtime)
                files.add(attachments.relative(agent.path, word))
            except (OSError, ValueError):  # not a file of its folder
                continue
        if "page" in spec and not times:
            continue  # it isn't there (yet)
        rows.append({"kind": "app", "title": spec["title"], "path": spec.get("page"),
                     "app": app_id, "at": apps._iso(max(times)) if times else None})
    return rows, files, folders


def _fresh(file: Path, group: list[dict], linked: datetime) -> bool:
    """A file a reply only links to: whether it changed between the start of the run that
    says so and the reply, so the agent made it (a plot its script saved)."""
    starts = [_when(r["started_at"]) for r in group if _when(r["started_at"]) <= linked]
    changed = datetime.fromtimestamp(file.stat().st_mtime, UTC)
    return bool(starts) and starts[-1] <= changed <= linked + timedelta(seconds=2)


def _written(first: dict, session_id: str) -> tuple[tuple[str, str, bool], ...]:
    file = _file(first, session_id)
    if file is None:
        return ()
    info = file.stat()
    return _files(first["harness"], str(file), info.st_mtime_ns, info.st_size)


@functools.lru_cache(maxsize=2048)
def _files(harness: str, file: str, mtime_ns: int, size: int) -> tuple[tuple[str, str, bool], ...]:
    """The files the end of a session wrote or edited (the calls that worked) or a reply links
    to: (path as said, when, whether it wrote it). Parses only the lines that matter."""
    data = _tail(file, TAIL)
    read = harnesses.ADAPTERS[harness].messages
    found: dict[tuple[str, bool], str] = {}

    def line_at(at: int) -> tuple[int, int]:
        end = data.find(b"\n", at)
        return data.rfind(b"\n", 0, at) + 1, len(data) if end < 0 else end

    def lines(markers: tuple[bytes, ...]) -> list[tuple[int, int]]:
        hits = set()
        for marker in markers:
            at = data.find(marker)
            while at >= 0:
                span = line_at(at)
                hits.add(span)
                at = data.find(marker, span[1])
        return sorted(hits)

    def said(span: tuple[int, int]) -> list[dict]:
        return read(data[slice(*span)].decode("utf-8", "replace"))

    def worked(call_id: str, after: int) -> bool:
        """Whether the call's result, in a line below it, says it worked."""
        at = data.find(f'"{call_id}"'.encode(), after)
        while at >= 0:
            span = line_at(at)
            for m in said(span):
                if m["role"] == "result" and m["call_id"] == call_id:
                    return not m["is_error"]
            at = data.find(f'"{call_id}"'.encode(), span[1])
        return False

    def keep(path: str, at: str | None, wrote: bool) -> None:
        if at and at >= found.get((path, wrote), ""):
            found[path, wrote] = at

    for span in lines(WRITERS):
        for m in said(span):
            for part in m["parts"] if m["role"] == "assistant" else ():
                if part["type"] == "tool" and part.get("call_id") \
                        and threads.tool_kind(part["name"]) in ("write", "edit"):
                    path = threads.tool_path(part["name"], part["args"], None)
                    if path and worked(part["call_id"], span[1]):
                        keep(path, m["at"], True)
    for span in lines((b"](",)):
        if data.find(b'"assistant"', *span) < 0:
            continue
        for m in said(span):
            for part in m["parts"] if m["role"] == "assistant" else ():
                for link in LINK.findall(part["text"]) if part["type"] == "text" else ():
                    if not re.match(r"[a-zA-Z][\w+.-]*:|#|//", link):
                        keep(unquote(link), m["at"], False)
    return tuple((path, at, wrote) for (path, wrote), at in found.items())


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="seconds")


# What it learned


def _learned(agent: Agent, now: datetime) -> list[dict]:
    """The newest commits the agent or a dream made to its context files and skills. In a
    repository it shares, its commits are those that start with its name (as its AGENTS.md
    says); in its own, all but yours from the app. Never the one that created it."""
    repo = context._toplevel(agent.path)
    if repo is None:
        return []
    own = context.ContextFiles(agent)
    specs = {Path(p).relative_to(repo).as_posix(): p
             for p in [*own.loaded, *(unit for _, unit in own.units.values())]
             if Path(p).is_relative_to(repo)}
    if not specs:
        return []
    mine = (f"{agent.name}: ", f"DREAM({agent.name})")
    shared = repo != Path(own.real_root)

    def keep(commit: dict) -> bool:
        return context._by(commit) != "you" and commit["subject"] != f"{agent.name}: create agent" \
            and (not shared or commit["subject"].startswith(mine)) and bool(commit["files"])

    found = context._log(repo, f"--since={int((now - LEARNED).timestamp())}",
                         specs=sorted(specs), limit=SHOWN, keep=keep, timeout=GIT_TIMEOUT)

    def name_of(path: str) -> str:
        """The file as the context routes name it."""
        real = str(repo / path)
        skill = own.skill(real)
        if skill:
            inside = Path(real).relative_to(own.units[skill][1]).as_posix()
            return f"skills/{skill}/{inside}"
        return own.key(real) or path

    return [{"text": context.title(c["subject"], agent.name), "at": _iso(_when(c["authored"])),
             "sha": c["sha"], "file": name_of(max(c["files"],
                                                  key=lambda f: f.added + f.removed).path),
             "by": context._by(c)} for c in found]
