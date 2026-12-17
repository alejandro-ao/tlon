"""`tlon service`: tlon serve as a systemd user service. systemctl is a fake that keeps the
unit's state; nothing is started for real."""

import json

import pytest

from tlon import cli, paths, service, systemd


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


def test_refuses_off_linux(monkeypatch, capsys):
    monkeypatch.delenv("TLON_SYSTEMD_DIR", raising=False)
    monkeypatch.setattr(service.sys, "platform", "darwin")
    code, data = run(capsys, "status")
    assert code == 1 and "on Linux" in data["error"]
