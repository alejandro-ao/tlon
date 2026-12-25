"""`tlon service`: tlon serve as a systemd user service, or a launchd LaunchAgent. systemctl
and launchctl are fakes that keep its state; nothing is started for real."""

import json
import plistlib

import pytest

from tlon import cli, launchd, paths, service, systemd


class FakeSystemd:
    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.active = False
        self.enabled = False
        self.starts = 0
        self.broken = False  # tlon serve exits at once

    def __call__(self, *args):
        self.calls.append(args)
        verb = args[0]
        out, code = "", 0
        if verb in ("start", "restart") and not self.broken:
            self.active, self.starts = True, self.starts + 1
            info = paths.cache_dir() / "serve.json"
            info.parent.mkdir(parents=True, exist_ok=True)
            info.write_text(json.dumps({"url": "http://127.0.0.1:7777/api/v1", "token": "t",
                                        "api": "v1", "pid": 4242}))
        elif verb == "stop" or (verb == "disable" and "--now" in args):
            self.active = False
        if verb == "enable":
            self.enabled = True
        elif verb == "disable":
            self.enabled = False
        elif verb == "is-active":
            out = "active" if self.active else ("failed" if self.broken else "inactive")
            code = 0 if self.active else 3
        elif verb == "is-enabled":
            out = "enabled" if self.enabled else "disabled"
        elif verb == "show":
            out = "4242" if self.active else "0"
        return systemd.subprocess.CompletedProcess(args, code, out + "\n", "")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setenv("TLON_SYSTEMD_DIR", str(tmp_path / "systemd"))
    fake = FakeSystemd()
    monkeypatch.setattr(systemd, "_systemctl", fake)
    monkeypatch.setattr(service, "login_path", lambda: "/opt/harness/bin")
    return fake


