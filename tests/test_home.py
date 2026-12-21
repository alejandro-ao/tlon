import os
import plistlib
import subprocess
import threading
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import AgentError, cli, create, home, launchd, paths, registry


def git_log(cwd: Path, *args: str) -> list[str]:
    result = subprocess.run(["git", "log", "--format=%s", *args], cwd=cwd,
                            capture_output=True, text=True)
    return result.stdout.splitlines()


def test_tests_never_see_the_real_home_folders(tmp_path):
    """conftest's `isolated`: HOME is temporary, and the harnesses' folders fall under it."""
    assert Path.home() == tmp_path / "user" and Path.home().is_dir()
    for var in ("TAU_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR"):
        assert var not in os.environ
    assert os.environ["TLON_IMAGE_HOME"] == str(tmp_path / "user")
    git = subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], capture_output=True)
    assert git.returncode == 0  # git works under it


def test_home_is_created_as_a_git_repo():
    root = paths.home()
    for item in ("config.toml", "USER.md", ".gitignore", "shared/skills/dreaming/SKILL.md",
                 "agents"):
        assert (root / item).exists(), item
    assert git_log(root) == ["Create tlon home"]
    assert registry.defaults()["harness"] == "tau"
    home.ensure()  # idempotent
    assert git_log(root) == ["Create tlon home"]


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
    assert "tlon:placeholder" in (folder / "MISSION.md").read_text()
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
    assert "tlon:placeholder" not in mission
    assert "Draft my newsletter every Friday." in mission
    assert agent.jobs == {}


def test_new_agents_ignore_their_data_folder():
    """Their SQLite databases (`data/`) stay on this machine; existing agents are left alone."""
    agent, _ = create.create("keeper", dream=False)
    assert (agent.path / ".gitignore").read_text() == create.GITIGNORE
    (agent.path / "data").mkdir()
    (agent.path / "data" / "x.db").write_bytes(b"SQLite format 3\0")
    ignored = subprocess.run(["git", "check-ignore", "-q", "agents/keeper/data/x.db"],
                             cwd=paths.home())
    assert ignored.returncode == 0
    tracked = subprocess.run(["git", "ls-files", "agents/keeper/.gitignore"], cwd=paths.home(),
                             capture_output=True, text=True).stdout.strip()
    assert tracked == "agents/keeper/.gitignore"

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


def test_remove_deletes_home_agent_and_its_jobs(capsys, isolated):
    assert cli.main(["new", "goner"]) == 0
    plist = launchd.plist_path("goner", "dream")
    assert plist.exists()
    folder = registry.home_agents()["goner"]
    (folder / "notes.md").write_text("draft")
    capsys.readouterr()

    assert cli.main(["remove", "goner", "--yes"]) == 1  # untracked file blocks it
    assert "notes.md" in capsys.readouterr().err and folder.exists()
    assert cli.main(["remove", "goner"]) == 1  # not a terminal: needs --yes
    assert cli.main(["remove", "goner", "--yes", "--force"]) == 0
    out = capsys.readouterr().out
    assert "deleted goner" in out and "remove: com.alejandro.tlon.goner.dream" in out
    assert not folder.exists() and not plist.exists() and "goner" not in registry.load()
    assert git_log(paths.home())[0] == "goner: remove agent"
    status = subprocess.run(["git", "status", "--porcelain"], cwd=paths.home(),
                            capture_output=True, text=True).stdout
    assert status == ""


def test_home_commits_push_when_it_tracks_a_remote(tmp_path, capsys):
    root = paths.home()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=root, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=root, check=True)

    def remote_log() -> list[str]:
        return git_log(remote)

    assert cli.main(["new", "pusher", "--no-dream"]) == 0
    assert remote_log()[0] == "pusher: create agent"
    assert cli.main(["remove", "pusher", "--yes"]) == 0
    assert remote_log()[0] == "pusher: remove agent"

    # Another writer pushed first: rebase once, then push.
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / "NOTE.md").write_text("hi")
    subprocess.run(["git", "add", "NOTE.md"], cwd=other, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "other: note"], cwd=other, check=True)
    subprocess.run(["git", "push", "-q"], cwd=other, check=True)
    assert cli.main(["new", "second", "--no-dream"]) == 0
    assert remote_log()[:2] == ["second: create agent", "other: note"]
    assert "couldn't push" not in capsys.readouterr().err

    # An unreachable remote only warns; the commit stays.
    subprocess.run(["git", "remote", "set-url", "origin", str(tmp_path / "gone.git")], cwd=root,
                   check=True)
    assert cli.main(["new", "offline", "--no-dream"]) == 0
    assert "couldn't push" in capsys.readouterr().err
    assert git_log(root)[0] == "offline: create agent"


def test_home_commits_wait_for_another_commit(capsys, monkeypatch):
    """An agent committing holds index.lock: `tlon new` waits for it rather than end up
    "not committed", and never deletes it."""
    root = paths.home()
    lock = root / ".git" / "index.lock"
    lock.write_text("")
    threading.Timer(0.5, lock.unlink).start()
    assert cli.main(["new", "patient", "--no-dream"]) == 0
    assert "committed to" in capsys.readouterr().out
    assert git_log(root)[0] == "patient: create agent"

    lock.write_text("")  # held for good: give up after the wait, lock left alone
    monkeypatch.setattr(home, "LOCK_WAIT", 0.3)
    (root / "NOTE.md").write_text("x")
    assert home.commit("note", "NOTE.md") is False
    assert lock.exists() and git_log(root)[0] == "patient: create agent"
    lock.unlink()


def test_remove_unknown_agent_fails():
    with pytest.raises(AgentError, match="unknown agent"):
        registry.remove("nobody")


def test_external_registry_keeps_hand_edits(tmp_path):
    config = paths.config_file()
    config.write_text(config.read_text().replace(
        '# tau = "openai-codex/gpt-6.2-sol"', 'tau = "openai-codex/gpt-test"'))
    registry.add(make_agent(tmp_path / "a"))
    text = config.read_text()
    assert 'tau = "openai-codex/gpt-test"' in text and "# Settings for tlon" in text
    assert registry.external()["demo"] == (tmp_path / "a").resolve()
    # New agents pick up the default model.
    agent, _ = create.create("modeled", dream=False)
    assert agent.models == {"tau": "openai-codex/gpt-test"}
    registry.remove("demo")
    assert "demo" not in config.read_text()
    assert {"config: add demo", "config: remove demo"} <= set(git_log(paths.home()))


def test_job_logs_live_in_home(tmp_path):
    assert cli.main(["new", "logger"]) == 0
    job = plistlib.loads(launchd.plist_path("logger", "dream").read_bytes())
    assert job["StandardErrorPath"] == str(paths.logs_dir() / "logger" / "dream.err.log")


def test_new_with_title(capsys):
    from tlon import cli, registry
    args = ["new", "scout", "--title", "Market Scout", "--no-dream", "--mission", "x"]
    assert cli.main(args) == 0
    agent = registry.get("scout")
    assert agent.title == "Market Scout" and agent.name == "scout"
    assert registry.get("scout").path.name == "scout"
