"""Which agents exist: folders under the home's agents/ folder, plus external ones listed in
the [agents] table of config.toml."""

import json
import tomllib
from pathlib import Path

from agents_cli import AgentError, home, manifest, paths


def _config() -> dict:
    file = paths.config_file()
    if not file.exists():
        return {}
    try:
        return tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise AgentError(f"{file}: {exc}") from None


def defaults() -> dict:
    return _config().get("defaults", {})


def external() -> dict[str, Path]:
    return {name: Path(path) for name, path in _config().get("agents", {}).items()}


def save_external(agents: dict[str, Path], message: str = "config: update agents") -> None:
    """Rewrite only the [agents] table of config.toml, keeping everything else as written,
    and commit that file to the home repository."""
    file = paths.config_file()
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    start = next((i for i, line in enumerate(lines) if line.strip() == "[agents]"), None)
    if start is None:
        lines += ["", "[agents]"]
        start = len(lines) - 1
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
               len(lines))
    table = [f"{name} = {json.dumps(str(path))}" for name, path in sorted(agents.items())]
    lines[start + 1:end] = table + ([""] if end < len(lines) else [])
    tmp = file.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(file)
    home.git("add", "--", file.name, cwd=file.parent)
    home.git("commit", "-q", "-m", message, "--", file.name, cwd=file.parent)


def home_agents() -> dict[str, Path]:
    folder = paths.agents_dir()
    if not folder.is_dir():
        return {}
    return {p.name: p for p in sorted(folder.iterdir()) if (p / "agent.toml").is_file()}


def load() -> dict[str, Path]:
    """Every known agent, name -> folder. Home agents win over a same-named external entry."""
    return {**external(), **home_agents()}


def add(directory: str | Path) -> manifest.Agent:
    agent = manifest.load(directory)
    if paths.in_home(agent.path):
        return agent  # found automatically
    agents = load()
    current = agents.get(agent.name)
    if current and current.resolve() != agent.path:
        raise AgentError(f"{agent.name} already exists at {current}")
    entries = external()
    entries[agent.name] = agent.path
    save_external(entries, f"config: add {agent.name}")
    return agent


def remove(name: str) -> None:
    if name in home_agents():
        raise AgentError(f"{name} lives in {paths.agents_dir()}; move or delete its folder "
                         "to remove it")
    entries = external()
    if name not in entries:
        raise AgentError(f"unknown agent {name!r}")
    del entries[name]
    save_external(entries, f"config: remove {name}")


def get(name: str) -> manifest.Agent:
    agents = load()
    if name not in agents:
        known = ", ".join(sorted(agents)) or "none yet"
        raise AgentError(f"unknown agent {name!r} ({known}); create one with `agents new` "
                         "or register a folder with `agents add`")
    agent = manifest.load(agents[name])
    if agent.name != name:
        raise AgentError(f"{agents[name]}/agent.toml is named {agent.name!r}, but its folder is "
                         f"{name!r}; make them match")
    return agent
