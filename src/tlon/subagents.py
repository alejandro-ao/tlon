"""Subagents: tasks a Tau agent hands to helper agents with its own model and tools.

Tau runs them (its built-in `subagents` extension); tlon decides whether an agent may use them
and how deep they nest, and reads what they did from Tau's files.

- Settings: `[subagents]` in agent.toml (`enabled`, `max_depth`), else `subagents` in the
  `[defaults]` table of config.toml, else on; the depth, else Tau's own (2). tlon always
  passes whether they're on, and always has Tau load its `subagents` extension, so what you
  turn off in Tau's own UI (`~/.tau/settings.json`) doesn't reach tlon's chats and runs. All
  as environment variables (`environ`): `TAU_SUBAGENTS`, `TAU_SUBAGENTS_MAX_DEPTH`, and
  `subagents` added to `TAU_ENABLED_EXTENSIONS`. An older Tau ignores them, where it would
  refuse a flag it doesn't know.
- Files: Tau keeps each subagent beside its main session, in `<session>.subagents/`: a
  `<id>.json` summary and a `<id>.jsonl` session (nested ones in the same folder, with their
  `parentId`). `listing` and `conversation` read them; nothing here writes there.
"""

import json
import os
import re
import tomllib
from pathlib import Path

from tlon import manifest, paths, threads

MIN_DEPTH, MAX_DEPTH, DEFAULT_DEPTH = 1, 3, 2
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
    plus, for Tau, the subagent settings (`resolved`'s `enabled`) and Tau's `subagents`
    extension kept loaded, whatever Tau's own settings say, so the app's toggle always has
    something to talk to."""
    env = dict(os.environ if base is None else base)
    if harness == "tau":
        own = agent.subagents
        env[ENABLED_ENV] = "1" if resolved(agent)["enabled"] else "0"
        listed = [name for name in env.get(EXTENSIONS_ENV, "").split(",") if name.strip()]
        if EXTENSION not in (name.strip() for name in listed):
            listed.append(EXTENSION)
        env[EXTENSIONS_ENV] = ",".join(listed)
        depth = own.get("max_depth")
        if isinstance(depth, int) and not isinstance(depth, bool):
            env[DEPTH_ENV] = str(depth)
    return env


def set_default(enabled: bool) -> bool:
    """Set `subagents` in config.toml's `[defaults]` table (only that line; the rest stays as
    written, line endings too) and commit only that file, the way app edits are committed: in
    a temporary index, without pulling. Returns the new default. Refuses (context.Refused)
    when config.toml doesn't parse, would change in any other way, or has uncommitted
    changes."""
    from tlon import context, jobs

    if not isinstance(enabled, bool):
        raise ValueError("`subagents` must be true or false")
    file = paths.config_file()
    deadline = context.Deadline()
    with context.WRITING, jobs._locked("config"):
        before = file.read_bytes() if file.exists() else b""
        try:
            text = before.decode("utf-8")
            old = tomllib.loads(text)
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise context.Invalid("config.toml doesn't parse; fix it by hand",
                                  reason="invalid") from None
        new = _with_default(text, enabled)
        defaults = old.get("defaults", {})
        try:
            same = isinstance(defaults, dict) and tomllib.loads(new) == {
                **old, "defaults": {**defaults, KEY: enabled}}
        except tomllib.TOMLDecodeError:
            same = False
        if not same:
            raise context.Invalid("couldn't set the default in config.toml; edit it by hand",
                                  reason="invalid")
        if new == text:
            return enabled
        data = new.encode("utf-8")
        file.parent.mkdir(parents=True, exist_ok=True)
        repo = context._toplevel(file.parent)
        rel = file.relative_to(repo).as_posix() if repo and file.is_relative_to(repo) \
            else None
        if rel is None or not before \
                or context._run(repo, "ls-files", "--error-unmatch", "--", rel).returncode:
            context._write(file, data)  # not in git yet: nothing to commit
            return enabled
        head = context._ready(repo)
        if context._dirty(repo, rel):
            raise context._uncommitted("config.toml")
        mode = (context._blob(repo, head, rel) or (b"", "100644"))[1]
        writes = {rel: (data, mode)}
        message = f"config: subagents {'on' if enabled else 'off'} by default"
        commit = context._commit_tree(repo, head, writes, [message, context.TRAILER])
        if commit is not None:
            def still() -> None:
                if file.read_bytes() != before or context._dirty(repo, rel):
                    raise context._uncommitted("config.toml")

            context._land(repo, head, commit, writes, deadline, still)
    if commit is not None:
        context._push(repo)  # best effort, as other app edits
    return enabled


def _with_default(text: str, enabled: bool) -> str:
    """config.toml with `subagents` set in its `[defaults]` table (added first if missing)."""
    from tlon import jobs

    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    line = f"{KEY} = {'true' if enabled else 'false'}"
    start = next((i for i, text in enumerate(lines) if jobs._header(text) == "defaults"), None)
    if start is None:
        # First, unless top-level keys come first: then after them, before the first table.
        first = next((i for i, text in enumerate(lines) if text.lstrip().startswith("[")),
                     len(lines))
        lines[first:first] = ["[defaults]", line] + ([""] if first < len(lines) else [])
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].lstrip().startswith("[")), len(lines))
        found = next((i for i in range(start + 1, end)
                      if re.match(rf"\s*{KEY}\s*=", lines[i])), None)
        if found is not None:
            lines[found] = line
        else:
            last = max((i for i in range(start, end)
                        if lines[i].strip() and not lines[i].lstrip().startswith("#")),
                       default=start)
            lines.insert(last + 1, line)
    return newline.join(lines) + newline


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
