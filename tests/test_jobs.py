import json
import plistlib
import subprocess
import threading
import tomllib

import pytest

from tests.test_cli import fake_tau, make_agent
from tlon import AgentError, cli, context, jobs, launchd, manifest, paths, registry, runs, status

TOML = '''name = "demo"
description = "Demo agent"   # shown in listings
context = ["MISSION.md"]

[models]
tau = "openai-codex/gpt-test"

# Nightly cleanup
[jobs.dream]
schedule = "daily 07:00"  # quiet hours
prompt = """
Dream: tidy up.
[not a table] and "quotes"
"""

[jobs."weekly"]
schedule = "mon 10:00"
prompt = 'Review the week.'
retries = 0
'''


def agent(tmp_path, body: str = TOML) -> manifest.Agent:
    folder = make_agent(tmp_path / "a", body)
    registry.add(folder)
    return registry.get("demo")


def test_pause_and_unpause_flags(tmp_path):
    demo = agent(tmp_path)
    assert jobs.paused() == {}
    assert jobs.set_paused(demo, ["dream"], True) == ["dream"]
    assert jobs.is_paused("demo", "dream") and not jobs.is_paused("demo", "weekly")
    assert jobs.set_paused(demo, None, True) == ["dream", "weekly"]
    assert json.loads(paths.paused_file().read_text()) == {"demo": ["dream", "weekly"]}
    jobs.set_paused(demo, ["dream"], False)
    assert jobs.paused() == {"demo": ["weekly"]}
    jobs.set_paused(demo, None, False)
    assert jobs.paused() == {}
    with pytest.raises(AgentError, match="no job 'nope'"):
        jobs.set_paused(demo, ["nope"], True)
    paths.paused_file().write_text("not json")
    assert jobs.paused() == {}  # unreadable: nothing paused, rather than a crash


def test_paused_file_is_ignored_by_git():
    assert "paused.json" in (paths.home() / ".gitignore").read_text().splitlines()


def test_status_shows_paused(tmp_path):
    demo = agent(tmp_path)
    jobs.set_paused(demo, ["dream"], True)
    data = status.collect("demo")["agents"][0]
    by_name = {j["name"]: j for j in data["jobs"]}
    assert by_name["dream"]["paused"] and not by_name["weekly"]["paused"]
    assert by_name["dream"]["prompt"].startswith("Dream: tidy up.")
    assert data["paused"] is False
    jobs.set_paused(demo, None, True)
    data = status.collect()
    assert data["agents"][0]["paused"] is True
    assert "paused" in status.overview(data)
    assert "paused" in status.detail(status.collect("demo"))


def test_cli_pause_unpause(tmp_path, capsys):
    agent(tmp_path)
    assert cli.main(["pause", "demo", "dream"]) == 0
    assert "paused demo: dream" in capsys.readouterr().out
    assert cli.main(["jobs"]) == 0
    rows = {line.split()[1]: line for line in capsys.readouterr().out.splitlines()[1:] if line}
    assert "paused" in rows["dream"] and "paused" not in rows["weekly"]
    assert cli.main(["unpause", "demo"]) == 0
    assert "unpaused demo: dream, weekly" in capsys.readouterr().out
    assert jobs.paused() == {}
    assert cli.main(["pause", "demo", "ghost"]) == 1
    assert "no job 'ghost'" in capsys.readouterr().err


def test_scheduled_run_skips_while_paused(tmp_path, monkeypatch, capsys, clock):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    demo = agent(tmp_path)
    jobs.set_paused(demo, ["dream"], True)
    assert cli.main(["run", "demo", "--job", "dream", "--scheduled"]) == 0
    assert "paused" in capsys.readouterr().err
    assert runs.history() == [] and not argv.exists()

    # Started by hand, a paused job still runs, with the job's own prompt.
    assert cli.main(["run", "demo", "--job", "dream"]) == 0
    assert argv.read_text().splitlines()[-3:] == [
        "Dream: tidy up.", '[not a table] and "quotes"', ""]
    assert runs.find("last")["job"] == "dream"

    # Unpaused, it runs at its next time; the time missed while paused isn't caught up.
    jobs.set_paused(demo, None, False)
    clock.set(2026, 12, 1, 18, 0)
    assert cli.main(["run", "demo", "--job", "dream", "--scheduled"]) == 0
    assert "before it was installed, changed or unpaused" in capsys.readouterr().err
    clock.set(2026, 12, 2, 7, 0)
    assert cli.main(["run", "demo", "--job", "dream", "--scheduled"]) == 0
    assert len(runs.history()) == 2


