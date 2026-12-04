"""Where everything lives: one home folder, `~/.custom-agents` unless AGENTS_HOME is set."""

import os
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("AGENTS_HOME") or Path.home() / ".custom-agents").expanduser()


def agents_dir() -> Path:
    return home() / "agents"


def config_file() -> Path:
    return home() / "config.toml"


def user_file() -> Path:
    return home() / "USER.md"


def shared_skills() -> Path:
    return home() / "shared" / "skills"


def runs_file() -> Path:
    return home() / "runs.jsonl"


def logs_dir() -> Path:
    return home() / "logs"


def in_home(path: Path) -> bool:
    """True if `path` is an agent folder directly under the home's agents/ folder."""
    return path.resolve().parent == agents_dir().resolve()
