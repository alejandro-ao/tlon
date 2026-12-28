"""An agent's ideas: up to three things you could ask it next, each with a reason, for its page.

The agent writes them to `.tlon/ideas.json` in its folder as the last step of a job
(`prompts/ideas.md`, added to job runs only) or of a run that does nothing else (`tlon run
<agent> --ideas`). `prepare` makes the folder before the run; `collect` reads the file after it,
checks it, keeps what's good in `.cache/ideas.json` and removes it. Until there are any,
`ready` makes some from facts, without a model.

The text is the agent's, so it's untrusted: plain lines only, and never a reason to fail a run.
An idea's id comes from its prompt, so one you used stays away when it's written again.
"""

import hashlib
import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta

from tlon import harnesses, home, jobs, paths, runs, status
from tlon.manifest import Agent

MODE = runs.IDEAS
FILE = "ideas.json"  # in the agent's `.tlon/`, and in tlon's cache folder
SHOWN = 3
PROMPT_LIMIT, REASON_LIMIT = 120, 140  # characters
SIZE_LIMIT = 16 * 1024  # bytes of the file an agent writes
FRESH = timedelta(days=7)
USED = 20  # ideas remembered as used
TIMEOUT = 5 * 60  # seconds a "New ideas" run may take
ERROR_LIMIT = 200
ID = re.compile(r"[0-9a-f]{8}")  # fullmatch
# Control characters, line and paragraph separators, text direction overrides, half characters
BAD = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
RUN_PROMPT = """\
This is a short run with a single task: leave ideas for what to ask you next. You're running \
unattended, so don't ask questions.

First look at what you need: your own context, and your recent work (`git log`, your newest \
files). Then write the file described below. Change nothing else: don't edit or commit \
anything, don't send or publish anything, and don't start on any of the ideas. You have 5 \
minutes at most.

"""


def run_prompt() -> str:
    """The "New ideas" run's prompt: its task, and the same instruction jobs get."""
    return RUN_PROMPT + harnesses.IDEAS_PROMPT.read_text(encoding="utf-8")


# The agent's file


def _folder(agent: Agent) -> int:
    """The agent's `.tlon/`, opened: OSError if it's a link or not a folder."""
    return os.open(agent.path / paths.OWN, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _remove(folder: int) -> None:
    try:
        os.unlink(FILE, dir_fd=folder)
    except OSError:
        pass


def prepare(agent: Agent) -> None:
    """Before the run: make `.tlon/`, which git ignores, and clear a file an earlier run left.
    Never stops a run from starting."""
    try:
        (agent.path / paths.OWN).mkdir()
    except OSError:  # there already, or the agent's folder is read-only
        pass
    try:
        folder = _folder(agent)
    except OSError:
        return
    try:
        _remove(folder)
        fd = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder)
        with os.fdopen(fd, "w") as out:
            out.write("# Made by tlon: its own files here stay out of git.\n*\n")
    except OSError:
        pass
    finally:
        os.close(folder)


def collect(agent: Agent, ok: bool) -> bool:
    """After the run: take the agent's file away and, if the run was `ok`, keep its ideas
    instead of the old ones. Whether it did; it never raises."""
    try:
        folder = _folder(agent)
        try:
            found = _parse(_read(folder)) if ok else None
        finally:
            _remove(folder)
            os.close(folder)
        if found is None:
            return False
        _update(agent.name, lambda entry: entry.update(at=runs.now(), items=found))
        return True
    except Exception:
        return False