def test_run_needs_a_prompt_or_job(tmp_path, capsys):
    agent(tmp_path)
    assert cli.main(["run", "demo"]) == 1
    assert "pass the task with -p" in capsys.readouterr().err
    assert cli.main(["run", "demo", "--job", "nope"]) == 1
    assert "no job 'nope'" in capsys.readouterr().err
    assert cli.main(["run", "demo", "--scheduled", "-p", "x"]) == 1
    assert "--scheduled needs --job" in capsys.readouterr().err


def test_preset_run_id(tmp_path, monkeypatch, capsys):
    fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    run_id = "6ac80897-0000-4000-8000-000000000000"
    assert cli.main(["run", "demo", "-p", "x", "--run-id", run_id]) == 0
    assert runs.find("last")["run_id"] == run_id
    with pytest.raises(SystemExit):
        cli.main(["run", "demo", "-p", "x", "--run-id", "../../etc"])


def test_retry_runs_a_job_as_defined_now(tmp_path, monkeypatch, capsys):
    fake_tau(tmp_path / "bin", monkeypatch, code=3)
    monkeypatch.setattr(cli, "RETRY_DELAY_SECONDS", 0)
    agent(tmp_path)
    assert cli.main(["run", "demo", "--job", "dream"]) == 3  # fails, retried once
    failed_retry = runs.find("last")
    assert failed_retry["retry"]
    first = runs.history()[0]

    fake_tau(tmp_path / "bin2", monkeypatch, code=0)
    assert cli.main(["retry", failed_retry["run_id"][:8]]) == 0
    again = runs.find("last")
    assert again["retry_of"] == failed_retry["run_id"] and again["mode"] == "run"
    assert again["job"] == "dream" and again["session_id"] == again["run_id"]
    assert again["session_id"] != first["session_id"]  # a fresh start, not a resume
    sent = (tmp_path / "bin2" / "argv").read_text().splitlines()
    assert "Dream: tidy up." in sent and "--session" not in sent
    summary = status.run_summary(again, status.datetime.now(status.UTC))
    assert summary["retry_of"] == failed_retry["run_id"]


def test_retry_one_off_and_resume_send_the_same_task(tmp_path, monkeypatch, capsys):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    assert cli.main(["run", "demo", "-p", "write a post"]) == 0
    one_off = runs.find("last")
    assert cli.main(["retry", "last"]) == 0
    assert argv.read_text().splitlines()[-1] == "write a post"
    assert runs.find("last")["retry_of"] == one_off["run_id"]

    assert cli.main(["resume", one_off["run_id"], "-p", "shorter"]) == 0
    follow_up = runs.find("last")
    assert cli.main(["retry", follow_up["run_id"]]) == 0
    again = runs.find("last")
    assert again["mode"] == "resume" and again["session_id"] == one_off["run_id"]
    assert again["prompt"] == "shorter" and again["retry_of"] == follow_up["run_id"]
    sent = argv.read_text().splitlines()
    assert sent[sent.index("--session") + 1] == one_off["run_id"]


def test_retry_refuses_what_it_cant_repeat(tmp_path, capsys):
    agent(tmp_path)
    runs.start("chat-1", agent="demo", harness="tau", session_id="s", mode="chat")
    runs.end("chat-1", 0)
    assert cli.main(["retry", "chat-1"]) == 1
    assert "tlon resume chat-1" in capsys.readouterr().err
    runs.start("long-1", agent="demo", harness="tau", session_id="long-1", mode="run",
               prompt="x" * cli.PROMPT_LIMIT)
    runs.end("long-1", 1)
    assert cli.main(["retry", "long-1"]) == 1
    assert "longer than tlon keeps" in capsys.readouterr().err
    runs.start("busy-1", agent="demo", harness="tau", session_id="busy-1", mode="run",
               prompt="x")
    assert cli.main(["retry", "busy-1"]) == 1
    assert "still running" in capsys.readouterr().err


