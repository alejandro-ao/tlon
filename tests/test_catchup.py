"""Scheduled runs that catch up after the machine was off (`catchup`), on a fixed clock.

2026-12-01 is a Tuesday. A daily 07:00 job installed then runs at most once per start, for
its latest time only."""

import json
import os
from datetime import UTC, datetime

import pytest

from tests.test_cli import fake_tau, make_agent
from tlon import catchup, cli, jobs, launchd, registry, runs, server, status, systemd

DAILY = 'name = "demo"\n[jobs.dream]\nschedule = "daily 07:00"\nprompt = "Dream."\n'


@pytest.fixture
def demo(tmp_path, monkeypatch, clock):
    """A daily 07:00 job installed with `tlon schedule` on Tue 1 Dec at 10:00, and a fake
    tau that records each run's argv."""
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a", DAILY))
    assert cli.main(["schedule"]) == 0
    return registry.get("demo")


def fire(capsys) -> str:
    """The scheduler starts the job; what it printed to stderr."""
    capsys.readouterr()
    assert cli.main(["run", "demo", "--job", "dream", "--scheduled"]) == 0
    return capsys.readouterr().err


def test_missed_for_four_days_runs_once(demo, clock, capsys):
    clock.set(2026, 12, 5, 9, 30)  # off since Tue evening; logs in on Sat
    err = fire(capsys)
    assert "missed Sat 05 Dec 07:00; running it now to catch up" in err
    assert len(runs.history()) == 1
    clock.set(2026, 12, 5, 9, 31)  # launchd starts it again (a wake, a second login)
    assert "already ran since its last time (Sat 05 Dec 07:00)" in fire(capsys)
    assert len(runs.history()) == 1


def test_runs_at_its_time(demo, clock, capsys):
    clock.set(2026, 12, 2, 7, 0, 3)
    err = fire(capsys)
    assert "catch up" not in err and "skipped" not in err
    assert len(runs.history()) == 1
    clock.set(2026, 12, 2, 7, 1)
    assert "already ran" in fire(capsys)  # a second start right after
    clock.set(2026, 12, 3, 7, 0)
    fire(capsys)
    assert len(runs.history()) == 2
    run = runs.history()[-1]
    assert run["trigger"] == "schedule" and run["scheduled_for"] == _utc(2026, 12, 3, 7, 0)


def test_a_few_minutes_late_is_on_time(demo, clock, capsys):
    clock.set(2026, 12, 2, 7, 4)
    assert "catch up" not in fire(capsys)
    assert len(runs.history()) == 1


def test_installing_or_editing_never_fires_for_earlier_times(demo, clock, capsys):
    # Installed at 10:00 on Tue: loading it starts it, and its 07:00 doesn't count.
    clock.set(2026, 12, 1, 10, 0, 1)
    err = fire(capsys)
    assert "dream's last time (Tue 01 Dec 07:00) was before it was installed" in err
    assert "next: Wed 02 Dec 07:00" in err
    assert runs.history() == []

    clock.set(2026, 12, 2, 12, 0)  # missed Wed 07:00, then the schedule moves to 08:00
    jobs.edit(demo, "dream", {"schedule": "daily 08:00"})
    assert "was before it was installed, changed or unpaused" in fire(capsys)
    assert runs.history() == []

    clock.set(2026, 12, 3, 8, 0)
    fire(capsys)
    assert len(runs.history()) == 1


def test_follows_the_installed_schedule(demo, clock, capsys, tmp_path):
    # agent.toml says 09:00 by hand, but launchd still starts it at 07:00 until rescheduled.
    (tmp_path / "a" / "agent.toml").write_text(DAILY.replace("07:00", "09:00"))
    clock.set(2026, 12, 2, 7, 0)
    assert "catch up" not in fire(capsys)
    assert runs.history()[-1]["job"] == "dream"


