"""Which scheduler runs jobs on this machine: launchd on macOS (`launchd`), systemd user
timers on Linux (`systemd`). Both modules offer the same functions; callers ask `backend()`
for the one to use instead of checking the platform themselves."""

import os
import sys
from types import ModuleType

from tlon import AgentError, launchd

UNSUPPORTED = "scheduled jobs need launchd, so they only work on macOS for now"


def backend() -> ModuleType | None:
    """The scheduler for this machine; None where tlon has none. `TLON_LAUNCH_AGENTS_DIR`
    picks launchd on any system (tests use it)."""
    if os.environ.get("TLON_LAUNCH_AGENTS_DIR") or sys.platform == "darwin":
        return launchd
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


def reinstall(agent, job: str) -> bool:
    found = backend()
    return found.reinstall(agent, job) if found else False