# Editing


def test_rewrite_keeps_everything_else(tmp_path):
    new = jobs.rewrite(TOML, "dream", {"schedule": "weekdays 08:30", "retries": 2})
    data = tomllib.loads(new)
    assert data["jobs"]["dream"] == {"schedule": "weekdays 08:30",
                                     "prompt": 'Dream: tidy up.\n[not a table] and "quotes"\n',
                                     "retries": 2}
    assert data["jobs"]["weekly"] == tomllib.loads(TOML)["jobs"]["weekly"]
    assert "# Nightly cleanup" in new and "# shown in listings" in new
    lines = new.splitlines()
    assert lines[lines.index('schedule = "weekdays 08:30"') + 1] == 'prompt = """'
    assert 'retries = 2\n\n[jobs."weekly"]' in new

    new = jobs.rewrite(TOML, "dream", {"prompt": 'One line, a "quote" \\ and \t tab'})
    assert tomllib.loads(new)["jobs"]["dream"]["prompt"] == 'One line, a "quote" \\ and \t tab'
    assert '[not a table]' not in new  # the whole old multi-line string went

    new = jobs.rewrite(TOML, "weekly", {"prompt": 'Two\nlines """ \x01 end\\'})
    assert tomllib.loads(new)["jobs"]["weekly"]["prompt"] == 'Two\nlines """ \x01 end\\'
    assert tomllib.loads(new)["jobs"]["dream"] == tomllib.loads(TOML)["jobs"]["dream"]


def test_rewrite_refuses_jobs_it_cant_find():
    inline = 'name = "demo"\n[jobs]\ndream = {schedule = "daily 07:00", prompt = "D."}\n'
    with pytest.raises(AgentError, match="edit it by hand"):
        jobs.rewrite(inline, "dream", {"schedule": "daily 08:00"})


@pytest.mark.parametrize("changes, message", [
    ({"schedule": "nightly"}, "invalid schedule"),
    ({"schedule": ""}, "non-empty"),
    ({"prompt": "  "}, "non-empty"),
    ({"prompt": 3}, "non-empty"),
    ({"retries": 6}, "0 to 5"),
    ({"retries": True}, "0 to 5"),
    ({"name": "x"}, "unknown fields"),
])
def test_edit_validates(tmp_path, changes, message):
    demo = agent(tmp_path)
    before = (demo.path / "agent.toml").read_text()
    with pytest.raises(AgentError, match=message):
        jobs.edit(demo, "dream", changes)
    assert (demo.path / "agent.toml").read_text() == before


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def test_edit_commits_and_reinstalls(tmp_path, isolated, capsys):
    demo = agent(tmp_path)
    git(demo.path, "init", "-q")
    git(demo.path, "add", "-A")
    git(demo.path, "commit", "-q", "-m", "init")
    assert cli.main(["schedule"]) == 0
    plist = launchd.plist_path("demo", "dream")
    isolated.clear()

    result = jobs.edit(demo, "dream", {"prompt": "Dream again.", "retries": 1})
    # Only the prompt changed (retries was already 1): no launchd change needed.
    assert result == {"changed": True, "committed": True, "reinstalled": False,
                      "pushed": False, "push_error": None}
    assert isolated == []
    assert git(demo.path, "log", "-1", "--format=%s").stdout.strip() == \
        "demo: edit dream job (prompt)"
    # Committed like the app's other edits: labelled as yours, not the agent's.
    assert git(demo.path, "log", "-1", "--format=%b").stdout.strip() == "Edited-in: tlon-app"
    assert git(demo.path, "status", "--porcelain").stdout == ""

    result = jobs.edit(registry.get("demo"), "dream", {"schedule": "mon,thu  09:15"})
    assert result == {"changed": True, "committed": True, "reinstalled": True,
                      "pushed": False, "push_error": None}
    job = plistlib.loads(plist.read_bytes())
    assert job["StartCalendarInterval"] == [{"Weekday": 1, "Hour": 9, "Minute": 15},
                                            {"Weekday": 4, "Hour": 9, "Minute": 15}]
    assert ("bootstrap", f"gui/{launchd.os.getuid()}", str(plist)) in isolated
    assert registry.get("demo").jobs["dream"]["schedule"] == "mon,thu 09:15"
    assert status.job_summary(registry.get("demo"), "dream")["state"] == "scheduled"

    # Uncommitted changes of yours in agent.toml: the edit isn't committed for you.
    (demo.path / "agent.toml").write_text((demo.path / "agent.toml").read_text() + "\n")
    result = jobs.edit(registry.get("demo"), "weekly", {"schedule": "tue 10:00"}, push=True)
    assert result == {"changed": True, "committed": False, "reinstalled": True,
                      "pushed": False, "push_error": None}
    assert jobs.edit(registry.get("demo"), "weekly", {"schedule": "tue 10:00"})[
        "changed"] is False