def run(capsys, *args) -> tuple[int, dict]:
    code = cli.main(["service", *args, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_install_is_idempotent(fake, capsys, tmp_path):
    code, data = run(capsys, "install")
    assert code == 0
    assert data["changed"] == "installed" and data["running"] and data["enabled"]
    assert data["url"] == "http://127.0.0.1:7777/api/v1" and data["pid"] == 4242
    assert data["port"] == 7777 and "token" not in json.dumps(data["url"])
    text = service.unit_file().read_text()
    assert '"serve" "--port" "7777"' in text and "KillMode=process" in text
    assert "WantedBy=default.target" in text
    assert ("enable", service.UNIT) in fake.calls and fake.starts == 1

    code, data = run(capsys, "install")
    assert code == 0 and data["changed"] is None and data["running"]
    assert fake.starts == 1  # already running: not restarted

    code, data = run(capsys, "install", "--port", "8800")
    assert data["changed"] == "updated" and data["port"] == 8800
    assert ("restart", service.UNIT) in fake.calls


def test_path_includes_login_shell(fake, tmp_path, monkeypatch):
    tools = tmp_path / "harness-bin"
    tools.mkdir()
    monkeypatch.setattr(service, "login_path", lambda: str(tools))
    service.install()
    line = next(x for x in service.unit_file().read_text().splitlines() if "PATH=" in x)
    assert line.startswith(f'Environment="PATH={tools.resolve()}:')


def test_the_service_finds_the_same_data_folder(fake, monkeypatch):
    """Else `tlon remote off` would write one folder and the service read another."""
    monkeypatch.setenv("XDG_DATA_HOME", "/data")
    assert 'Environment="XDG_DATA_HOME=/data"' in service.unit("tlon", 7777, "/bin")
    assert launchd.serve_plist("tlon", 7777, "/bin")["EnvironmentVariables"][
        "XDG_DATA_HOME"] == "/data"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert "XDG_DATA_HOME" not in service.unit("tlon", 7777, "/bin")


def test_stop_start_status_uninstall(fake, capsys):
    code, data = run(capsys, "status")
    assert code == 0 and not data["installed"] and data["state"] == "not installed"
    code, data = run(capsys, "start")
    assert code == 1 and "tlon service install" in data["error"]
    run(capsys, "install")
    code, data = run(capsys, "stop")
    assert code == 0 and not data["running"] and data["url"] is None
    code, data = run(capsys, "start")
    assert code == 0 and data["running"]
    code, data = run(capsys, "uninstall")
    assert code == 0 and data["changed"] == "removed" and not data["installed"]
    assert not service.unit_file().exists()
    code, data = run(capsys, "uninstall")
    assert code == 0 and data["changed"] is None


def test_failed_start_says_where_to_look(fake, capsys):
    fake.broken = True
    code, data = run(capsys, "install")
    assert code == 1 and not data["running"]
    assert any("journalctl --user -u tlon-serve" in w for w in data["warnings"])


def test_human_output(fake, capsys):
    assert cli.main(["service", "install"]) == 0
    out = capsys.readouterr().out
    assert "tlon serve: active (installed and started)" in out
    assert "url: http://127.0.0.1:7777/api/v1" in out


def test_refuses_elsewhere(monkeypatch, capsys):
    monkeypatch.delenv("TLON_SYSTEMD_DIR", raising=False)
    monkeypatch.setattr(service.sys, "platform", "win32")
    code, data = run(capsys, "status")
    assert code == 1 and "systemd on Linux" in data["error"]


# macOS


class FakeLaunchd:
    """launchctl, for the one job; `print` answers in its words."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.pid = 4000
        self.loaded = self.off = self.broken = False
        self.ending = 0  # looks at the job after bootout before it's gone

    def __call__(self, *args):
        self.calls.append(args)
        out, code = "", 0
        match args[0]:
            case "bootstrap" if self.loaded:
                code = 5
            case "bootstrap":
                self.loaded, self.pid = True, self.pid + 1
                if not self.broken:
                    info = paths.cache_dir() / "serve.json"
                    info.write_text(json.dumps({"url": "http://127.0.0.1:7777/api/v1",
                                                "token": "t", "api": "v1", "pid": self.pid}))
            case "bootout":
                self.ending = 2 if self.loaded else 0
                self.loaded = self.loaded and self.ending > 0
            case "enable":
                self.off = False
            case "print-disabled":
                out = f'\t"{launchd.SERVE_LABEL}" => {"disabled" if self.off else "enabled"}\n'
            case "print" if self.ending:
                self.ending -= 1
                self.loaded = self.ending > 0
                code = 0 if self.loaded else 113
            case "print" if not self.loaded:
                code = 113
            case "print" if self.broken:
                out = "\tstate = spawn scheduled\n\tlast exit code = 1\n"
            case "print":
                out = f"\tstate = running\n\tpid = {self.pid}\n\tlast exit code = (never exited)\n"
        return launchd.subprocess.CompletedProcess(args, code, out, "")

    def count(self, verb: str) -> int:
        return sum(c[0] == verb for c in self.calls)


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.delenv("TLON_SYSTEMD_DIR", raising=False)
    monkeypatch.setattr(service.sys, "platform", "darwin")
    fake = FakeLaunchd()
    monkeypatch.setattr(launchd, "_launchctl", fake)
    monkeypatch.setattr(service, "login_path", lambda: "/usr/bin")
    paths.cache_dir().mkdir(parents=True, exist_ok=True)
    return fake


def test_mac_install_is_idempotent(mac, capsys, tmp_path):
    code, data = run(capsys, "install")
    file = tmp_path / "LaunchAgents" / "com.alejandro.tlon-serve.plist"
    assert code == 0 and data == {
        "unit": "com.alejandro.tlon-serve", "file": str(file), "installed": True,
        "enabled": True, "running": True, "state": "active", "changed": "installed",
        "port": 7777, "pid": 4001, "url": "http://127.0.0.1:7777/api/v1",
        "serve_json": str(paths.cache_dir() / "serve.json"), "linger": None, "warnings": []}
    plist = plistlib.loads(file.read_bytes())
    assert plist["ProgramArguments"][1:] == ["serve", "--port", "7777"]
    assert plist["RunAtLoad"] and plist["KeepAlive"] == {"SuccessfulExit": False}
    assert plist["AbandonProcessGroup"] is True
    assert plist["StandardOutPath"] == "/dev/null"  # its first line has the token
    assert plist["EnvironmentVariables"]["TLON_HOME"] == str(paths.home())
    assert launchd.installed() == []  # not an agent's job: `tlon schedule` leaves it alone

    code, data = run(capsys, "install")
    assert code == 0 and data["changed"] is None and mac.count("bootstrap") == 1
    code, data = run(capsys, "install", "--port", "8800")
    assert data["changed"] == "updated" and data["port"] == 8800 and data["pid"] == 4002


def test_mac_stop_start_restart_uninstall(mac, capsys):
    code, data = run(capsys, "status")
    assert code == 0 and not data["installed"] and data["state"] == "not installed"
    assert run(capsys, "start")[0] == 1
    run(capsys, "install")
    code, data = run(capsys, "stop")
    assert code == 0 and data["state"] == "inactive" and data["url"] is None
    code, data = run(capsys, "start")
    assert code == 0 and data["running"]
    code, data = run(capsys, "restart")
    assert code == 0 and data["running"] and mac.count("bootstrap") == 3
    mac.off = True
    assert run(capsys, "status")[1]["enabled"] is False
    code, data = run(capsys, "uninstall")
    assert code == 0 and data["changed"] == "removed" and not service.unit_file().exists()
    assert not mac.loaded
    assert run(capsys, "uninstall")[1]["changed"] is None


def test_mac_failed_start_says_where_to_look(mac, capsys):
    mac.broken = True
    code, data = run(capsys, "install")
    assert code == 1 and not data["running"] and data["state"] == "failed"
    assert "serve.err.log" in data["warnings"][0]
