"""Create the home folder."""

import re
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path

from tlon import paths

GITIGNORE = """\
# Written by tlon: machine-local run history, titles, active and read chats, backups and logs.
runs.jsonl
paused.json
titles.json
active.json
read.json
backups.json
logs/
.cache/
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


NO_MISSION = "Not defined yet."  # MISSION.md's text until the agent has a mission


def has_mission(folder: Path) -> bool | None:
    """False while the agent's MISSION.md says nothing but what `tlon new` writes without a
    mission (its heading, `NO_MISSION`, comments); None if there's none to read."""
    try:
        text = (folder / "MISSION.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()
    return text.removeprefix("# Mission").strip() not in ("", NO_MISSION)


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess | None:
    """Run git; None if git isn't installed."""
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError:
        return None


LOCK_WAIT = 10.0  # seconds a commit waits, in all, for another git process's index.lock
LOCK_POLL = 0.1


def _locked_out(result: subprocess.CompletedProcess | None) -> bool:
    """git failed because another process holds the index (an agent committing)."""
    return bool(result and result.returncode != 0 and "index.lock" in result.stderr)


def _waiting(*args: str, cwd: Path, until: float) -> subprocess.CompletedProcess | None:
    """Run git; while another process holds index.lock, wait and try again until `until`.
    The lock is never deleted: it's someone else's."""
    while True:
        result = git(*args, cwd=cwd)
        if not _locked_out(result) or time.monotonic() >= until:
            return result
        time.sleep(LOCK_POLL)


def commit(message: str, *pathspecs: str, stage: bool = True, root: Path | None = None,
           and_push: bool = True) -> bool:
    """Commit only these paths of the home repository (or the repository at `root`), then
    push (unless `and_push` is false). Agents commit to it too: if one holds index.lock, wait
    for it (up to LOCK_WAIT seconds). False if nothing was committed."""
    root = root or paths.home()
    until = time.monotonic() + LOCK_WAIT
    if stage:
        _waiting("add", "-A", "--", *pathspecs, cwd=root, until=until)
    result = _waiting("commit", "-q", "-m", message, "--", *pathspecs, cwd=root, until=until)
    if not result or result.returncode != 0:
        return False
    if and_push:
        push(root)
    return True


def push(root: Path | None = None) -> None:
    """Push the home repository (or the one at `root`) if its branch tracks a remote. Agents
    commit to it too, so a rejected push is rebased once and retried. Failures only warn: the
    commit is safe."""
    root = root or paths.home()
    upstream = git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=root)
    if not upstream or upstream.returncode != 0:
        return
    result = git("push", "-q", cwd=root)
    if result.returncode != 0:
        if git("pull", "-q", "--rebase", "--autostash", cwd=root).returncode != 0:
            git("rebase", "--abort", cwd=root)
        result = git("push", "-q", cwd=root)
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        print(f"tlon: committed, but couldn't push {root} ({reason}); push it yourself",
              file=sys.stderr)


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
    ignore = root / ".gitignore"
    missing = [line for line in GITIGNORE.splitlines()[1:]
               if line not in ignore.read_text(encoding="utf-8").splitlines()]
    if missing and (root / ".git").exists():
        with ignore.open("a", encoding="utf-8") as out:
            out.write("".join(f"{line}\n" for line in missing))
        commit("Ignore files tlon writes", ".gitignore")
    if not (root / ".git").exists() and git("init", "-q", cwd=root):
        git("add", "-A", cwd=root)
        git("commit", "-q", "-m", "Create tlon home", cwd=root)
    if created:
        print(f"tlon: created your tlon home at {root}", file=sys.stderr)
    return root

