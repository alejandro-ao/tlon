"""Harness adapters: turn an agent and a request into a command line.

Headless runs always use the harness's JSON event stream: it is saved as the run log,
`final_text` pulls the agent's last reply out of it, and `usage` its model, tokens and cost.
"""

import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from tlon import AgentError, paths
from tlon.manifest import Agent

NAMES = ("tau", "pi", "claude")


class Harness(Protocol):
    name: str
    # True if `chat` can start the session under an id tlon picks; otherwise the CLI finds
    # the session a chat created with `sessions`.
    presets_chat_session: bool

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]: ...

    def sessions(self, agent: Agent) -> list[str]:
        """The agent's session ids, newest first; used to find the session a chat created."""
        ...

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str]) -> list[str]: ...

    def resume(
        self, agent: Agent, session_id: str, prompt: str | None, extra: list[str]
    ) -> list[str]: ...

    def final_text(self, output: str) -> str: ...

    def usage(self, output: str) -> dict:
        """`model`, `tokens` and `cost_usd` from a run's event stream; keys it can't tell are
        left out. A zero cost (e.g. a subscription) is left out too, so it never reads as free."""
        ...

    def transcript(self, output: str) -> list[dict]:
        """A run's steps for people to read: `{"kind": "user" | "text" | "thinking" | "tool" |
        "result" | "error", "text": ..., "name": tool name for tool and result}`, long text cut."""
        ...

    def session_file(self, session_id: str) -> Path | None:
        """Where the harness saved this session, if it still exists."""
        ...

    def thread(self, text: str) -> list[dict]:
        """A saved session as steps (the transcript's format, plus `id` and `at`, an ISO time),
        following its current branch: the last message back through its parents."""
        ...

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        """A long-running process that takes JSONL commands on stdin (`prompt`, `steer`,
        `abort`, `get_state`) and streams events on stdout, continuing `session_id` if given.
        None if this adapter can't chat that way yet."""
        ...

    def rpc_events(self, event: dict) -> list[dict]:
        """Chat events for apps from one RPC event: `partial` (the reply so far, as steps),
        `step` (finished steps), `activity`, `busy`, `error`."""
        ...


SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def _find(root: Path, session_id: str, *patterns: str) -> Path | None:
    if not SESSION_ID.match(session_id) or not root.is_dir():
        return None
    for pattern in patterns:
        match = next(iter(sorted(root.glob(pattern.format(id=session_id)))), None)
        if match:
            return match
    return None


def _branch(entries: list[dict], id_key: str, parent_key: str, is_message) -> list[dict]:
    """Message entries on the current branch, oldest first. Sessions are trees: each entry
    points to its parent, and an edited or retried turn starts a new branch."""
    leaf = next((e for e in reversed(entries) if is_message(e)), None)
    if leaf is None or not leaf.get(id_key):
        return [e for e in entries if is_message(e)]
    by_id = {e[id_key]: e for e in entries if e.get(id_key)}
    chain, seen = [], set()
    while leaf is not None and leaf.get(id_key) not in seen:
        seen.add(leaf.get(id_key))
        chain.append(leaf)
        leaf = by_id.get(leaf.get(parent_key))
    return [e for e in reversed(chain) if is_message(e)]


def _stamp(steps: list[dict | None], entry: dict, id_key: str) -> list[dict]:
    """Give a session entry's steps a stable id and the entry's time."""
    when = entry.get("timestamp")
    if isinstance(when, int | float):
        when = datetime.fromtimestamp(when / 1000 if when > 1e11 else when, UTC).isoformat()
    kept = [s for s in steps if s]
    for i, step in enumerate(kept):
        step["id"] = f"{entry.get(id_key, '')}.{i}"
        if when:
            step["at"] = when
    return kept


def _events(output: str):
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def pi_usage(output: str) -> dict:
    """Usage from a Pi-style event stream (Tau, pi): each finished assistant message carries
    its model and that call's tokens and cost."""
    model, tokens, cost = None, 0, 0.0
    for event in _events(output):
        message = event.get("message")
        if event.get("type") != "message_end" or not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        model = message.get("model") or model
        usage = message.get("usage") or {}
        tokens += usage.get("totalTokens") or 0
        cost += (usage.get("cost") or {}).get("total") or 0.0
    return _usage(model, tokens, cost)


STEP_LIMIT = 4000


def _step(kind: str, text, name: str | None = None) -> dict | None:
    if not isinstance(text, str):
        text = json.dumps(text, indent=2, ensure_ascii=False)
    if not text.strip():
        return None
    if len(text) > STEP_LIMIT:
        text = text[:STEP_LIMIT] + f"\n… ({len(text) - STEP_LIMIT} more characters in the log)"
    step = {"kind": kind, "text": text}
    if name:
        step["name"] = name
    return step


