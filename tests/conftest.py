import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests import fakepg
from tests.pg import cluster, pg  # noqa: F401  (fixtures)
from tlon import active, catchup, chat, connections, home, launchd, postgres, runs

FAKES = Path(__file__).parent / "fakes"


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
    for var in ("TAU_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "TLON_SERVE_TOKEN",
                "XDG_DATA_HOME"):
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
    # Fake `hf` and Keychain, for the processes a test starts too: never the real ones.
    keychain, account = tmp_path / "keychain", tmp_path / "hf"
    keychain.mkdir()
    account.mkdir()
    for name in ("hf", "security"):
        script = exe.parent / name
        script.write_text(f"#!{sys.executable}\n" + (FAKES / f"{name}.py").read_text())
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{exe.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TLON_SECURITY", str(exe.parent / "security"))
    monkeypatch.setenv("FAKE_KEYCHAIN", str(keychain / "items.json"))
    monkeypatch.setenv("FAKE_HF", str(account))
    calls: list[tuple[str, ...]] = []

    def fake_launchctl(*args):
        calls.append(args)
        return launchd.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(launchd, "_launchctl", fake_launchctl)
    connections._STATES.clear()
    active.forget()
    home.ensure()
    yield calls
    chat.wait_for_names()  # chats waiting for a session's name end while its homes exist


@pytest.fixture(scope="session")
def self_signed(tmp_path_factory) -> Path:
    return fakepg.certificate(tmp_path_factory.mktemp("certificate"))


@pytest.fixture
def elsewhere(self_signed, monkeypatch):
    """Starts `FakePostgres` servers, which count as being on another machine, with a
    certificate nobody vouches for."""
    monkeypatch.setattr(postgres, "LOCAL", set())
    started = []

    def start(**options) -> fakepg.FakePostgres:
        started.append(fakepg.FakePostgres(self_signed, **options))
        return started[-1]

    yield start
    for one in started:
        one.close()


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


class FakeHf:
    """The fake `hf`'s account: see tests/fakes/hf.py."""

    def __init__(self, root: Path):
        self.root, self.bucket = root, root / "bucket/you/tlon-backups"

    def set(self, **settings) -> None:
        (self.root / "settings.json").write_text(json.dumps(settings))

    def calls(self, *commands: str) -> list[list[str]]:
        file = self.root / "calls"
        lines = file.read_text().splitlines() if file.exists() else []
        found = [json.loads(line) for line in lines]
        return [c for c in found if not commands or c[1] in commands]

    def forget(self) -> None:
        (self.root / "calls").unlink(missing_ok=True)


@pytest.fixture
def hf(tmp_path):
    return FakeHf(tmp_path / "hf")
