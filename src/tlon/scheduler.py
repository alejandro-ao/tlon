"""Which scheduler runs jobs on this machine: launchd on macOS (`launchd`), systemd user
timers on Linux (`systemd`). Both modules offer the same functions; callers ask `backend()`
for the one to use instead of checking the platform themselves."""

import os
import sys
from types import ModuleType

from tlon import AgentError, launchd, systemd

UNSUPPORTED = "scheduled jobs need launchd (macOS) or systemd (Linux)"


def backend() -> ModuleType | None:
    """The scheduler for this machine; None where tlon has none. `TLON_LAUNCH_AGENTS_DIR`
    or `TLON_SYSTEMD_DIR` pick one on any system (tests use them)."""
    if os.environ.get("TLON_LAUNCH_AGENTS_DIR"):
        return launchd
    if os.environ.get("TLON_SYSTEMD_DIR"):
        return systemd
    if sys.platform == "darwin":
        return launchd
    if sys.platform.startswith("linux"):
        return systemd
    return None


def available() -> bool:
    return backend() is not None


def require() -> ModuleType:
    """The scheduler, checked to work here; AgentError if there's none."""
    found = backend()
    if found is None:
        raise AgentError(UNSUPPORTED)
    found.check()
    return found


def executable() -> str:
    return launchd.executable()


def durable_path() -> str:
    return launchd.durable_path()


def state(agent, job: str, exe: str | None) -> str:
    found = backend()
    return found.state(agent, job, exe) if found else "not scheduled"


def arguments(agent: str, job: str) -> list[str] | None:
    found = backend()
    return found.arguments(agent, job) if found else None


def install_backup(spec: str) -> None:
    """Install (or update) the daily `tlon backup`; AgentError if this machine can't."""
    require().install_backup(spec, executable(), durable_path())


def remove_backup() -> None:
    found = backend()
    if found:
        found.remove_backup()


def backup_installed() -> bool:
    found = backend()
    return bool(found and found.backup_path().exists())


def reinstall(agent, job: str) -> bool:
    found = backend()
    return found.reinstall(agent, job) if found else False
