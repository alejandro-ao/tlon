"""Harness adapters: turn an agent and a request into a command line.

Headless runs always use the harness's JSON event stream: it is saved as the run log,
`final_text` pulls the agent's last reply out of it, and `usage` its model, tokens and cost.
"""

import json
import subprocess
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

    def final_text(self, output: str) -> str:
        return last_assistant_text(output)

    def usage(self, output: str) -> dict:
        return pi_usage(output)


class Pi:
    """pi (pi.dev): Tau's flags and event stream, but `--session-id` works interactively too,
    and project skills load only from trusted folders, so they are passed explicitly."""

    name = "pi"
    presets_chat_session = True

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


class Claude:
    """Claude Code. It reads neither AGENTS.md nor `.agents/skills`, so the context files
    (AGENTS.md first, unless there is a CLAUDE.md) go in the system prompt, and the skills
    folder is loaded as a plugin named after the agent. Unattended runs use the `auto`
    permission mode: a classifier allows routine actions and blocks risky ones."""

    name = "claude"
    presets_chat_session = True
    permission_mode = "auto"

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


ADAPTERS: dict[str, Harness] = {"tau": Tau(), "pi": Pi(), "claude": Claude()}


def get(name: str) -> Harness:
    if name not in NAMES:
        raise AgentError(f"unknown harness {name!r} (known: {', '.join(NAMES)})")
    if name not in ADAPTERS:
        raise AgentError(f"the {name} adapter isn't implemented yet; use --harness tau")
    return ADAPTERS[name]
