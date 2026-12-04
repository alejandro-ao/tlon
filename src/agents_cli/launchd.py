"""Generate, install and remove the launchd jobs that run agents on a schedule (macOS)."""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from agents_cli import AgentError, paths, schedule
from agents_cli.manifest import Agent

PREFIX = "com.alejandro.agents."
# Fields that decide what a job does; other fields (PATH, log paths) may differ harmlessly.
DEFINING = ("ProgramArguments", "WorkingDirectory", "StartCalendarInterval")


def directory() -> Path:
    return Path(os.environ.get("AGENTS_LAUNCH_AGENTS_DIR") or Path.home() / "Library/LaunchAgents")


def label(agent: str, job: str) -> str:
    return f"{PREFIX}{agent}.{job}"


def plist_path(agent: str, job: str) -> Path:
    return directory() / f"{label(agent, job)}.plist"


def job_log(agent: str, job: str, stream: str) -> Path:
    return paths.state_dir() / "logs" / agent / f"{job}.{stream}.log"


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
    exe = shutil.which("agents")
    if not exe:
        raise AgentError("`agents` isn't on PATH; install it with `uv tool install`")
    return exe


def plist(agent: Agent, job: str, exe: str, path_env: str) -> dict:
    spec = agent.jobs[job]
    return {
        "Label": label(agent.name, job),
        "ProgramArguments": [exe, "run", agent.name, "--job", job, "-p", spec["prompt"]],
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
    return existing is not None and all(existing.get(k) == wanted.get(k) for k in DEFINING)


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
    if sys.platform != "darwin" and not os.environ.get("AGENTS_LAUNCH_AGENTS_DIR"):
        raise AgentError("scheduling uses launchd, so it only works on macOS for now")
