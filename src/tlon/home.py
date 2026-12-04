"""Create the home folder."""

import subprocess
import sys
from importlib import resources
from pathlib import Path

from tlon import paths

GITIGNORE = """\
# Written by tlon: machine-local run history and logs.
runs.jsonl
logs/
.DS_Store
"""

CONFIG = """\
# Settings for tlon. Edit freely: `tlon add` and `tlon remove` only
# rewrite the [agents] table at the end.

[defaults]
harness = "tau"

# The model new agents use, per harness ("provider/model" for Tau).
[defaults.models]
# tau = "openai-codex/gpt-6.2-sol"

# Agents whose folders live outside agents/, by name.
[agents]
"""


def template(name: str) -> str:
    return resources.files("tlon").joinpath("templates", name).read_text(encoding="utf-8")


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess | None:
    """Run git; None if git isn't installed."""
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError:
        return None


def is_repo(path: Path) -> bool:
    result = git("rev-parse", "--show-toplevel", cwd=path)
    return bool(result and result.returncode == 0
                and Path(result.stdout.strip()).resolve() == path.resolve())


def ensure() -> Path:
    """Create any missing part of the home folder."""
    root = paths.home()
    created = not root.exists()
    paths.agents_dir().mkdir(parents=True, exist_ok=True)
    files = {
        root / ".gitignore": GITIGNORE,
        paths.config_file(): CONFIG,
        paths.user_file(): template("USER.md"),
        paths.shared_skills() / "dreaming" / "SKILL.md": template("skills/dreaming/SKILL.md"),
    }
    for file, text in files.items():
        if not file.exists():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
    if not (root / ".git").exists() and git("init", "-q", cwd=root):
        git("add", "-A", cwd=root)
        git("commit", "-q", "-m", "Create tlon home", cwd=root)
    if created:
        print(f"tlon: created your tlon home at {root}", file=sys.stderr)
    return root