def test_edit_outside_git_and_not_installed(tmp_path):
    demo = agent(tmp_path)
    result = jobs.edit(demo, "weekly", {"retries": 3})
    assert result == {"changed": True, "committed": False, "reinstalled": False,
                      "pushed": False, "push_error": None}
    assert registry.get("demo").jobs["weekly"]["retries"] == 3


def committed_agent(tmp_path):
    """The demo agent in a repository of its own, all committed."""
    demo = agent(tmp_path)
    git(demo.path, "init", "-q")
    git(demo.path, "add", "-A")
    git(demo.path, "commit", "-q", "-m", "init")
    return demo


def test_edit_leaves_other_staged_work_alone(tmp_path):
    demo = committed_agent(tmp_path)
    (demo.path / "MEMORY.md").write_text("staged by the agent\n")
    git(demo.path, "add", "MEMORY.md")
    jobs.edit(demo, "dream", {"retries": 2})
    shown = git(demo.path, "show", "--name-only", "--format=", "HEAD").stdout.split()
    assert shown == ["agent.toml"]  # a temporary index: the agent's staged file isn't in it
    assert git(demo.path, "diff", "--cached", "--name-only").stdout.split() == ["MEMORY.md"]


def test_edit_pushes_only_when_asked(tmp_path):
    demo = committed_agent(tmp_path)
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(demo.path, "remote", "add", "origin", str(remote))
    git(demo.path, "push", "-q", "-u", "origin", "HEAD")

    result = jobs.edit(demo, "dream", {"retries": 2})
    assert result["committed"] and not result["pushed"] and result["push_error"] is None
    head = git(demo.path, "rev-parse", "HEAD").stdout
    assert git(remote, "rev-parse", "HEAD").stdout != head

    result = jobs.edit(registry.get("demo"), "dream", {"retries": 3}, push=True)
    assert result["committed"] and result["pushed"] and result["push_error"] is None
    assert git(remote, "rev-parse", "HEAD").stdout == git(demo.path, "rev-parse", "HEAD").stdout


def test_edit_refuses_while_a_rebase_is_in_progress(tmp_path):
    demo = committed_agent(tmp_path)
    before = (demo.path / "agent.toml").read_text()
    (demo.path / ".git" / "rebase-merge").mkdir()
    with pytest.raises(context.Conflict) as caught:
        jobs.edit(demo, "dream", {"retries": 2})
    assert caught.value.extra["reason"] == "repo_busy"
    assert (demo.path / "agent.toml").read_text() == before  # nothing written


def test_edit_waits_for_another_commit(tmp_path, monkeypatch):
    demo = committed_agent(tmp_path)
    lock = demo.path / ".git" / "index.lock"
    lock.write_text("")
    threading.Timer(0.5, lock.unlink).start()  # an agent committing, done in half a second
    result = jobs.edit(demo, "dream", {"retries": 2})
    assert result["committed"] and not lock.exists()
    assert git(demo.path, "status", "--porcelain").stdout == ""

    lock.write_text("")  # held for good: never deleted, and the edit isn't written
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.3)
    with pytest.raises(context.Busy):
        jobs.edit(registry.get("demo"), "dream", {"retries": 3})
    assert lock.exists() and registry.get("demo").jobs["dream"]["retries"] == 2