def _text(content) -> str:
    """Plain text of a message's content: a string, or a list of text parts."""
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or []
                   if isinstance(p, dict) and p.get("type") == "text")


def _assistant_steps(parts, tool_type: str, args_key: str) -> list[dict | None]:
    """Steps of one assistant message; adjacent text parts are one step."""
    steps: list[dict | None] = []
    text: list[str] = []

    def flush():
        if text:
            steps.append(_step("text", "".join(text)))
            text.clear()

    for part in parts or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            text.append(part.get("text", ""))
            continue
        flush()
        if kind == "thinking":
            steps.append(_step("thinking", part.get("thinking", "")))
        elif kind == tool_type:
            steps.append(_step("tool", part.get(args_key, {}), part.get("name")))
    flush()
    return steps


def _pi_steps(message: dict) -> list[dict | None]:
    role, content = message.get("role"), message.get("content")
    if role == "user":
        return [_step("user", _text(content))]
    if role == "toolResult":
        return [_step("result", _text(content), message.get("toolName"))]
    if role == "assistant":
        return _assistant_steps(content, "toolCall", "arguments")
    if role == "error":
        return [_step("error", _text(content))]
    return []


def pi_transcript(output: str) -> list[dict]:
    steps = []
    for event in _events(output):
        message = event.get("message")
        if event.get("type") == "message_end" and isinstance(message, dict):
            steps += _pi_steps(message)
    return [s for s in steps if s]


def pi_rpc_events(event: dict) -> list[dict]:
    """Tau and pi RPC: while the agent writes, each `message_update` carries the whole
    message so far; `message_end` finishes a message; `agent_settled` ends the turn."""
    kind, message = event.get("type"), event.get("message")
    if kind == "message_update" and isinstance(message, dict):
        return [{"type": "partial", "steps": [s for s in _pi_steps(message) if s]}]
    if kind == "message_end" and isinstance(message, dict):
        return [{"type": "step", "steps": [s for s in _pi_steps(message) if s]}]
    if kind == "tool_execution_start":
        return [{"type": "activity", "text": f"running {event.get('toolName') or 'a tool'}"}]
    if kind == "agent_start":
        return [{"type": "busy", "busy": True}]
    if kind == "agent_settled":
        return [{"type": "busy", "busy": False}]
    if kind == "rpc_error":
        return [{"type": "error", "text": str(event.get("error", "unknown error"))}]
    return []


def _pi_message(entry: dict) -> dict | None:
    """A session entry's message: `message` in current Tau and pi, `data` in older Tau."""
    if entry.get("type") != "message":
        return None
    message = entry.get("message", entry.get("data"))
    return message if isinstance(message, dict) else None


def pi_thread(text: str) -> list[dict]:
    """Tau and pi sessions: one entry per message, linked by `parent_id` (Tau), `parentId`
    (pi) or `parent` (older Tau)."""
    entries = list(_events(text))
    parent = next((k for k in ("parent_id", "parentId", "parent")
                   if any(k in e for e in entries)), "parent_id")
    steps = []
    for entry in _branch(entries, "id", parent, lambda e: _pi_message(e) is not None):
        steps += _stamp(_pi_steps(_pi_message(entry)), entry, "id")
    return steps


def _usage(model: str | None, tokens: int, cost: float) -> dict:
    found: dict = {}
    if model:
        found["model"] = model
    if tokens:
        found["tokens"] = tokens
    if cost > 0:
        found["cost_usd"] = round(cost, 4)
    return found


def last_assistant_text(output: str) -> str:
    """Text of the last assistant message in a Pi-style JSON event stream (Tau, pi)."""
    text = ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if event.get("type") == "message_end" and isinstance(message, dict):
            if message.get("role") == "assistant":
                parts = message.get("content") or []
                text = "".join(
                    p.get("text", "") for p in parts
                    if isinstance(p, dict) and p.get("type") == "text"
                )
    return text