def _read(folder: int) -> bytes:
    fd = os.open(FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("not a file of its own")
        data = file.read(SIZE_LIMIT + 1)
    if len(data) > SIZE_LIMIT:
        raise ValueError("too big")
    return data


def _parse(data: bytes) -> list[dict]:
    """The good ideas in the file, `SHOWN` at most; ValueError if it has only bad ones."""
    listed = json.loads(data.decode("utf-8"))
    if not isinstance(listed, list):
        raise ValueError("not a list")
    good: dict[str, dict] = {}
    for idea in map(_check, listed):
        if idea:
            good.setdefault(idea["id"], idea)
    if listed and not good:
        raise ValueError("no good idea in it")
    return list(good.values())[:SHOWN]


def _check(entry) -> dict | None:
    """One idea, if it's plain text on one line each; a reason that's too long is cut."""
    if not isinstance(entry, dict):
        return None
    prompt, reason = entry.get("prompt"), entry.get("reason") or ""
    if not isinstance(prompt, str) or not isinstance(reason, str):
        return None
    prompt, reason = prompt.strip(), reason.strip()
    if not prompt or len(prompt) > PROMPT_LIMIT or BAD.search(prompt) or BAD.search(reason):
        return None
    if len(reason) > REASON_LIMIT:
        reason = reason[:REASON_LIMIT - 1].rstrip() + "…"
    return {"id": _id(prompt), "prompt": prompt, "reason": reason}


def _id(prompt: str) -> str:
    """The same for a prompt written again with other case, spaces or final dot."""
    same = "".join(prompt.casefold().split()).rstrip(".")
    return hashlib.sha256(same.encode("utf-8")).hexdigest()[:8]


# What tlon keeps


def _stored() -> dict:
    try:
        data = json.loads((paths.cache_dir() / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry(data: dict, name: str) -> dict:
    """An agent's `at`, `items` and `used` (ids), whatever is in the file."""
    entry = data.get(name)
    entry = entry if isinstance(entry, dict) else {}
    items, used = entry.get("items"), entry.get("used")
    return {"at": entry.get("at") if isinstance(entry.get("at"), str) else None,
            "items": [i for i in map(_check, items) if i] if isinstance(items, list) else [],
            "used": [u for u in used if isinstance(u, str)] if isinstance(used, list) else []}


def _update(name: str, change) -> None:
    """Change an agent's entry: one writer at a time, and readers never see half a file."""
    with jobs._locked("ideas"):
        data = _stored()
        entry = _entry(data, name)
        change(entry)
        data[name] = entry
        _write(data)


def _write(data: dict) -> None:
    file = paths.cache_dir() / FILE
    tmp = file.with_name(f".{file.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(file)


def use(name: str, idea: str) -> None:
    """Don't offer this idea again. One that's gone already is fine."""
    if ID.fullmatch(idea):
        _update(name, lambda entry: entry.update(
            used=[*(u for u in entry["used"] if u != idea), idea][-USED:]))


def forget(name: str) -> None:
    """Drop a removed agent's ideas, so a new one with its name doesn't get them."""
    try:
        with jobs._locked("ideas"):
            data = _stored()
            if data.pop(name, None) is not None:
                _write(data)
    except OSError:
        pass


# What apps show


def view(agent: Agent, now: datetime | None = None) -> dict:
    """The `ideas` part of the agent's Home (docs/reference/api.md)."""
    now = now or datetime.now(UTC)
    result = {"on": agent.ideas, "making": False, "error": None, "source": "ready", "at": None,
              "items": []}
    if not agent.ideas:
        return result
    history = [r for r in runs.history(ideas=True) if r.get("agent") == agent.name]
    entry = _entry(_stored(), agent.name)
    written = _when(entry["at"])
    last = next((r for r in reversed(history) if r.get("mode") == MODE), None)
    if last:
        state = status.run_summary(last, now, read_log=False)["status"]
        result["making"] = state == "running"
        # Ideas that came later, from a job, make up for it.
        if state not in ("running", "ok") \
                and not (written and written >= _when(last["started_at"])):
            result["error"] = str(last.get("error") or "It stopped before it was done.")
    if written and now - written <= FRESH:
        items = [i for i in entry["items"] if i["id"] not in entry["used"]][:SHOWN]
        if items:
            return {**result, "source": "agent", "at": entry["at"], "items": items}
    work = [r for r in history if r.get("mode") != MODE]
    return {**result, "items": ready(agent, work, now, entry["used"])[:SHOWN]}


def busy(name: str) -> dict | None:
    """The agent's "New ideas" run that's going, if any."""
    now = datetime.now(UTC)
    return next((r for r in reversed(runs.history(ideas=True))
                 if r.get("agent") == name and r.get("mode") == MODE
                 and status.run_summary(r, now, read_log=False)["status"] == "running"), None)


def _when(stamp: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _day(stamp: str) -> str:
    when = _when(stamp).astimezone()
    return f"{when.day} {when:%B}"


# Ready-made ones


def ready(agent: Agent, history: list[dict], now: datetime, used: list[str]) -> list[dict]:
    """Ideas from what tlon knows about the agent (`history`: its runs, oldest first), best
    first, without those already `used`. When nothing is left to say, one that always holds."""
    mission, last = home.has_mission(agent.path), []
    if mission is False:
        found = [("Interview me about what you should do",
                  "Five short questions, then I write my mission."),
                 ("Suggest three things you could take care of for me",
                  "I don't have a mission yet, so anything is possible."),
                 ("Show me what you can do, with an example",
                  "A quick way to find out what to use me for.")]
    else:
        found = [*_failed(agent, history, now), *_loose(agent), *_finished(agent, history, now),
                 *_no_jobs(agent), *_skill(agent)]
        last = [("Suggest three things you could do for me this week",
                 f"Based on {'my mission and ' if mission else ''}what I know so far.")]

    def left(pairs) -> list[dict]:
        checked = (_check({"prompt": prompt, "reason": reason}) for prompt, reason in pairs)
        return [idea for idea in checked if idea and idea["id"] not in used]

    return left(found) or left(last)


def _failed(agent: Agent, history: list[dict], now: datetime):
    for job in agent.jobs:
        last = next((r for r in reversed(history) if r.get("job") == job), None)
        if last:
            summary = status.run_summary(last, now, read_log=False)
            if summary["status"] in ("failed", "lost") and not summary["retrying"]:
                yield (f"Find out why your {job} job failed, and how to fix it",
                       f"Its last run, on {_day(last['started_at'])}, went wrong.")


def _loose(agent: Agent):
    found = home.git("status", "--porcelain", "--untracked-files=all", "--", ".", cwd=agent.path)
    count = len(found.stdout.splitlines()) if found and found.returncode == 0 else 0
    if count:
        yield ("Go through your changes that aren't in git, and commit the ones to keep",
               "1 file has changes that aren't committed." if count == 1 else
               f"{count} files have changes that aren't committed.")


def _finished(agent: Agent, history: list[dict], now: datetime):
    last = next((r for r in reversed(history) if r.get("job") in agent.jobs
                 and r.get("exit_code") == 0 and r.get("ended_at")), None)
    if last and now - _when(last["ended_at"]) <= FRESH:
        yield (f"Sum up what your last {last['job']} job did",
               f"It finished on {_day(last['ended_at'])}.")


def _no_jobs(agent: Agent):
    if not set(agent.jobs) - {"dream"}:
        yield ("Suggest a job you could do for me on a schedule",
               "Nothing but my dream runs by itself yet." if agent.jobs else
               "Nothing runs by itself yet.")


def _skill(agent: Agent):
    if agent.skills and agent.skills.is_dir():
        names = sorted(f.name for f in agent.skills.iterdir()
                       if f.name != "dreaming" and (f / "SKILL.md").is_file())
        if names:
            yield (f"Show me what your {names[0]} skill is good for",
                   "It's one of the skills I have.")
