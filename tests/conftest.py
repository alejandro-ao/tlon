import pytest

from agents_cli import home, launchd


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A fresh agents home, old XDG locations and LaunchAgents folder per test; launchctl
    calls are recorded instead of run. Returns that list of calls."""
    monkeypatch.setenv("AGENTS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("AGENTS_LAUNCH_AGENTS_DIR", str(tmp_path / "LaunchAgents"))
    for var, value in {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
                       "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
                       "GIT_CONFIG_GLOBAL": "/dev/null"}.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setattr(launchd, "executable", lambda: "/opt/bin/agents")
    calls: list[tuple[str, ...]] = []

    def fake_launchctl(*args):
        calls.append(args)
        return launchd.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    home.ensure()
    return calls