class Tau:
    name = "tau"
    presets_chat_session = False

    def session_file(self, session_id: str) -> Path | None:
        """`~/.tau/sessions/<folder>/<id>.jsonl` (older sessions sit at the top level)."""
        return _find(Path.home() / ".tau" / "sessions", session_id, "*/{id}.jsonl", "{id}.jsonl")

    def _base(self, agent: Agent) -> list[str]:
        cmd = ["tau", "--cwd", str(agent.path)]
        model = agent.models.get(self.name)
        if model:
            provider, _, name = model.partition("/")
            cmd += ["--provider", provider, "--model", name] if name else ["--model", provider]
        for file in agent.context:
            cmd += ["--append-system-prompt", str(file)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        # Tau accepts --session-id only in print mode; the CLI finds the id afterwards.
        return [*self._base(agent), *extra]

    def sessions(self, agent: Agent) -> list[str]:
        """Ids from `tau sessions` (id, title, model, cwd; newest first) for this agent's cwd."""
        try:
            result = subprocess.run(["tau", "sessions"], cwd=agent.path, capture_output=True,
                                    text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return []
        ids = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) >= 4 and fields[-1] == str(agent.path):
                ids.append(fields[0])
        return ids

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str]) -> list[str]:
        return [
            *self._base(agent), "-p", "--mode", "json", "--session-id", session_id, *extra, prompt
        ]

    def resume(
        self, agent: Agent, session_id: str, prompt: str | None, extra: list[str]
    ) -> list[str]:
        cmd = [*self._base(agent), "--session", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, "-p", "--mode", "json", *extra, prompt]

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        cmd = [*self._base(agent), "--mode", "rpc"]
        return [*cmd, "--session", session_id] if session_id else cmd

    def rpc_events(self, event: dict) -> list[dict]:
        return pi_rpc_events(event)

    def final_text(self, output: str) -> str:
        return last_assistant_text(output)

    def usage(self, output: str) -> dict:
        return pi_usage(output)

    def transcript(self, output: str) -> list[dict]:
        return pi_transcript(output)

    def thread(self, text: str) -> list[dict]:
        return pi_thread(text)


class Pi:
    """pi (pi.dev): Tau's flags and event stream, but `--session-id` works interactively too,
    and project skills load only from trusted folders, so they are passed explicitly."""

    name = "pi"
    presets_chat_session = True

    def session_file(self, session_id: str) -> Path | None:
        """`~/.pi/agent/sessions/<folder>/<time>_<id>.jsonl`."""
        return _find(Path.home() / ".pi" / "agent" / "sessions", session_id, "*/*_{id}.jsonl")

    def _base(self, agent: Agent) -> list[str]:
        cmd = ["pi"]
        model = agent.models.get(self.name)
        if model:
            cmd += ["--model", model]
        for file in agent.context:
            cmd += ["--append-system-prompt", str(file)]
        if agent.skills and agent.skills.is_dir():
            cmd += ["--skill", str(agent.skills)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), "--session-id", session_id, *extra]

    def sessions(self, agent: Agent) -> list[str]:
        return []

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        return None  # not wired up yet: chat from apps is Tau-only for now

    def rpc_events(self, event: dict) -> list[dict]:
        return []

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), "-p", "--mode", "json", "--session-id", session_id, *extra,
                "--", prompt]

    def resume(
        self, agent: Agent, session_id: str, prompt: str | None, extra: list[str]
    ) -> list[str]:
        cmd = [*self._base(agent), "--session-id", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, "-p", "--mode", "json", *extra, "--", prompt]

    def final_text(self, output: str) -> str:
        return last_assistant_text(output)

    def usage(self, output: str) -> dict:
        return pi_usage(output)

    def transcript(self, output: str) -> list[dict]:
        return pi_transcript(output)

    def thread(self, text: str) -> list[dict]:
        return pi_thread(text)


