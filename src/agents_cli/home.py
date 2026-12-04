"""Create the home folder, and move files from the CLI's old XDG locations into it once."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib import resources
from pathlib import Path

from agents_cli import paths

GITIGNORE = """\
# Written by the agents CLI: machine-local run history and logs.
runs.jsonl
logs/
.DS_Store
"""

CONFIG = """\
# Settings for the agents CLI. Edit freely: `agents add` and `agents remove` only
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
    return resources.files("agents_cli").joinpath("templates", name).read_text(encoding="utf-8")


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
    """Create any missing part of the home folder, then move old files in."""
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
        git("commit", "-q", "-m", "Create agents home", cwd=root)
    _migrate()
    if created:
        print(f"agents: created your agents home at {root}", file=sys.stderr)
    return root


def _old_config() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "agents"


def _old_state() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "agents"


def _migrate() -> None:
    from agents_cli import registry

    old_registry = _old_config() / "registry.toml"
    old_state = _old_state()
    if not old_registry.exists() and not old_state.exists():
        return
    if old_registry.exists():
        try:
            entries = tomllib.loads(old_registry.read_text(encoding="utf-8")).get("agents", {})
        except tomllib.TOMLDecodeError:
            entries = {}
        external = registry.external()
        for name, path in entries.items():
            if not paths.in_home(Path(path)):
                external.setdefault(name, Path(path))
        registry.save_external(external, "config: import the old registry")
        old_registry.unlink()
    old_runs = old_state / "runs.jsonl"
    if old_runs.exists():
        _merge_runs(old_runs, old_state / "logs")
        old_runs.unlink()
    if (old_state / "logs").exists():
        for item in (old_state / "logs").rglob("*"):
            if item.is_file() and not item.is_symlink():
                target = paths.logs_dir() / item.relative_to(old_state / "logs")
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.move(item, target)
    for folder in (old_state, _old_config()):
        _remove_empty(folder)
    print(f"agents: moved the registry, run history and logs into {paths.home()}; "
          "run `agents schedule` to update job log paths", file=sys.stderr)


def _merge_runs(old_runs: Path, old_logs: Path) -> None:
    """Append old run events the new history doesn't have, pointing logs at the new folder."""
    new_runs = paths.runs_file()
    have = set()
    if new_runs.exists():
        for line in new_runs.read_text(encoding="utf-8").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            have.add((event.get("run_id"), event.get("event")))
    lines = []
    for line in old_runs.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (event.get("run_id"), event.get("event")) not in have:
            lines.append(line.replace(str(old_logs), str(paths.logs_dir())))
    if lines:
        new_runs.parent.mkdir(parents=True, exist_ok=True)
        with new_runs.open("a", encoding="utf-8") as out:
            out.write("".join(f"{line}\n" for line in lines))


def _remove_empty(folder: Path) -> None:
    """Remove `folder` and its subfolders if they're empty; anything else stays."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            _remove_empty(child)
    try:
        folder.rmdir()
    except OSError:
        pass  # still holds something we didn't put there
