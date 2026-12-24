"""Scheduled jobs as systemd user timers (Linux). systemctl is never run: `_systemctl` is a
recorder, and the units go to a temporary folder (TLON_SYSTEMD_DIR)."""

import pytest

from tests.test_cli import make_agent
from tlon import cli, jobs, launchd, registry, schedule, scheduler, status, systemd

DREAM = '[jobs.dream]\nschedule = "daily 07:00"\nprompt = "Dream."\n'


@pytest.fixture
def units(tmp_path, monkeypatch):
    """systemd as the scheduler; yields the recorded systemctl calls."""
    monkeypatch.delenv("TLON_LAUNCH_AGENTS_DIR")
    monkeypatch.setenv("TLON_SYSTEMD_DIR", str(tmp_path / "systemd"))
    calls: list[tuple[str, ...]] = []

    def fake(*args):
        calls.append(args)
        return systemd.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(systemd, "_systemctl", fake)
    return calls


def test_calendar():
    assert schedule.parse("daily 07:00").systemd() == "*-*-* 07:00:00"
    assert schedule.parse("sun,mon 18:05").systemd() == "Mon,Sun *-*-* 18:05:00"
    assert schedule.parse("weekdays 9:30").systemd() == "Mon,Tue,Wed,Thu,Fri *-*-* 09:30:00"


def test_backend_by_platform(monkeypatch):
    monkeypatch.delenv("TLON_LAUNCH_AGENTS_DIR")
    monkeypatch.setattr(scheduler.sys, "platform", "linux")
    assert scheduler.backend() is systemd
    monkeypatch.setattr(scheduler.sys, "platform", "darwin")
    assert scheduler.backend() is launchd
    monkeypatch.setattr(scheduler.sys, "platform", "win32")
    assert scheduler.backend() is None
    with pytest.raises(cli.AgentError, match="launchd .macOS. or systemd .Linux."):
        scheduler.require()


def test_schedule_installs_updates_and_removes(tmp_path, units, capsys):
    folder = make_agent(tmp_path / "a b%", 'name = "demo"\n' + DREAM)  # a space and a %
    registry.add(folder)
    assert cli.main(["schedule"]) == 0
    assert "add: demo dream (daily 07:00)" in capsys.readouterr().out
    timer, service = systemd.timer_path("demo", "dream"), systemd.service_path("demo", "dream")
    assert timer.name == "tlon.demo.dream.timer"
    assert "OnCalendar=*-*-* 07:00:00" in timer.read_text()
    assert "Persistent=true" in timer.read_text()
    text = service.read_text()
    assert f"WorkingDirectory={str(folder.resolve()).replace('%', '%%')}" in text
    exe = launchd.executable()
    assert systemd.arguments("demo", "dream") == [
        exe, "run", "demo", "--job", "dream", "--scheduled"]
    assert ("daemon-reload",) in units
    assert ("enable", "tlon.demo.dream.timer") in units
    assert ("restart", "tlon.demo.dream.timer") in units
    agent = registry.get("demo")
    assert status.job_state(agent, "dream", exe) == "scheduled"

    units.clear()
    assert cli.main(["schedule"]) == 0
    assert "nothing to change" in capsys.readouterr().out
    assert units == []

    (folder / "agent.toml").write_text('name = "demo"\n' + DREAM.replace("07:00", "08:00"))
    assert status.job_state(registry.get("demo"), "dream", exe) == "out of date"
    assert cli.main(["schedule"]) == 0
    assert "update: demo dream" in capsys.readouterr().out
    assert "OnCalendar=*-*-* 08:00:00" in timer.read_text()

    (folder / "agent.toml").write_text('name = "demo"\n')
    assert cli.main(["schedule"]) == 0
    assert "remove: tlon.demo.dream" in capsys.readouterr().out
    assert not timer.exists() and not service.exists()
    assert ("disable", "--now", "tlon.demo.dream.timer") in units


def test_job_edit_reinstalls_keeping_path(tmp_path, units, monkeypatch):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    monkeypatch.setenv("PATH", f"/opt/odd$dir:{systemd.os.environ['PATH']}")
    assert cli.main(["schedule"]) == 0
    before = systemd.service_path("demo", "dream").read_text()
    assert "TLON_HOME=" in before
    assert systemd.reinstall(registry.get("demo"), "dream") is False  # nothing changed
    (folder / "agent.toml").write_text('name = "demo"\n' + DREAM.replace("07:00", "09:15"))
    assert scheduler.reinstall(registry.get("demo"), "dream") is True
    assert systemd.service_path("demo", "dream").read_text() == before
    assert "09:15:00" in systemd.timer_path("demo", "dream").read_text()


def test_pause_warning_reads_units(tmp_path, units):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    assert cli.main(["schedule"]) == 0
    assert jobs.pause_warning(registry.get("demo"), ["dream"]) is None


def test_failing_systemctl_says_why(tmp_path, units, monkeypatch):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)

    def refuse(*args):
        return systemd.subprocess.CompletedProcess(args, 1, "", "Failed to connect to bus")

    monkeypatch.setattr(systemd, "_systemctl", refuse)
    with pytest.raises(cli.AgentError, match="Failed to connect to bus"):
        cli.cmd_schedule(cli.argparse.Namespace(dry_run=False), [])


def test_linger_note(monkeypatch):
    monkeypatch.delenv("TLON_SYSTEMD_DIR", raising=False)
    monkeypatch.setattr(systemd, "linger", lambda: False)
    assert "enable-linger" in systemd.note()
    monkeypatch.setattr(systemd, "linger", lambda: True)
    assert systemd.note() is None


def test_the_daily_backup_is_a_timer_of_its_own(tmp_path, units):
    scheduler.install_backup("daily 03:00")
    service = systemd.backup_path().with_suffix(".service").read_text()
    timer = systemd.backup_path().read_text()
    assert " \"backup\" \"--scheduled\"" in service or "backup --scheduled" in service
    assert "OnCalendar=*-*-* 03:00:00" in timer and "Persistent=true" in timer
    assert scheduler.backup_installed()
    assert systemd.installed() == {} or not any(
        "backup" in str(k) for k in systemd.installed())  # not an agent's job
    units.clear()
    scheduler.install_backup("daily 03:00")  # the same: nothing to do
    assert units == []
    scheduler.remove_backup()
    assert not scheduler.backup_installed()
    assert not systemd.backup_path().with_suffix(".service").exists()
