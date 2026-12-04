"""The registry: agent name -> agent folder, in `registry.toml`."""

import json
import tomllib
from pathlib import Path

from agents_cli import AgentError, manifest, paths


def _file() -> Path:
    return paths.config_dir() / "registry.toml"


def load() -> dict[str, Path]:
    file = _file()
    if not file.exists():
        return {}
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise AgentError(f"{file}: {exc}") from None
    return {name: Path(path) for name, path in data.get("agents", {}).items()}


def save(agents: dict[str, Path]) -> None:
    file = _file()
    file.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[agents]"] + [
        f"{name} = {json.dumps(str(path))}" for name, path in sorted(agents.items())
    ]
    tmp = file.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(file)


def add(directory: str | Path) -> manifest.Agent:
    agent = manifest.load(directory)
    agents = load()
    current = agents.get(agent.name)
    if current and current != agent.path:
        raise AgentError(f"{agent.name} is already registered at {current}")
    agents[agent.name] = agent.path
    save(agents)
    return agent


def remove(name: str) -> None:
    agents = load()
    if name not in agents:
        raise AgentError(f"unknown agent {name!r}")
    del agents[name]
    save(agents)


def get(name: str) -> manifest.Agent:
    agents = load()
    if name not in agents:
        known = ", ".join(sorted(agents)) or "none registered"
        raise AgentError(f"unknown agent {name!r} ({known}); register it with `agents add`")
    return manifest.load(agents[name])
