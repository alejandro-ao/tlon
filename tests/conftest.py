import pytest

from tlon import autotitle, home, launchd


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """A fresh tlon home and LaunchAgents folder per test; launchctl
    calls are recorded instead of run. Yields that list of calls."""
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
    autotitle.wait()  # title calls a chat started end while this test's homes still exist
