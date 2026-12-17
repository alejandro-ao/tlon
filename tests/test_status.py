import json
import os
from datetime import UTC, datetime, timedelta

from tests.test_cli import fake_tau, make_agent
from tlon import cli, harnesses, home, paths, registry, runs, status

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat(timespec="seconds")


def record(run_id: str, hours_ago: float, code: int | None, took_s: int = 60, **fields):
    """Write a run's events straight to runs.jsonl, at a time relative to NOW."""
    events = [{"event": "start", "run_id": run_id, "started_at": at(hours_ago),
               "agent": "demo", "harness": "tau", **fields}]
    if code is not None:
        events.append({"event": "end", "run_id": run_id, "exit_code": code,
                       "ended_at": at(hours_ago - took_s / 3600)})
    with paths.runs_file().open("a") as out:
        out.writelines(json.dumps(e) + "\n" for e in events)


def demo(tmp_path):
    registry.add(make_agent(tmp_path / "a"))
    cli.main(["schedule"])


def health(name="demo") -> dict:
    return status.collect(name, now=NOW)["agents"][0]


def test_usage_from_event_streams():
    tau = "\n".join(json.dumps(e) for e in [
        {"type": "message_end", "message": {"role": "user", "content": "hi"}},
        {"type": "message_update", "message": {"role": "assistant", "usage": {"totalTokens": 9}}},
        {"type": "message_end", "message": {"role": "assistant", "model": "m1",
                                             "usage": {"totalTokens": 100,
                                                       "cost": {"total": 0.0}}}},
        {"type": "message_end", "message": {"role": "assistant", "model": "m2",
                                             "usage": {"totalTokens": 50}}},
    ])
    assert harnesses.get("tau").usage(tau) == {"model": "m2", "tokens": 150}  # zero cost dropped
    sub = {"type": "extension_event", "extension": "subagents", "event": "subagent_end",
           "data": {"id": "s1", "usage": {"input": 30, "output": 10, "cacheRead": 0,
                                          "cacheWrite": 0, "cost": 0.25}}}
    with_sub = tau + "\n" + json.dumps(sub)
    assert harnesses.get("tau").usage(with_sub) == {"model": "m2", "tokens": 190, "cost_usd": 0.25}
    claude = "\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "init", "model": "claude-x"},
        {"type": "assistant", "message": {"model": "claude-x", "content": []}},
        {"type": "result", "total_cost_usd": 0.4647,
         "usage": {"input_tokens": 10, "cache_read_input_tokens": 900, "output_tokens": 90}},
    ])
    assert harnesses.get("claude").usage(claude) == {
        "model": "claude-x", "tokens": 1000, "cost_usd": 0.4647}
    assert harnesses.get("pi").usage("not json") == {}


def test_headless_runs_record_usage(tmp_path, monkeypatch):
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["run", "demo", "-p", "task"]) == 0
    run = status.collect("demo")["agents"][0]["last_run"]
    assert run["usage"] == {"model": "gpt-test", "tokens": 1500, "cost_usd": 0.012}
    assert run["status"] == "ok" and run["duration_s"] is not None


def test_health(tmp_path):
    demo(tmp_path)
    assert health()["health"] == "new"

    record("a1", 30, 0, job="dream", mode="run")
    agent = health()
    assert agent["health"] == "ok" and agent["problems"] == []
    assert agent["jobs"][0]["state"] == "scheduled"
    assert agent["jobs"][0]["last_run"]["run_id"] == "a1"

    record("b1", 5, 1, job="dream", mode="run")
    agent = health()
    assert agent["health"] == "failing"
    assert agent["problems"] == ["dream failed (exit 1) in run b1"]

    # A successful retry clears it; the failure still counts in the week's totals.
    record("b2", 4.9, 0, job="dream", mode="resume", retry=True, resumed_from="b1")
    agent = health()
    assert agent["health"] == "ok"
    assert agent["week"] == {"runs": 3, "failed": 1, "tokens": 0, "cost_usd": 0.0}
    assert agent["recent_runs"][0]["retry"] is True

    record("c1", 0.1, None, mode="chat")
    assert health()["health"] == "running"


