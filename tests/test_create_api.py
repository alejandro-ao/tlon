"""POST /api/v1/agents: creating an agent from the app."""

import subprocess
import threading

import pytest

from tests.test_actions import call, chats  # noqa: F401
from tlon import launchd, paths, registry


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=True).stdout.strip()


def test_create_agent(call, isolated):  # noqa: F811
    code, data = call("POST", "/agents", {
        "name": "reader", "mission": "Summarise my reading list every Sunday.",
        "description": "Reading buddy", "harness": "claude", "dream": True})
    assert code == 201
    assert data["name"] == "reader" and data["harness"] == "claude"
    assert data["description"] == "Reading buddy"
    assert data["committed"] is True and data["pushed"] is False and data["push_error"] is None
    assert "warning" not in data
    assert [job["name"] for job in data["jobs"]] == ["dream"]
    assert data["jobs"][0]["state"] == "scheduled"
    folder = paths.agents_dir() / "reader"
    mission = (folder / "MISSION.md").read_text()
    assert "Summarise my reading list" in mission and "tlon:placeholder" not in mission
    assert not (folder / "CLAUDE.md").exists()
    assert git(paths.home(), "log", "-1", "--format=%s") == "reader: create agent"
    assert git(paths.home(), "status", "--porcelain", "--", "agents/reader") == ""
    assert launchd.plist_path("reader", "dream").exists()
    assert any(args[0] == "bootstrap" for args in isolated)
    assert call("GET", "/agents/reader")[1]["name"] == "reader"


def test_without_mission_or_dream(call, isolated):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "quiet", "dream": False})
    assert code == 201
    assert data["jobs"] == [] and data["harness"] == "tau"
    mission = (paths.agents_dir() / "quiet" / "MISSION.md").read_text()
    assert mission.startswith("<!-- tlon:placeholder") and "Not defined yet." in mission
    assert not launchd.installed() and not isolated


def test_with_model_and_thinking(call, isolated):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "picky", "dream": False,
                                          "model": "huggingface/moonshotai/Kimi-K3",
                                          "thinking": "high"})
    assert code == 201, data
    text = (paths.agents_dir() / "picky" / "agent.toml").read_text()
    assert 'thinking = "high"\n' in text
    assert '[models]\ntau = "huggingface/moonshotai/Kimi-K3"\n' in text
    agent = registry.get("picky")
    assert (agent.models, agent.thinking) == ({"tau": "huggingface/moonshotai/Kimi-K3"}, "high")
    # Another harness: its model, and no thinking level.
    code, data = call("POST", "/agents", {"name": "coder", "dream": False, "harness": "claude",
                                          "model": "claude-opus-5-5"})
    assert code == 201, data
    assert registry.get("coder").models == {"claude": "claude-opus-5-5"}


@pytest.mark.parametrize("body, message", [
    ({}, "`name`"),
    ({"name": "Bad Name"}, "lowercase"),
    ({"name": "x", "harness": "nope"}, "unknown harness"),
    ({"name": "x", "dream": "yes"}, "`dream`"),
    ({"name": "x", "push": 1}, "`push`"),
    ({"name": "x", "mission": 3}, "`mission`"),
    ({"name": "x", "description": "two\nlines"}, "one line"),
    ({"name": "x", "path": "relative/x"}, "absolute"),
    ({"name": "x", "colour": "red"}, "unknown field"),
    ({"name": "x", "model": "a b"}, "spaces"),
    ({"name": "x", "model": 3}, "`model`"),
    ({"name": "x", "thinking": "loud"}, "thinking must be one of"),
    ({"name": "x", "harness": "claude", "thinking": "high"}, "for Tau agents"),
])
def test_bad_requests(call, body, message):  # noqa: F811
    code, data = call("POST", "/agents", body)
    assert code == 400 and message in data["error"]
    assert not (paths.agents_dir() / "x").exists()


def test_taken_name_or_folder_is_a_conflict(call):  # noqa: F811
    assert call("POST", "/agents", {"name": "taken", "dream": False})[0] == 201
    code, data = call("POST", "/agents", {"name": "taken"})
    assert (code, data["reason"]) == (409, "exists")
    (paths.agents_dir() / "left" / "notes.md").parent.mkdir(parents=True)
    (paths.agents_dir() / "left" / "notes.md").write_text("x")
    code, data = call("POST", "/agents", {"name": "left"})
    assert (code, data["reason"]) == (409, "exists")
    assert "/Users" not in data["error"] and str(paths.home()) not in data["error"]


def test_at_once_one_wins_and_dreams_get_their_own_slots(call):  # noqa: F811
    answers = []

    def make(name):
        answers.append(call("POST", "/agents", {"name": name}))

    threads = [threading.Thread(target=make, args=(n,)) for n in ("same", "same", "other")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(code for code, _ in answers) == [201, 201, 409]
    times = {registry.get(n).jobs["dream"]["schedule"] for n in ("same", "other")}
    assert len(times) == 2


def test_outside_the_home(call, tmp_path):  # noqa: F811
    target = tmp_path / "elsewhere" / "ext"
    code, data = call("POST", "/agents", {"name": "ext", "path": str(target), "dream": False})
    assert code == 201 and data["committed"] is True
    assert registry.load()["ext"] == target
    assert git(paths.home(), "log", "-1", "--format=%s") == "config: add ext"
    assert git(target, "log", "-1", "--format=%s") == "ext: create agent"


def test_push(call, tmp_path):  # noqa: F811
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    home = paths.home()
    git(home, "remote", "add", "origin", str(remote))
    git(home, "push", "-q", "-u", "origin", "HEAD")
    code, data = call("POST", "/agents", {"name": "kept", "dream": False, "push": False})
    assert code == 201 and data["pushed"] is False
    assert git(remote, "log", "-1", "--format=%s") != "kept: create agent"
    code, data = call("POST", "/agents", {"name": "sent", "dream": False})
    assert code == 201 and data["pushed"] is True and data["push_error"] is None
    assert git(remote, "log", "-1", "--format=%s") == "sent: create agent"


def test_launchd_failure_is_a_warning(call, monkeypatch):  # noqa: F811
    def refuse(*args):
        return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: I/O error")

    monkeypatch.setattr(launchd, "_launchctl", refuse)
    code, data = call("POST", "/agents", {"name": "dreamer"})
    assert code == 201 and "couldn't load" in data["warning"]
    assert str(paths.home()) not in data["warning"]
    assert registry.get("dreamer").jobs


def test_settings_name_the_default_harness(call):  # noqa: F811
    _, data = call("GET", "/settings")
    assert data["harness"] == "tau" and data["harnesses"] == ["tau", "pi", "claude"]
    config = paths.config_file()
    config.write_text(config.read_text().replace('harness = "tau"', 'harness = "claude"'))
    assert call("GET", "/settings")[1]["harness"] == "claude"


def test_create_with_title(call, isolated):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "reader", "title": "Reading Buddy 📚",
                                          "dream": False})
    assert code == 201 and data["name"] == "reader" and data["title"] == "Reading Buddy 📚"
    toml = (paths.agents_dir() / "reader" / "agent.toml").read_text()
    assert 'title = "Reading Buddy 📚"' in toml
    code, data = call("POST", "/agents", {"name": "plain", "dream": False})
    assert data["title"] == "plain"
    assert "title" not in (paths.agents_dir() / "plain" / "agent.toml").read_text()
    code, data = call("POST", "/agents", {"name": "bad", "title": "two\nlines", "dream": False})
    assert code == 400 and "one line" in data["error"]