class Claude:
    """Claude Code. It reads neither AGENTS.md nor `.agents/skills`, so the context files
    (AGENTS.md first, unless there is a CLAUDE.md) go in the system prompt, and the skills
    folder is loaded as a plugin named after the agent. Agents run with full permissions
    (`bypassPermissions`): nothing asks for approval, in chats or unattended runs."""

    name = "claude"
    presets_chat_session = True
    permission_mode = "bypassPermissions"

    def _context(self, agent: Agent) -> str:
        files = list(agent.context)
        agents_md = agent.path / "AGENTS.md"
        if agents_md.is_file() and not (agent.path / "CLAUDE.md").exists():
            files.insert(0, agents_md)
        return "\n\n".join(f"# {f.name}\n\n{f.read_text(encoding='utf-8').strip()}"
                           for f in files)

    def _plugin(self, agent: Agent) -> Path | None:
        """A plugin folder whose `skills` links to the agent's skills, rebuilt as needed."""
        if not agent.skills or not agent.skills.is_dir():
            return None
        folder = paths.cache_dir() / "claude-plugins" / agent.name
        manifest = folder / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": agent.name,
                                        "description": f"Skills of the {agent.name} agent"}))
        link = folder / "skills"
        if link.is_symlink() and link.readlink() != agent.skills:
            link.unlink()
        if not link.is_symlink():
            link.symlink_to(agent.skills, target_is_directory=True)
        return folder

    def _base(self, agent: Agent) -> list[str]:
        cmd = ["claude", "--permission-mode", self.permission_mode]
        model = agent.models.get(self.name)
        if model:
            cmd += ["--model", model]
        context = self._context(agent)
        if context:
            cmd += ["--append-system-prompt", context]
        plugin = self._plugin(agent)
        if plugin:
            cmd += ["--plugin-dir", str(plugin)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), "--session-id", session_id, *extra]

    def sessions(self, agent: Agent) -> list[str]:
        return []

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        return None  # not wired up yet: chat from apps is Tau-only for now

    def rpc_events(self, event: dict) -> list[dict]:
        return []

    def _print(self) -> list[str]:
        return ["-p", "--output-format", "stream-json", "--verbose"]

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), *self._print(), "--session-id", session_id, *extra,
                "--", prompt]

    def resume(
        self, agent: Agent, session_id: str, prompt: str | None, extra: list[str]
    ) -> list[str]:
        cmd = [*self._base(agent), "--resume", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, *self._print(), *extra, "--", prompt]

    def final_text(self, output: str) -> str:
        """The `result` of Claude's stream-json output, else the last assistant text."""
        text = ""
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result" and isinstance(event.get("result"), str):
                return event["result"]
            message = event.get("message")
            if event.get("type") == "assistant" and isinstance(message, dict):
                parts = [p.get("text", "") for p in message.get("content") or []
                         if isinstance(p, dict) and p.get("type") == "text"]
                if parts:
                    text = "".join(parts)
        return text


    def usage(self, output: str) -> dict:
        """The model from the first assistant message; tokens and cost from the result event,
        which covers the whole run."""
        model, tokens, cost = None, 0, 0.0
        for event in _events(output):
            message = event.get("message")
            if event.get("type") == "assistant" and isinstance(message, dict) and not model:
                model = message.get("model")
            if event.get("type") == "result":
                usage = event.get("usage") or {}
                tokens = sum(usage.get(key) or 0 for key in (
                    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                    "output_tokens"))
                cost = event.get("total_cost_usd") or 0.0
        return _usage(model, tokens, cost)

    @staticmethod
    def _steps(kind: str, message: dict, names: dict) -> list[dict | None]:
        """One stream or session entry's steps; `names` maps tool ids to tool names, so a
        result can say which tool it came from."""
        content = message.get("content")
        if kind == "user" and isinstance(content, str):
            return [_step("user", content)]
        if kind == "user":
            steps = []
            for part in content or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_result":
                    steps.append(_step("result", _text(part.get("content")),
                                       names.get(part.get("tool_use_id"))))
                elif part.get("type") == "text":
                    steps.append(_step("user", part.get("text", "")))
            return steps
        if kind == "assistant":
            for part in content or []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    names[part.get("id")] = part.get("name")
            return _assistant_steps(content, "tool_use", "input")
        return []

    def transcript(self, output: str) -> list[dict]:
        steps, names = [], {}
        for event in _events(output):
            if isinstance(event.get("message"), dict):
                steps += self._steps(event.get("type"), event["message"], names)
        return [s for s in steps if s]

    def session_file(self, session_id: str) -> Path | None:
        """`~/.claude/projects/<folder>/<id>.jsonl` (`$CLAUDE_CONFIG_DIR` instead of
        `~/.claude` when set)."""
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        return _find(root / "projects", session_id, "*/{id}.jsonl")

    def thread(self, text: str) -> list[dict]:
        """Claude sessions link entries by `uuid`/`parentUuid`; subagent work (sidechains)
        and injected context (`isMeta`) are left out."""
        entries = list(_events(text))

        def is_message(e: dict) -> bool:
            return (e.get("type") in ("user", "assistant") and not e.get("isSidechain")
                    and isinstance(e.get("message"), dict))

        steps, names = [], {}
        for entry in _branch(entries, "uuid", "parentUuid", is_message):
            if not entry.get("isMeta"):
                steps += _stamp(self._steps(entry["type"], entry["message"], names), entry,
                                "uuid")
        return steps


ADAPTERS: dict[str, Harness] = {"tau": Tau(), "pi": Pi(), "claude": Claude()}


def get(name: str) -> Harness:
    if name not in NAMES:
        raise AgentError(f"unknown harness {name!r} (known: {', '.join(NAMES)})")
    if name not in ADAPTERS:
        raise AgentError(f"the {name} adapter isn't implemented yet; use --harness tau")
    return ADAPTERS[name]