def test_lost_run_and_unscheduled_job(tmp_path):
    registry.add(make_agent(tmp_path / "a"))  # not scheduled
    record("old", 20, None, job="dream", mode="run")
    agent = health()
    assert agent["recent_runs"][0]["status"] == "lost"
    assert agent["health"] == "failing"
    assert "dream is not scheduled; run `tlon schedule`" in agent["problems"]


def test_invalid_manifest(tmp_path):
    folder = make_agent(tmp_path / "a")
    registry.add(folder)
    (folder / "agent.toml").write_text('name = "demo"\ncolor = "red"\n')
    agent = health()
    assert agent["health"] == "invalid" and "unknown keys" in agent["problems"][0]
    assert "invalid" in status.overview(status.collect(now=NOW))


def test_home_agent_git_context_and_skills(tmp_path):
    folder = paths.agents_dir() / "demo"
    make_agent(folder)
    skills = folder / "skills"
    (skills / "local").mkdir(parents=True)
    (skills / "local" / "SKILL.md").write_text("x")
    shared = tmp_path / "shared-skill"
    shared.mkdir()
    (shared / "SKILL.md").write_text("x")
    (skills / "linked").symlink_to(shared)
    toml = folder / "agent.toml"
    toml.write_text(toml.read_text().replace('context = ["MISSION.md"]\n',
                                             'context = ["MISSION.md"]\nskills = "skills"\n'))
    home.commit("demo: create", str(folder))
    (folder / "notes.md").write_text("draft")

    agent = health()
    assert agent["git"]["uncommitted"] == ["notes.md"]
    assert agent["git"]["unpushed"] is None  # no upstream
    assert agent["git"]["commits"][0]["subject"] == "demo: create"
    assert agent["problems"] == ["dream is not scheduled; run `tlon schedule`",
                                 "1 uncommitted file(s): notes.md"]
    assert agent["context"][0]["file"] == "MISSION.md"
    assert agent["workspace_prompt"] is True
    assert agent["skills"] == [{"name": "linked", "link": str(shared), "shared_by": []},
                               {"name": "local", "link": None, "shared_by": []}]


def test_status_command(tmp_path, capsys):
    assert cli.main(["status"]) == 0
    assert "no agents yet" in capsys.readouterr().out
    demo(tmp_path)
    capsys.readouterr()
    record("a1", 1, 0, job="dream", mode="run")

    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].split() == ["AGENT", "HEALTH", "HARNESS", "LAST", "RUN",
                                           "NEXT", "LAST", "7", "DAYS"]
    assert "demo" in out and "tau (openai-codex/gpt-test)" in out

    assert cli.main(["status", "demo"]) == 0
    out = capsys.readouterr().out
    assert "Jobs" in out and "Recent runs" in out and "a1" in out

    assert cli.main(["status", "demo", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["name"] == "demo" and data["jobs"][0]["name"] == "dream"

    assert cli.main(["status", "nope"]) == 1
    assert "unknown agent 'nope'" in capsys.readouterr().err


def test_failed_run_waiting_on_its_automatic_retry_is_retrying():
    record("w1", 0.01, 1, job="dream", mode="run", pid=os.getpid(), retry_at=at(0))
    run = next(r for r in runs.history() if r["run_id"] == "w1")
    summary = status.run_summary(run, NOW, read_log=False)
    assert summary["status"] == "failed" and summary["retrying"] is True
    # Once the retry starts, the run names it and isn't waiting any more.
    runs.note("w1", retried_by="w2")
    run = next(r for r in runs.history() if r["run_id"] == "w1")
    summary = status.run_summary(run, NOW, read_log=False)
    assert summary["retrying"] is False and summary["retried_by"] == "w2"
    # A process that died while waiting never retries: the failure is final.
    record("d1", 0.01, 1, job="dream", mode="run", pid=2**22 + 12345, retry_at=at(0))
    run = next(r for r in runs.history() if r["run_id"] == "d1")
    assert status.run_summary(run, NOW, read_log=False)["retrying"] is False