def test_skips_a_catch_up_when_the_next_time_is_near(demo, clock, capsys):
    clock.set(2026, 12, 3, 6, 15)  # missed Wed 07:00; Thu 07:00 is 45 minutes away
    err = fire(capsys)
    assert "missed Wed 02 Dec 07:00, but its next time (Thu 03 Dec 07:00) is less than 60 " \
        "minutes away, so this catch-up was skipped" in err
    assert runs.history() == []
    clock.set(2026, 12, 3, 7, 0)  # at its normal time it runs: the rule is only for late ones
    fire(capsys)
    assert len(runs.history()) == 1


def test_paused_jobs_skip_and_dont_catch_up_after(demo, clock, capsys):
    jobs.set_paused(demo, ["dream"], True)
    clock.set(2026, 12, 2, 9, 0)
    assert "dream is paused, so this scheduled run was skipped" in fire(capsys)
    jobs.set_paused(demo, ["dream"], False)
    clock.set(2026, 12, 2, 10, 0)  # a login after unpausing: Wed 07:00 was paused, not missed
    assert "before it was installed, changed or unpaused" in fire(capsys)
    assert runs.history() == []
    clock.set(2026, 12, 4, 9, 0)  # off on Thu; Fri's time was missed and runs once
    assert "running it now to catch up" in fire(capsys)
    assert len(runs.history()) == 1


def test_a_failed_run_isnt_run_again(demo, clock, capsys):
    clock.set(2026, 12, 2, 7, 0)
    runs.start("failed", agent="demo", harness="tau", session_id="failed", mode="run",
               job="dream")
    runs.end("failed", 1)  # its retries failed too
    clock.set(2026, 12, 2, 9, 0)
    assert "already ran since its last time (Wed 02 Dec 07:00): run failed" in fire(capsys)
    assert len(runs.history()) == 1


def test_a_manual_run_counts(demo, clock, capsys):
    clock.set(2026, 12, 2, 8, 0)
    assert cli.main(["run", "demo", "--job", "dream"]) == 0
    clock.set(2026, 12, 2, 9, 0)
    assert "already ran" in fire(capsys)
    assert len(runs.history()) == 1


@pytest.mark.parametrize("spec, now, expected", [
    ("mon,thu 18:00", (2026, 12, 5, 10, 0), "missed Thu 03 Dec 18:00"),  # on Sat
    ("weekdays 07:00", (2026, 12, 7, 6, 30), None),  # Mon 06:30: Fri's is late, Mon's near
    ("weekdays 07:00", (2026, 12, 6, 12, 0), "missed Fri 04 Dec 07:00"),  # on Sun
    ("weekends 10:00", (2026, 12, 3, 9, 0), "before it was installed"),  # Sun 29 Nov's
])
def test_weekday_schedules(tmp_path, monkeypatch, clock, capsys, spec, now, expected):
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a", DAILY.replace("daily 07:00", spec)))
    assert cli.main(["schedule"]) == 0
    clock.set(*now)
    err = fire(capsys)
    if expected is None:
        assert "less than 60 minutes away" in err
    else:
        assert expected in err
    assert len(runs.history()) == (1 if expected and "missed" in expected else 0)


def test_two_starts_at_once_run_once(demo, clock):
    clock.set(2026, 12, 2, 9, 0)
    first = catchup.check(demo, "dream")
    second = catchup.check(demo, "dream")  # before the first has recorded its start
    assert first.run and first.late and not second.run
    assert "already started for Wed 02 Dec 07:00" in second.message
    # A dry run claims nothing.
    clock.set(2026, 12, 3, 9, 0)
    assert catchup.check(demo, "dream", claim=False).run
    assert catchup.check(demo, "dream").run


def test_a_job_installed_by_an_older_tlon_counts_from_its_plist(demo, clock, capsys):
    catchup.file().unlink()  # no stamps: installed before tlon kept them
    plist = launchd.plist_path("demo", "dream")
    clock.set(2026, 12, 2, 9, 0)
    os.utime(plist, (clock.now.timestamp(),) * 2)  # written Wed 09:00
    assert "before it was installed" in fire(capsys)
    os.utime(plist, (datetime(2026, 11, 1).timestamp(),) * 2)
    assert "running it now to catch up" in fire(capsys)
    assert len(runs.history()) == 1


