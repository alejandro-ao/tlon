"""Which agents exist: folders under the home's agents/ folder, plus external ones listed in
the [agents] table of config.toml."""

import json
import os
import shutil
import threading
import tomllib
from pathlib import Path

from tlon import AgentError, home, manifest, paths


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


def save_external(agents: dict[str, Path], message: str = "config: update agents",
                  push: bool = True) -> None:
    """Rewrite only the [agents] table of config.toml, keeping everything else as written,
    and commit that file to the home repository (pushed unless `push` is false)."""
    from tlon import jobs  # (jobs imports this)

    with jobs._locked("config"):  # one writer at a time, as `subagents.set_default`
        _save_agents(agents)
    home.commit(message, paths.config_file().name, and_push=push)


def _save_agents(agents: dict[str, Path]) -> None:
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
    tmp = file.with_name(f".{file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(file)


def home_agents() -> dict[str, Path]:
    folder = paths.agents_dir()
    if not folder.is_dir():
        return {}
    return {p.name: p for p in sorted(folder.iterdir()) if (p / "agent.toml").is_file()}


def load() -> dict[str, Path]:
    """Every known agent, name -> folder. Home agents win over a same-named external entry."""
    return {**external(), **home_agents()}


def add(directory: str | Path, push: bool = True) -> manifest.Agent:
    agent = manifest.load(directory)
    if paths.in_home(agent.path):
        return agent  # found automatically
    agents = load()
    current = agents.get(agent.name)
    if current and current.resolve() != agent.path:
        raise AgentError(f"{agent.name} already exists at {current}")
    entries = external()
    entries[agent.name] = agent.path
    save_external(entries, f"config: add {agent.name}", push)
    return agent


def uncommitted(name: str) -> list[str]:
    """Files in a home agent's folder that git doesn't have: changed, untracked or ignored
    (not tlon's own `.tlon/`)."""
    result = home.git("status", "--porcelain", "--ignored", "--", str(home_agents()[name]),
                      f":(exclude){home_agents()[name] / paths.OWN}", cwd=paths.home())
    return [line[3:] for line in result.stdout.splitlines()] if result else []


def delete(name: str, force: bool = False) -> str:
    """Delete a home agent's folder and commit that; returns the commit id. Its history stays
    in git, so the commit can be reverted."""
    folder = home_agents().get(name)
    if folder is None:
        raise AgentError(f"{name} isn't in {paths.agents_dir()}")
    loose = uncommitted(name)
    if loose and not force:
        shown = ", ".join(loose[:5]) + (f" and {len(loose) - 5} more" if len(loose) > 5 else "")
        raise AgentError(f"{name} has files git doesn't have ({shown}); commit them first, "
                         "or pass --force to delete them too")
    root = paths.home()
    home.git("rm", "-r", "-q", "--", str(folder), cwd=root)
    shutil.rmtree(folder, ignore_errors=True)
    home.commit(f"{name}: remove agent", str(folder), stage=False)
    result = home.git("rev-parse", "--short", "HEAD", cwd=root)
    return result.stdout.strip() if result else ""


def remove(name: str) -> None:
    """Unregister an external agent; its folder is untouched."""
    entries = external()
    if name not in entries:
        raise AgentError(f"unknown agent {name!r}")
    del entries[name]
    save_external(entries, f"config: remove {name}")


def get(name: str) -> manifest.Agent:
    agents = load()
    if name not in agents:
        known = ", ".join(sorted(agents)) or "none yet"
        raise AgentError(f"unknown agent {name!r} ({known}); create one with `tlon new` "
                         "or register a folder with `tlon add`")
    agent = manifest.load(agents[name])
    if agent.name != name:
        raise AgentError(f"{agents[name]}/agent.toml is named {agent.name!r}, but its folder is "
                         f"{name!r}; make them match")
    return agent
