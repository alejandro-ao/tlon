"""Run history: one `start` and one `end` event per run in `runs.jsonl`."""

import functools
import json
import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tlon import AgentError, paths

IDEAS = "ideas"  # the `mode` of a run that only asks for ideas (`ideas`)


def _file() -> Path:
    return paths.runs_file()


def log_path(agent: str, run_id: str) -> Path:
    return paths.logs_dir() / agent / f"{run_id}.jsonl"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id() -> str:
    return str(uuid.uuid4())


def _append(event: dict) -> None:
    file = _file()
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("a", encoding="utf-8") as out:
        out.write(json.dumps(event) + "\n")


def start(run_id: str, **fields) -> None:
    """Record a run's start, with the pid of the process that will record its end (a chat's
    is the server's) and when that process started (`pid_start`), so a run whose process
    died without recording it reads as lost, even once its pid is reused."""
    own = {"pid": os.getpid()}
    started = _own_start() if "pid" not in fields else None  # another pid: its caller says
    if started:
        own["pid_start"] = started
    _append({"event": "start", "run_id": run_id, "started_at": now(), **own, **fields})


def process_start(pid: int) -> str | None:
    """When the process with this pid started, as `ps` says it (to the second); None if
    there's no such process or `ps` can't tell."""
    try:
        result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                text=True, timeout=5, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    started = " ".join(result.stdout.split())
    return started if result.returncode == 0 and started else None


@functools.cache
def _own_start() -> str | None:
    return process_start(os.getpid())


def alive(pid, pid_start: str | None = None) -> bool:
    """False if no process has this pid, or (with `pid_start`, recorded at the run's start)
    the process that has it now started at another time: the pid was reused after a crash
    or restart. Runs recorded before tlon kept pids count as alive; without `pid_start`, any
    process with the pid counts."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # it exists but isn't ours (EPERM), or the check failed
        pass
    if isinstance(pid_start, str) and pid_start:
        now_start = _own_start() if pid == os.getpid() else process_start(pid)
        if now_start is not None and now_start != pid_start:
            return False
    return True


def note(run_id: str, **fields) -> None:
    """Add fields to a recorded run (merged into it by `history`)."""
    _append({"event": "note", "run_id": run_id, **fields})


def end(run_id: str, exit_code: int, **fields) -> None:
    _append({"event": "end", "run_id": run_id, "ended_at": now(), "exit_code": exit_code,
             **fields})


def history(ideas: bool = False) -> list[dict]:
    """Runs merged from their events, oldest first. Those that only asked for ideas are left
    out unless you ask: they're no conversation and none of the agent's work, so nothing that
    lists, searches or judges runs should see them."""
    file = _file()
    if not file.exists():
        return []
    merged: dict[str, dict] = {}
    for line in file.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        run = merged.setdefault(event.get("run_id", ""), {})
        run.update({k: v for k, v in event.items() if k != "event"})
    return sorted((r for r in merged.values() if "started_at" in r
                   and (ideas or r.get("mode") != IDEAS)), key=lambda r: r["started_at"])


def unsent(group: list[dict]) -> bool:
    """Whether a conversation (its runs) has nothing in it yet: only chats from apps that
    never sent a message (`sent: false`; a model switch or a command isn't one). Lists and
    search leave it out until its first message. Runs recorded before tlon kept `sent`
    count as sent."""
    return all(r.get("mode") == "chat" and r.get("sent") is False for r in group)


def find(ref: str, agent: str | None = None) -> dict:
    """A run by id or unique id prefix; `last` means the newest run (of `agent`, if given)."""
    runs = [r for r in history() if agent is None or r.get("agent") == agent]
    if ref == "last":
        if not runs:
            raise AgentError("no runs recorded yet")
        return runs[-1]
    matches = [r for r in runs if r["run_id"].startswith(ref)]
    if not matches:
        if any(r["run_id"].startswith(ref) for r in history(ideas=True)):
            raise AgentError(f"run {ref[:8]} only asked for ideas: there's nothing to continue")
        raise AgentError(f"no run matches {ref!r}")
    if len(matches) > 1:
        raise AgentError(f"{ref!r} matches {len(matches)} runs; use more characters")
    return matches[0]