def test_stamps(demo, clock):
    data = json.loads(catchup.file().read_text())
    assert data == {"demo": {"dream": {"schedule": "daily 07:00",
                                       "since": "2026-12-01T10:00:00" + _offset(clock)}}}
    catchup.file().write_text("not json")  # unreadable: as if there were no stamps
    os.utime(launchd.plist_path("demo", "dream"), (datetime(2026, 11, 1).timestamp(),) * 2)
    clock.set(2026, 12, 2, 9, 0)
    assert catchup.check(demo, "dream").run


def _offset(clock) -> str:
    return clock.now.isoformat()[len("2026-12-01T10:00:00"):]


def test_systemd_restarts_never_fire_a_run(tmp_path, monkeypatch, clock, capsys):
    """On Linux the same check runs. `Persistent=true` makes a timer restart start the job
    when it thinks a time was missed; the install stamp turns that into a skip."""
    monkeypatch.delenv("TLON_LAUNCH_AGENTS_DIR")
    monkeypatch.setenv("TLON_SYSTEMD_DIR", str(tmp_path / "systemd"))
    calls = []

    def fake(*args):
        calls.append(args)
        return systemd.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(systemd, "_systemctl", fake)
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a", DAILY))
    clock.set(2026, 12, 2, 12, 0)
    assert cli.main(["schedule"]) == 0
    assert ("restart", "tlon.demo.dream.timer") in calls
    assert "before it was installed" in fire(capsys)  # Wed 07:00 came before the install

    clock.set(2026, 12, 3, 9, 0)  # ran at 07:00, then the schedule changes: restarted again
    runs.start("ran", agent="demo", harness="tau", session_id="ran", mode="run", job="dream")
    calls.clear()
    jobs.edit(registry.get("demo"), "dream", {"schedule": "daily 08:30"})
    assert ("restart", "tlon.demo.dream.timer") in calls
    assert "before it was installed, changed or unpaused" in fire(capsys)

    clock.set(2026, 12, 6, 10, 0)  # off since Thu; at boot the timer starts it once
    assert "missed Sun 06 Dec 08:30; running it now to catch up" in fire(capsys)
    assert "already ran" in fire(capsys)
    assert len(runs.history()) == 2


def _utc(*args) -> str:
    return datetime(*args).astimezone().astimezone(UTC).isoformat(timespec="seconds")


def test_catch_ups_are_recorded_and_shown(demo, clock, capsys):
    clock.set(2026, 12, 5, 9, 30)
    fire(capsys)
    run = runs.find("last")
    assert run["trigger"] == "catch-up" and run["scheduled_for"] == _utc(2026, 12, 5, 7, 0)
    summary = status.run_summary(run, clock.now)
    assert summary["trigger"] == "catch-up"
    assert summary["scheduled_for"] == _utc(2026, 12, 5, 7, 0)
    assert server.agent_runs("demo")[0]["trigger"] == "catch-up"
    assert server.run_detail(run["run_id"])["scheduled_for"] == _utc(2026, 12, 5, 7, 0)
    assert status.collect("demo", clock.now)["agents"][0]["jobs"][0]["last_run"]["trigger"] \
        == "catch-up"

    assert cli.main(["jobs"]) == 0
    assert f"{run['run_id'][:8]} 2026-12-05 09:30 (catch-up for 2026-12-05 07:00)" \
        in capsys.readouterr().out
    assert cli.main(["runs"]) == 0
    assert "dream (catch-up)" in capsys.readouterr().out
    assert "dream (catch-up) ok" in status.overview(status.collect(None, clock.now))

    # A run you start yourself has no trigger.
    assert cli.main(["run", "demo", "--job", "dream"]) == 0
    assert status.run_summary(runs.find("last"), clock.now)["trigger"] is None
