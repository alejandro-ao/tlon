"""Subagents: tasks a Tau agent hands to helper agents with its own model and tools.

Tau runs them (its built-in `subagents` extension); tlon decides whether an agent may use them
and how deep they nest, and reads what they did from Tau's files.

- Settings: `[subagents]` in agent.toml (`enabled`, `max_depth`), else `subagents` in the
  `[defaults]` table of config.toml, else on; the depth, else 1. Depth counts levels below the
  main agent, as Tau does: 1 lets the main agent use subagents that can't start their own, 2
  lets those start one more level (Tau's own default, and the most tlon allows). tlon always
  passes whether they're on and how deep, and always has Tau load its `subagents` extension,
  so what you turn off in Tau's own UI (`~/.tau/settings.json`) doesn't reach tlon's chats and
  runs. All as environment variables (`environ`): `TAU_SUBAGENTS`, `TAU_SUBAGENTS_MAX_DEPTH`,
  and `subagents` added to `TAU_ENABLED_EXTENSIONS`. An older Tau ignores them, where it would
  refuse a flag it doesn't know.
- Files: Tau keeps each subagent beside its main session, in `<session>.subagents/`: a
  `<id>.json` summary and a `<id>.jsonl` session (nested ones in the same folder, with their
  `parentId`). `listing` and `conversation` read them; nothing here writes there.
"""

import json
import os
import re
from pathlib import Path

from tlon import manifest, threads

MIN_DEPTH, MAX_DEPTH, DEFAULT_DEPTH = 1, 2, 1
ENABLED_ENV, DEPTH_ENV = "TAU_SUBAGENTS", "TAU_SUBAGENTS_MAX_DEPTH"
EXTENSIONS_ENV, EXTENSION = "TAU_ENABLED_EXTENSIONS", "subagents"  # Tau's extension list
FOLDER_SUFFIX = ".subagents"
ID = re.compile(r"[A-Za-z0-9_-]{1,80}")  # fullmatch
ACTIVE = ("queued", "running")
KEY = "subagents"  # in config.toml's [defaults]


def set_by_default() -> bool | None:
    """config.toml's `[defaults] subagents`, if it says."""
    from tlon import registry  # (registry imports what imports this)

    value = registry.defaults().get(KEY)
    return value if isinstance(value, bool) else None


def default_enabled() -> bool:
    """The default for agents that don't say: config.toml's, else on (Tau's own default)."""
    found = set_by_default()
    return True if found is None else found


def resolved(agent: manifest.Agent) -> dict:
    """`{enabled, max_depth}` for this agent, defaults filled in."""
    own = agent.subagents
    enabled = own.get("enabled")
    depth = own.get("max_depth")
    return {"enabled": enabled if isinstance(enabled, bool) else default_enabled(),
            "max_depth": depth if isinstance(depth, int) and not isinstance(depth, bool)
            else DEFAULT_DEPTH}


def environ(agent: manifest.Agent, harness: str, base: dict | None = None) -> dict[str, str]:
    """The environment to start `harness` for the agent with: `base` (else this process's),
    plus, for Tau, the subagent settings (`resolved`'s `enabled` and `max_depth`) and Tau's
    `subagents` extension kept loaded, whatever Tau's own settings say, so the app's toggle
    always has something to talk to."""
    env = dict(os.environ if base is None else base)
    if harness == "tau":
        found = resolved(agent)
        env[ENABLED_ENV] = "1" if found["enabled"] else "0"
        listed = [name for name in env.get(EXTENSIONS_ENV, "").split(",") if name.strip()]
        if EXTENSION not in (name.strip() for name in listed):
            listed.append(EXTENSION)
        env[EXTENSIONS_ENV] = ",".join(listed)
        env[DEPTH_ENV] = str(found["max_depth"])
    return env


def set_default(enabled: bool) -> bool:
    """Set `subagents` in config.toml's `[defaults]` table and commit it (`defaults.write`).
    Returns the new default."""
    from tlon import defaults

    if not isinstance(enabled, bool):
        raise ValueError("`subagents` must be true or false")
    return defaults.write(KEY, enabled, "true" if enabled else "false",
                          f"config: subagents {'on' if enabled else 'off'} by default")


# Reading what Tau saved


def folder(session_file: Path | None) -> Path | None:
    """Where Tau keeps this session's subagents."""
    if session_file is None:
        return None
    return session_file.parent / f"{session_file.stem}{FOLDER_SUFFIX}"


def _summary(file: Path) -> dict | None:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        return None
    return plain(data)


def plain(data: dict) -> dict:
    """A Tau subagent summary (camelCase, as in its events and files) as tlon's JSON."""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tokens = sum(v for k, v in usage.items() if k != "cost" and isinstance(v, int | float))
    cost = usage.get("cost")
    return {
        "id": data.get("id"), "title": data.get("title") or "",
        "task": data.get("task") or "", "depth": data.get("depth") or 1,
        "parent_id": data.get("parentId"), "tool_call_id": data.get("toolCallId"),
        "background": bool(data.get("background")),
        "status": data.get("status") or "queued", "result": data.get("result"),
        "error": data.get("error"), "model": data.get("model"),
        "created_at": threads.iso(data.get("createdAt")),
        "started_at": threads.iso(data.get("startedAt")),
        "ended_at": threads.iso(data.get("endedAt")), "turns": data.get("turns") or 0,
        "tool_calls": data.get("toolCalls") or 0, "activity": data.get("activity"),
        "tokens": int(tokens), "cost_usd": round(cost, 4)
        if isinstance(cost, int | float) and cost > 0 else None,
    }


def listing(session_file: Path | None) -> list[dict]:
    """Every subagent Tau saved for this session, oldest first."""
    where = folder(session_file)
    if where is None or not where.is_dir():
        return []
    found = [s for s in (_summary(f) for f in where.glob("*.json")) if s]
    return sorted(found, key=lambda s: (s.get("created_at") or "", s["id"]))


def session(session_file: Path | None, subagent_id: str) -> tuple[dict, Path]:
    """One subagent's summary and session file. Raises LookupError if there's none."""
    if not ID.fullmatch(subagent_id or ""):
        raise LookupError(f"no subagent {subagent_id!r}")
    where = folder(session_file)
    summary = _summary(where / f"{subagent_id}.json") if where else None
    if summary is None:
        raise LookupError(f"no subagent {subagent_id!r} in this conversation")
    return summary, where / f"{subagent_id}.jsonl"


def conversation(session_file: Path | None, subagent_id: str,
                 root: Path | None = None) -> dict:
    """A subagent's summary and its conversation as turns (as a thread's)."""
    summary, file = session(session_file, subagent_id)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError:
        text = ""
    messages = threads.pi_messages(text)
    live = summary["status"] in ACTIVE
    return {**summary, "conversation": threads.turns(messages, root, live=live)}
