import plistlib
from datetime import datetime

import pytest

from tests.test_cli import make_agent
from tlon import AgentError, cli, jobs, launchd, manifest, registry, runs, schedule

DREAM = '[jobs.dream]\nschedule = "daily 07:00"\nprompt = "Dream."\n'


@pytest.mark.parametrize("text, days, hour, minute", [
    ("daily 07:00", schedule.DAYS, 7, 0),
    ("weekdays 9:30", schedule.DAYS[:5], 9, 30),
    ("Thu,mon 18:05", ("mon", "thu"), 18, 5),
])
def test_parse(text, days, hour, minute):
    assert schedule.parse(text) == schedule.Schedule(days, hour, minute)


@pytest.mark.parametrize("text", ["daily 24:00", "funday 07:00", "7am", "daily", "mon, 07:00"])
def test_parse_rejects(text):
    with pytest.raises(AgentError):
        schedule.parse(text)


def test_launchd_intervals():
    assert schedule.parse("daily 07:00").launchd() == {"Hour": 7, "Minute": 0}
    assert schedule.parse("sun,mon 07:00").launchd() == [
        {"Weekday": 1, "Hour": 7, "Minute": 0}, {"Weekday": 0, "Hour": 7, "Minute": 0}]


def test_next_run():
    friday_8am = datetime(2026, 12, 4, 8, 0)
    assert schedule.parse("daily 07:00").next_run(friday_8am) == datetime(2026, 12, 5, 7, 0)
    assert schedule.parse("daily 09:00").next_run(friday_8am) == datetime(2026, 12, 4, 9, 0)
    assert schedule.parse("weekdays 07:00").next_run(friday_8am) == datetime(2026, 12, 7, 7, 0)
    assert schedule.parse("fri 08:00").next_run(friday_8am) == datetime(2026, 12, 11, 8, 0)


def test_previous_run():
    friday_8am = datetime(2026, 12, 4, 8, 0)
    assert schedule.parse("daily 07:00").previous_run(friday_8am) == datetime(2026, 12, 4, 7, 0)
    assert schedule.parse("daily 09:00").previous_run(friday_8am) == datetime(2026, 12, 3, 9, 0)
    assert schedule.parse("fri 08:00").previous_run(friday_8am) == friday_8am  # at counts
    assert schedule.parse("weekends 07:00").previous_run(friday_8am) \
        == datetime(2026, 11, 29, 7, 0)
    assert schedule.parse("mon,wed 07:00").previous_run(friday_8am) \
        == datetime(2026, 12, 2, 7, 0)
    assert schedule.parse("fri 09:00").previous_run(friday_8am) == datetime(2026, 11, 27, 9, 0)


def test_manifest_rejects_bad_schedule(tmp_path):
    body = 'name = "x"\n[jobs.dream]\nschedule = "nightly"\nprompt = "Dream."\n'
    with pytest.raises(AgentError, match="jobs.dream: invalid schedule"):
        manifest.load(make_agent(tmp_path / "a", body))


def test_schedule_installs_updates_and_removes(tmp_path, isolated, capsys):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    other = tmp_path / "LaunchAgents" / "com.alejandro.content-ledger-x.plist"
    other.parent.mkdir()
    other.write_bytes(b"not ours")

    assert cli.main(["jobs"]) == 0
    assert "not scheduled" in capsys.readouterr().out

    assert cli.main(["schedule"]) == 0
    assert "add: demo dream (daily 07:00)" in capsys.readouterr().out
    path = launchd.plist_path("demo", "dream")
    job = plistlib.loads(path.read_bytes())
    assert job["Label"] == "com.alejandro.tlon.demo.dream"
    assert job["ProgramArguments"] == [
        launchd.executable(), "run", "demo", "--job", "dream", "--scheduled"]
    assert job["StartCalendarInterval"] == {"Hour": 7, "Minute": 0}
    assert job["RunAtLoad"] is True  # at login, to catch up a time missed while off
    assert job["WorkingDirectory"] == str(folder.resolve())
    assert ("bootstrap", f"gui/{launchd.os.getuid()}", str(path)) in isolated

    assert cli.main(["schedule"]) == 0
    assert "nothing to change" in capsys.readouterr().out

    runs.start("r1", agent="demo", harness="tau", session_id="r1", mode="run", job="dream")
    runs.end("r1", 0)
    assert cli.main(["jobs"]) == 0
    table = capsys.readouterr().out
    assert "scheduled" in table and "r1" in table and "not scheduled" not in table

    (folder / "agent.toml").write_text('name = "demo"\n')
    assert cli.main(["schedule", "--dry-run"]) == 0
    assert "remove: com.alejandro.tlon.demo.dream" in capsys.readouterr().out
    assert path.exists()
    assert cli.main(["schedule"]) == 0
    assert not path.exists()
    assert other.read_bytes() == b"not ours"


def test_jobs_flags_out_of_date(tmp_path, capsys):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    assert cli.main(["schedule"]) == 0
    (folder / "agent.toml").write_text('name = "demo"\n' + DREAM.replace("07:00", "08:00"))
    capsys.readouterr()
    assert cli.main(["jobs"]) == 0
    assert "out of date" in capsys.readouterr().out


def test_durable_path_resolves_symlinks(tmp_path, monkeypatch):
    real = tmp_path / "node" / "bin"
    real.mkdir(parents=True)
    link = tmp_path / "shell-123"
    link.symlink_to(real)
    monkeypatch.setenv("PATH", f"{link}:{tmp_path / 'gone'}:{real}")
    entries = launchd.durable_path().split(":")
    assert entries[0] == str(real.resolve())
    assert str(tmp_path / "gone") not in entries
    assert entries.count(str(real.resolve())) == 1


def test_jobs_installed_without_run_at_load_are_out_of_date(tmp_path, isolated, capsys):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    assert cli.main(["schedule"]) == 0
    path = launchd.plist_path("demo", "dream")
    old = plistlib.loads(path.read_bytes())
    del old["RunAtLoad"]  # as a tlon from before catching up wrote it
    path.write_bytes(plistlib.dumps(old))
    capsys.readouterr()
    assert cli.main(["jobs"]) == 0
    assert "out of date" in capsys.readouterr().out
    assert cli.main(["schedule"]) == 0
    assert "update: demo dream (daily 07:00)" in capsys.readouterr().out
    assert plistlib.loads(path.read_bytes())["RunAtLoad"] is True
    assert cli.main(["jobs"]) == 0
    assert "out of date" not in capsys.readouterr().out


def test_editing_a_job_adds_run_at_load(tmp_path):
    folder = make_agent(tmp_path / "a", 'name = "demo"\n' + DREAM)
    registry.add(folder)
    assert cli.main(["schedule"]) == 0
    path = launchd.plist_path("demo", "dream")
    old = plistlib.loads(path.read_bytes())
    del old["RunAtLoad"]
    path.write_bytes(plistlib.dumps(old))
    # Any edit from the app reinstalls the job, even one that keeps its schedule.
    result = jobs.edit(registry.get("demo"), "dream", {"prompt": "Dream more."})
    assert result["reinstalled"] is True
    assert plistlib.loads(path.read_bytes())["RunAtLoad"] is True
