"""Generate, install and remove the launchd jobs that run agents on a schedule (macOS)."""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from tlon import AgentError, paths, schedule
from tlon.manifest import Agent

PREFIX = "com.alejandro.tlon."
# Fields that decide what a job does; other fields (PATH, log paths) may differ harmlessly.
DEFINING = ("ProgramArguments", "WorkingDirectory", "StartCalendarInterval")


def directory() -> Path:
    return Path(os.environ.get("TLON_LAUNCH_AGENTS_DIR") or Path.home() / "Library/LaunchAgents")


def label(agent: str, job: str) -> str:
    return f"{PREFIX}{agent}.{job}"


def plist_path(agent: str, job: str) -> Path:
    return directory() / f"{label(agent, job)}.plist"


def job_log(agent: str, job: str, stream: str) -> Path:
    return paths.logs_dir() / agent / f"{job}.{stream}.log"


def durable_path() -> str:
    """The current PATH with symlinks resolved (e.g. per-shell fnm dirs) and missing dirs dropped,
    so tools found now are still found when launchd runs the job."""
    seen: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        real = os.path.realpath(entry) if entry else ""
        if real and os.path.isdir(real) and real not in seen:
            seen.append(real)
    for fallback in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if fallback not in seen:
            seen.append(fallback)
    return os.pathsep.join(seen)


def executable() -> str:
    exe = shutil.which("tlon")
    if not exe:
        raise AgentError("`tlon` isn't on PATH; install it with `uv tool install`")
    return exe


def plist(agent: Agent, job: str, exe: str, path_env: str) -> dict:
    spec = agent.jobs[job]
    return {
        "Label": label(agent.name, job),
        # The prompt and retries are read from agent.toml when it runs; `--scheduled` lets a
        # paused job skip the run.
        "ProgramArguments": [exe, "run", agent.name, "--job", job, "--scheduled"],
        "WorkingDirectory": str(agent.path),
        "StartCalendarInterval": schedule.parse(spec["schedule"]).launchd(),
        "EnvironmentVariables": {"PATH": path_env},
        "StandardOutPath": str(job_log(agent.name, job, "out")),
        "StandardErrorPath": str(job_log(agent.name, job, "err")),
        "ProcessType": "Background",
    }


def read(path: Path) -> dict | None:
    try:
        return plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return None


def same_job(existing: dict | None, wanted: dict) -> bool:
    """True if the installed job does what the manifest says. Which `tlon` it runs doesn't
    matter (an installed one or a dev checkout's), as long as that file still exists."""
    if existing is None:
        return False
    args, want = existing.get("ProgramArguments") or [], wanted.get("ProgramArguments") or []
    if not args or not Path(args[0]).exists() or args[1:] != want[1:]:
        return False
    return all(existing.get(k) == wanted.get(k) for k in DEFINING if k != "ProgramArguments")


def install(agent: Agent, job: str, exe: str, path_env: str, dry_run: bool = False) -> str | None:
    """Write the job's plist and load it: `add` or `update`, or None if it was up to date."""
    path = plist_path(agent.name, job)
    data = plistlib.dumps(plist(agent, job, exe, path_env))
    if path.exists() and path.read_bytes() == data:
        return None
    change = "update" if path.exists() else "add"
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        job_log(agent.name, job, "out").parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        load(path)
    return change


def reinstall(agent: Agent, job: str) -> bool:
    """Update an installed job after its agent.toml changed, keeping the `tlon` and PATH that
    `tlon schedule` gave it. A job that isn't installed is left alone. True if it changed."""
    path = plist_path(agent.name, job)
    existing = read(path) if path.exists() else None
    if existing is None:
        return False
    args = existing.get("ProgramArguments") or []
    exe = args[0] if args and Path(args[0]).exists() else executable()
    path_env = (existing.get("EnvironmentVariables") or {}).get("PATH") or durable_path()
    return install(agent, job, exe, path_env) is not None


def installed() -> list[Path]:
    return sorted(directory().glob(f"{PREFIX}*.plist"))


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def load(path: Path) -> None:
    _launchctl("bootout", _domain(), str(path))  # fine if it wasn't loaded
    result = _launchctl("bootstrap", _domain(), str(path))
    if result.returncode:
        raise AgentError(f"launchctl couldn't load {path.name}: {result.stderr.strip()}")


def unload(path: Path) -> None:
    _launchctl("bootout", _domain(), str(path))


def require_macos() -> None:
    if sys.platform != "darwin" and not os.environ.get("TLON_LAUNCH_AGENTS_DIR"):
        raise AgentError("scheduling uses launchd, so it only works on macOS for now")
