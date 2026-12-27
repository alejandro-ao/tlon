"""Where everything lives: one home folder, `~/.tlon` unless TLON_HOME is set."""

import os
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("TLON_HOME") or Path.home() / ".tlon").expanduser()


OWN = ".tlon"  # tlon's own folder inside an agent's: never the agent's work, never in git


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


def paused_file() -> Path:
    """Jobs whose scheduled runs are skipped, by agent; machine-local like launchd."""
    return home() / "paused.json"


def backups_file() -> Path:
    """Where agents' data is backed up, which agents, and the last results; machine-local."""
    return home() / "backups.json"


def backups_work() -> Path:
    """Copies on their way to or from a backup; each run clears what an earlier one left."""
    return cache_dir() / "backups"


def logs_dir() -> Path:
    return home() / "logs"


def cache_dir() -> Path:
    """Generated files tlon can rebuild, such as Claude Code plugin folders; not in git."""
    return home() / ".cache"


def in_home(path: Path) -> bool:
    """True if `path` is an agent folder directly under the home's agents/ folder."""
    return path.resolve().parent == agents_dir().resolve()
