"""Run history: one `start` and one `end` event per run in `runs.jsonl`."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from agents_cli import AgentError, paths


def _file() -> Path:
    return paths.state_dir() / "runs.jsonl"


def log_path(agent: str, run_id: str) -> Path:
    return paths.state_dir() / "logs" / agent / f"{run_id}.jsonl"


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
    _append({"event": "start", "run_id": run_id, "started_at": now(), **fields})


def end(run_id: str, exit_code: int, **fields) -> None:
    _append({"event": "end", "run_id": run_id, "ended_at": now(), "exit_code": exit_code,
             **fields})


def history() -> list[dict]:
    """Runs merged from their events, oldest first."""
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
    return sorted((r for r in merged.values() if "started_at" in r), key=lambda r: r["started_at"])


def find(ref: str, agent: str | None = None) -> dict:
    """A run by id or unique id prefix; `last` means the newest run (of `agent`, if given)."""
    runs = [r for r in history() if agent is None or r.get("agent") == agent]
    if ref == "last":
        if not runs:
            raise AgentError("no runs recorded yet")
        return runs[-1]
    matches = [r for r in runs if r["run_id"].startswith(ref)]
    if not matches:
        raise AgentError(f"no run matches {ref!r}")
    if len(matches) > 1:
        raise AgentError(f"{ref!r} matches {len(matches)} runs; use more characters")
    return matches[0]
