"""Harness adapters: turn an agent and a request into a command line.

Headless runs always use the harness's JSON event stream: it is saved as the run log,
and `final_text` pulls the agent's last reply out of it.
"""

import json
import subprocess
from typing import Protocol

from agents_cli import AgentError
from agents_cli.manifest import Agent

NAMES = ("tau", "pi", "claude")


class Harness(Protocol):
    name: str

    def chat(self, agent: Agent, extra: list[str]) -> list[str]: ...

    def sessions(self, agent: Agent) -> list[str]:
        """The agent's session ids, newest first; used to find the session a chat created."""
        ...

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str]) -> list[str]: ...

    def resume(
        self, agent: Agent, session_id: str, prompt: str | None, extra: list[str]
    ) -> list[str]: ...

    def final_text(self, output: str) -> str: ...


class Tau:
    name = "tau"

    def _base(self, agent: Agent) -> list[str]:
        cmd = ["tau", "--cwd", str(agent.path)]
        model = agent.models.get(self.name)
        if model:
            provider, _, name = model.partition("/")
            cmd += ["--provider", provider, "--model", name] if name else ["--model", provider]
        for file in agent.context:
            cmd += ["--append-system-prompt", str(file)]
        return cmd

    def chat(self, agent: Agent, extra: list[str]) -> list[str]:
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
        """Text of the last assistant message in Tau's JSON event stream."""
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


ADAPTERS: dict[str, Harness] = {"tau": Tau()}


def get(name: str) -> Harness:
    if name not in NAMES:
        raise AgentError(f"unknown harness {name!r} (known: {', '.join(NAMES)})")
    if name not in ADAPTERS:
        raise AgentError(f"the {name} adapter isn't implemented yet; use --harness tau")
    return ADAPTERS[name]
