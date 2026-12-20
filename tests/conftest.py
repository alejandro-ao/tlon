from datetime import UTC, datetime

import pytest

from tlon import catchup, chat, home, launchd, runs


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A fresh tlon home and LaunchAgents folder per test; launchctl
    calls are recorded instead of run. Yields that list of calls.

    HOME is a temporary folder too, and the harnesses' own folders (TAU_HOME,
    CLAUDE_CONFIG_DIR, PI_CODING_AGENT_DIR) are unset, so they fall under it: no test reads
    or writes the real ~/.tau, ~/.claude, ~/.pi or ~/Downloads. A test may set its own."""
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    for var in ("TAU_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "TLON_SERVE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TLON_IMAGE_HOME", str(user))  # `/image` serves from it, not the real one
    monkeypatch.setenv("TLON_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TLON_LAUNCH_AGENTS_DIR", str(tmp_path / "LaunchAgents"))
    for var, value in {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                       "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
                       "GIT_CONFIG_GLOBAL": "/dev/null"}.items():
        monkeypatch.setenv(var, value)
    exe = tmp_path / "installed" / "tlon"  # an installed `tlon`: jobs point at it, so it must exist
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setattr(launchd, "executable", lambda: str(exe))
    calls: list[tuple[str, ...]] = []

    def fake_launchctl(*args):
        calls.append(args)
        return launchd.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    home.ensure()
    yield calls
    chat.wait_for_names()  # chats waiting for a session's name end while its homes exist


class Clock:
    """A fixed local time; `set` moves it."""

    def __init__(self):
        self.now = datetime(2026, 12, 1, 10, 0).astimezone()

    def set(self, *args) -> datetime:
        self.now = datetime(*args).astimezone()  # a naive local time, read as this zone's
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """A fixed clock for scheduled-run checks (`catchup`) and run records (`runs.now`)."""
    fixed = Clock()
    monkeypatch.setattr(catchup, "_now", lambda: fixed.now)
    monkeypatch.setattr(runs, "now",
                        lambda: fixed.now.astimezone(UTC).isoformat(timespec="seconds"))
    return fixed
