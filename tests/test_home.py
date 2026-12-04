import json
import plistlib
import subprocess
from pathlib import Path

import pytest

from agents_cli import AgentError, cli, create, home, launchd, paths, registry, runs
from tests.test_cli import make_agent


def git_log(cwd: Path, *args: str) -> list[str]:
    result = subprocess.run(["git", "log", "--format=%s", *args], cwd=cwd,
                            capture_output=True, text=True)
    return result.stdout.splitlines()


def test_home_is_created_as_a_git_repo():
    root = paths.home()
    for item in ("config.toml", "USER.md", ".gitignore", "shared/skills/dreaming/SKILL.md",
                 "agents"):
        assert (root / item).exists(), item
    assert git_log(root) == ["Create agents home"]
    assert registry.defaults()["harness"] == "tau"
    home.ensure()  # idempotent
    assert git_log(root) == ["Create agents home"]


def test_new_agent_in_home(capsys, isolated):
    assert cli.main(["new", "reading-buddy"]) == 0
    out = capsys.readouterr().out
    folder = paths.agents_dir() / "reading-buddy"
    assert f"created reading-buddy in {folder}" in out
    assert "it will ask what it's for" in out

    # Found without registering; the manifest is valid and has a dream job.
    agent = registry.get("reading-buddy")
    assert agent.context == tuple(folder / f for f in create.CONTEXT)
    assert agent.jobs["dream"]["schedule"] == "daily 07:00"
    assert "reading-buddy" not in registry.external()

    # Templates: onboarding placeholder, git rules for the shared repo, shared links.
    assert "agents:placeholder" in (folder / "MISSION.md").read_text()
    agents_md = (folder / "AGENTS.md").read_text()
    assert "reading-buddy: " in agents_md and "shared agents repository" in agents_md
    assert "{{" not in agents_md
    assert (folder / "USER.md").is_symlink()
    assert (folder / "USER.md").resolve() == paths.user_file().resolve()
    skill = folder / ".agents" / "skills" / "dreaming"
    assert skill.is_symlink() and (skill / "SKILL.md").is_file()

    # One commit in the home repo, and the dream job is scheduled.
    assert git_log(paths.home())[0] == "reading-buddy: create agent"
    tracked = subprocess.run(["git", "ls-files", "agents/reading-buddy"], cwd=paths.home(),
                             capture_output=True, text=True).stdout.split()
    assert "agents/reading-buddy/.agents/skills/dreaming" in tracked
    assert launchd.plist_path("reading-buddy", "dream").exists()


def test_new_with_mission_and_no_dream():
    agent, _ = create.create("writer", mission="Draft my newsletter every Friday.", dream=False)
    mission = (agent.path / "MISSION.md").read_text()
    assert "agents:placeholder" not in mission
    assert "Draft my newsletter every Friday." in mission
    assert agent.jobs == {}


def test_dreams_are_staggered():
    times = [create.create(f"a{i}")[0].jobs["dream"]["schedule"] for i in range(3)]
    assert times == ["daily 07:00", "daily 07:15", "daily 07:30"]


def test_new_agent_outside_home(tmp_path):
    target = tmp_path / "elsewhere" / "outside"
    agent, committed = create.create("outside", path=str(target))
    assert registry.external()["outside"] == target.resolve()
    skill = target / ".agents" / "skills" / "dreaming"
    assert skill.is_dir() and not skill.is_symlink()  # a copy, since it's outside the repo
    assert (target / "USER.md").resolve() == paths.user_file().resolve()
    assert "your own git repository" in (target / "AGENTS.md").read_text()
    assert committed == "committed to a new git repository"
    assert git_log(target) == ["outside: create agent"]
    with pytest.raises(AgentError, match="already exists"):
        create.create("outside")


@pytest.mark.parametrize("name, message", [
    ("Bad Name", "lowercase"),
    ("taken", "already exists"),
])
def test_new_rejects(name, message):
    create.create("taken", dream=False)
    with pytest.raises(AgentError, match=message):
        create.create(name)


def test_home_agents_cannot_be_removed_by_name():
    create.create("keeper", dream=False)
    with pytest.raises(AgentError, match="move or delete its folder"):
        registry.remove("keeper")


def test_external_registry_keeps_hand_edits(tmp_path):
    config = paths.config_file()
    config.write_text(config.read_text().replace(
        '# tau = "openai-codex/gpt-6.2-sol"', 'tau = "openai-codex/gpt-test"'))
    registry.add(make_agent(tmp_path / "a"))
    text = config.read_text()
    assert 'tau = "openai-codex/gpt-test"' in text and "# Settings for the agents CLI" in text
    assert registry.external()["demo"] == (tmp_path / "a").resolve()
    # New agents pick up the default model.
    agent, _ = create.create("modeled", dream=False)
    assert agent.models == {"tau": "openai-codex/gpt-test"}
    registry.remove("demo")
    assert "demo" not in config.read_text()
    assert {"config: add demo", "config: remove demo"} <= set(git_log(paths.home()))


def test_migrates_old_xdg_files(tmp_path, monkeypatch):
    old_config = tmp_path / "xdg-config" / "agents"
    old_state = tmp_path / "xdg-state" / "agents"
    old_config.mkdir(parents=True)
    (old_state / "logs" / "demo").mkdir(parents=True)
    folder = make_agent(tmp_path / "a").resolve()
    (old_config / "registry.toml").write_text(f'[agents]\ndemo = "{folder}"\n')
    old_log = old_state / "logs" / "demo" / "r1.jsonl"
    old_log.write_text("{}\n")
    (old_state / "runs.jsonl").write_text(json.dumps(
        {"event": "start", "run_id": "r1", "agent": "demo",
         "started_at": "2026-12-04T10:00:00+00:00", "log": str(old_log)}) + "\n")

    home.ensure()

    assert registry.get("demo").path == folder
    run = runs.find("r1")
    assert run["log"] == str(paths.logs_dir() / "demo" / "r1.jsonl")
    assert Path(run["log"]).read_text() == "{}\n"
    assert not old_config.exists() and not old_state.exists()


def test_migration_merges_runs_and_keeps_unknown_files(tmp_path):
    old_config = tmp_path / "xdg-config" / "agents"
    old_state = tmp_path / "xdg-state" / "agents"
    (old_config / "skills" / "find-skills").mkdir(parents=True)
    (old_config / "skills" / "linked").symlink_to(tmp_path)
    (old_config / "registry.toml").write_text("[agents]\n")
    old_state.mkdir(parents=True)
    runs.start("new1", agent="demo", harness="tau", session_id="new1", mode="run")
    (old_state / "runs.jsonl").write_text(json.dumps(
        {"event": "start", "run_id": "old1", "agent": "demo",
         "started_at": "2026-12-03T10:00:00+00:00"}) + "\n")

    home.ensure()

    assert {r["run_id"] for r in runs.history()} == {"new1", "old1"}
    assert (old_config / "skills" / "linked").is_symlink()  # not ours, so it stays
    assert not (old_config / "registry.toml").exists() and not old_state.exists()
    home.ensure()  # nothing left to merge
    assert len(runs.history()) == 2


def test_job_logs_live_in_home(tmp_path):
    assert cli.main(["new", "logger"]) == 0
    job = plistlib.loads(launchd.plist_path("logger", "dream").read_bytes())
    assert job["StandardErrorPath"] == str(paths.logs_dir() / "logger" / "dream.err.log")
