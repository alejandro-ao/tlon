"""What an agent reads automatically (`autocontext`): what's listed, `context_auto` on a chat,
and the `/context/auto` routes, which only reach what's listed and only write in ~/.agents."""
# ruff: noqa: F811 (fixtures are imported, then taken as arguments)

import os
from pathlib import Path
from urllib.parse import quote

import pytest

from tests.test_commands import api, command, open_chat, say  # noqa: F401
from tests.test_context import call, git, head, status, world, write  # noqa: F401
from tlon import autocontext, context, fingerprints, harnesses, manifest

AUTO = "/agents/alpha/context/auto"


@pytest.fixture
def user(tmp_path):
    """The (temporary) home folder, with global files and skills."""
    home = tmp_path / "user"
    assert Path.home() == home
    write(home / ".agents" / "AGENTS.md", "Be concise.\n")
    write(home / ".agents" / "skills" / "web-search" / "SKILL.md", "# Web search\n")
    write(home / ".agents" / "skills" / "web-search" / "scripts" / "go.py", "print('hi')\n")
    return home


def make(folder: Path, toml: str = ""):
    write(folder / "agent.toml", f'name = "demo"\n{toml}')
    return manifest.load(folder)


def keys(agent) -> list[str]:
    return [i.path for i in autocontext.items(agent)]


def url(path: str, route: str = AUTO) -> str:
    return f"{route}?path={quote(path, safe='')}"


# What's listed


def test_tau_reads_every_global_file_and_skill(tmp_path, user):
    project = user / "work"
    agent = make(project / "agents" / "demo")
    assert keys(agent) == ["workspace.md", "~/.agents/AGENTS.md", "~/.agents/skills/web-search"]
    for name in ("SYSTEM.md", "APPEND_SYSTEM.md", "AGENTS.md", "skills/a-tau-skill/SKILL.md",
                 "skills/web-search/SKILL.md", "skills/not-a-skill.md", "skills/empty/x.md"):
        write(user / ".tau" / name, "x")
    write(user / "AGENTS.md", "above the project: not read")
    write(project / "AGENTS.md", "project")
    write(project / "agents" / "AGENTS.md", "agents")
    write(agent.path / "AGENTS.md", "the agent's own")
    write(agent.path / ".tau" / "AGENTS.md", "in the agent's folder, not one of its files")
    assert "~/work/AGENTS.md" not in keys(agent)  # no project marker: only its own folder
    write(project / "pyproject.toml", "")
    found = autocontext.items(agent)
    assert [i.path for i in found] == [
        "workspace.md", "~/.tau/SYSTEM.md", "~/.tau/APPEND_SYSTEM.md", "~/.tau/AGENTS.md",
        "~/.agents/AGENTS.md", "~/work/AGENTS.md", "~/work/agents/AGENTS.md",
        "~/work/agents/demo/.tau/AGENTS.md",
        "~/.tau/skills/a-tau-skill", "~/.agents/skills/web-search"]  # ~/.agents wins
    assert [i.source for i in found] == ["tlon"] + ["global"] * 9
    assert [i.skill for i in found[-2:]] == ["a-tau-skill", "web-search"]
    write(agent.path / ".tau" / "SYSTEM.md", "replaces Tau's own")
    assert "~/.tau/SYSTEM.md" not in keys(agent)
    assert keys(agent)[1] == "~/work/agents/demo/.tau/SYSTEM.md"


def test_tau_home_elsewhere(tmp_path, user, monkeypatch):
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau"))
    write(tmp_path / "tau" / "AGENTS.md", "x")
    write(user / ".tau" / "AGENTS.md", "not Tau's folder now")
    assert keys(make(tmp_path / "a"))[:2] == ["workspace.md", str(tmp_path / "tau" / "AGENTS.md")]


def test_an_agents_own_skill_hides_a_global_one(tmp_path, user):
    write(tmp_path / "a" / ".agents" / "skills" / "web-search" / "SKILL.md", "mine")
    agent = make(tmp_path / "a", 'skills = ".agents/skills"\n')
    assert keys(agent) == ["workspace.md", "~/.agents/AGENTS.md"]


def test_one_file_is_listed_once(tmp_path, user):
    # Tau's AGENTS.md links to the shared one: listed by the name that can be edited.
    (user / ".tau").mkdir()
    (user / ".tau" / "AGENTS.md").symlink_to(user / ".agents" / "AGENTS.md")
    assert keys(make(tmp_path / "a")).count("~/.agents/AGENTS.md") == 1
    assert "~/.tau/AGENTS.md" not in keys(make(tmp_path / "a"))
    # One of the agent's own context files isn't automatic.
    agent = make(tmp_path / "a", 'context = ["~/.agents/AGENTS.md"]\n')
    assert keys(agent) == ["workspace.md", "~/.agents/skills/web-search"]


@pytest.mark.parametrize("harness", ["claude", "pi"])
def test_other_harnesses_list_only_the_note(tmp_path, user, harness):
    assert keys(make(tmp_path / "a", f'harness = "{harness}"\n')) == ["workspace.md"]
    assert keys(make(tmp_path / "a", f'harness = "{harness}"\nworkspace_prompt = false\n')) == []


def test_only_regular_files_are_listed(tmp_path, user):
    (user / ".agents" / "AGENTS.md").unlink()
    os.mkfifo(user / ".agents" / "AGENTS.md")
    (user / ".tau" / "AGENTS.md").mkdir(parents=True)
    (user / ".agents" / "skills" / "broken").symlink_to("nowhere")
    assert keys(make(tmp_path / "a")) == ["workspace.md", "~/.agents/skills/web-search"]


# On a chat


def test_auto_marks():
    def seen(digest, source="global", skill=None):
        return fingerprints.Seen((1, 2, 3, 4), digest, skill, source)

    before = {"workspace.md": seen("a", "tlon"), "~/x": seen("b"), "~/s/m": seen("c", skill="m")}
    assert fingerprints.auto(None, before) is None
    assert [e["changed"] for e in fingerprints.auto(before, None)] == [None] * 3
    now = {"workspace.md": seen("A", "tlon"), "~/s/b": seen("d", skill="b"),
           "~/s/m": seen("c", skill="m"), "~/y": seen("e")}
    assert fingerprints.auto(before, now) == [
        {"path": "workspace.md", "source": "tlon", "changed": True},
        {"path": "~/x", "source": "global", "changed": True, "removed": True},
        {"path": "~/y", "source": "global", "changed": True, "added": True},
        {"path": "~/s/b", "source": "global", "skill": "b", "changed": True, "added": True},
        {"path": "~/s/m", "source": "global", "skill": "m", "changed": False}]


def test_a_chat_lists_what_it_read_automatically(tmp_path, monkeypatch, api, user):
    note = tmp_path / "workspace.md"
    note.write_text("note")
    monkeypatch.setattr(harnesses, "WORKSPACE_PROMPT", note)
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    start = [
        {"path": "workspace.md", "source": "tlon", "changed": False},
        {"path": "~/.agents/AGENTS.md", "source": "global", "changed": False},
        {"path": "~/.agents/skills/web-search", "source": "global", "skill": "web-search",
         "changed": False}]
    assert chat["context_auto"] == start
    note.write_text("a newer note")
    write(user / ".agents" / "AGENTS.md", "Be brief.\n")
    write(user / ".agents" / "skills" / "browser" / "SKILL.md", "x")
    (user / ".agents" / "skills" / "web-search" / "SKILL.md").unlink()
    say(api, cid, "hi")
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert info["context_auto"] == [
        {"path": "workspace.md", "source": "tlon", "changed": True},
        {"path": "~/.agents/AGENTS.md", "source": "global", "changed": True},
        {"path": "~/.agents/skills/browser", "source": "global", "skill": "browser",
         "changed": True, "added": True},
        {"path": "~/.agents/skills/web-search", "source": "global", "skill": "web-search",
         "changed": True, "removed": True}]
    # They never show among the agent's own.
    assert info["context_changed"] == []
    assert info["context_read"] == [{"path": "MISSION.md", "changed": False}]
    code, data = command(api, cid, "reload")
    assert code == 200 and data["context_files"] == [{"path": "MISSION.md", "changed": False}]
    assert set(data) == {"context_files", "seconds"}
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert [(e["path"], e["changed"]) for e in info["context_auto"]] == [
        ("workspace.md", False), ("~/.agents/AGENTS.md", False),
        ("~/.agents/skills/browser", False)]


def test_failing_to_list_never_fails_a_chat(tmp_path, monkeypatch, api):
    def broken(agent):
        raise RuntimeError("no home")

    monkeypatch.setattr(autocontext, "items", broken)
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    assert chat["context_auto"] is None and chat["context_changed"] == []


def test_not_the_agents_context_in_threads_and_undo(world, user):
    files = context.ContextFiles(world_agent(world))
    for path in (user / ".agents" / "AGENTS.md", harnesses.WORKSPACE_PROMPT,
                 user / ".agents" / "skills" / "web-search" / "SKILL.md"):
        assert str(path) not in files


def world_agent(world):
    return manifest.load(world.home / "agents" / "alpha")


# Reading


def test_read(world, call, user):
    code, data = call("GET", url("workspace.md"))
    assert code == 200 and data == {
        "path": "workspace.md", "source": "tlon", "file": str(harnesses.WORKSPACE_PROMPT),
        "text": harnesses.WORKSPACE_PROMPT.read_text(), "hash": data["hash"],
        "editable": False, "link": None}
    code, data = call("GET", url("~/.agents/AGENTS.md"))
    assert code == 200 and data == {
        "path": "~/.agents/AGENTS.md", "source": "global",
        "file": str(user / ".agents" / "AGENTS.md"), "text": "Be concise.\n",
        "hash": context._hash(b"Be concise.\n"), "editable": True, "link": None}
    skill = "~/.agents/skills/web-search"
    code, data = call("GET", url(skill))  # a skill's own path: its SKILL.md
    assert code == 200 and data["path"] == f"{skill}/SKILL.md"
    assert data["file"] == str(user / ".agents/skills/web-search/SKILL.md") and data["editable"]
    code, data = call("GET", url(f"{skill}/scripts/go.py"))
    assert code == 200 and data["text"] == "print('hi')\n"
    assert data["path"] == f"{skill}/scripts/go.py"


def test_list_a_skills_folder(world, call, user):
    skill = "~/.agents/skills/web-search"
    code, data = call("GET", url(skill, f"{AUTO}/dir"))
    assert code == 200 and data["path"] == skill and data["skill"] == "web-search"
    assert [(e["name"], e["kind"], e["path"]) for e in data["entries"]] == [
        ("scripts", "dir", f"{skill}/scripts"), ("SKILL.md", "file", f"{skill}/SKILL.md")]
    code, data = call("GET", url(f"{skill}/scripts", f"{AUTO}/dir"))
    assert code == 200 and data["path"] == f"{skill}/scripts"
    assert [e["path"] for e in data["entries"]] == [f"{skill}/scripts/go.py"]
    assert call("GET", url("~/.agents/AGENTS.md", f"{AUTO}/dir"))[0] == 404
    assert call("GET", url("~/.agents/skills", f"{AUTO}/dir"))[0] == 404
    assert call("GET", url(f"{skill}/..", f"{AUTO}/dir"))[0] == 403


def test_only_what_is_listed(world, call, user, tmp_path):
    write(user / "secret.txt", "secret")
    write(user / ".agents" / "notes.md", "not read at start")
    write(user / ".agents" / "skills" / "loose.md", "not a skill")
    skill = "~/.agents/skills/web-search"
    (user / ".agents" / "skills" / "web-search" / "out.txt").symlink_to(user / "secret.txt")
    (user / ".agents" / "skills" / "web-search" / "up").symlink_to(user)
    os.link(user / "secret.txt", user / ".agents" / "skills" / "web-search" / "hard.txt")
    write(user / ".agents" / "skills" / "web-search" / ".git" / "config", "token")
    os.mkfifo(user / ".agents" / "skills" / "web-search" / "pipe")
    for path, expected in {
            "": 404, "~": 404, "~/secret.txt": 404, str(user / "secret.txt"): 404,
            "~/.agents/notes.md": 404, "~/.agents/skills/loose.md": 404,
            str(user / ".agents" / "AGENTS.md"): 404,  # not its key
            "~/.agents/AGENTS.md/../../secret.txt": 404, "~/.agents/../secret.txt": 404,
            "~/.agents/AGENTS.md\0": 404, f"{skill}-other/SKILL.md": 404,
            "AGENTS.md": 404, "../AGENTS.md": 404,  # the agent's own have their own routes
            f"{skill}/../../../secret.txt": 403, f"{skill}/{user / 'secret.txt'}": 403,
            f"{skill}/out.txt": 403, f"{skill}/up/secret.txt": 403, f"{skill}/hard.txt": 403,
            f"{skill}/.git/config": 403, f"{skill}/pipe": 404, f"{skill}/nope": 404,
            f"{skill}/scripts": 404, f"{skill}/a\0b": 404}.items():
        for method, body in (("GET", None), ("PUT", {"text": "x", "base": "0"})):
            code, data = call(method, url(path), body)
            assert code in (403, 404) and "secret" not in data.get("text", ""), (path, data)
            assert code == expected, (method, path, data)
            assert data["reason"] and str(tmp_path) not in data["error"]
    assert (user / "secret.txt").read_text() == "secret"


def test_unknown_agent_and_other_harness(world, call, user):
    assert call("GET", url("workspace.md", "/agents/ghost/context/auto"))[0] == 404
    toml = world.home / "agents" / "alpha" / "agent.toml"
    toml.write_text('harness = "claude"\nworkspace_prompt = false\n' + toml.read_text())
    assert call("GET", url("workspace.md"))[0] == 404
    assert call("GET", url("~/.agents/AGENTS.md"))[0] == 404


def test_large_and_binary_files_are_read_only(world, call, user):
    file = user / ".agents" / "AGENTS.md"
    file.write_bytes(b"a" * (context.MAX_TEXT + 1))
    code, data = call("GET", url("~/.agents/AGENTS.md"))
    assert code == 200 and len(data["text"]) == context.MAX_TEXT
    assert data["hash"] is None and data["editable"] is False
    file.write_bytes(b"caf\xe9")
    code, data = call("GET", url("~/.agents/AGENTS.md"))
    assert code == 200 and data["text"] == "caf\ufffd" and data["editable"] is False
    code, data = call("PUT", url("~/.agents/AGENTS.md"), {"text": "x", "base": data["hash"]})
    assert (code, data["reason"]) == (403, "read_only") and file.read_bytes() == b"caf\xe9"


# Saving


def save(call, path, text, base=None):
    base = base or call("GET", url(path))[1]["hash"]
    return call("PUT", url(path), {"text": text, "base": base})


def test_save(world, call, user):
    git(user / ".agents", "init", "-q")
    git(user / ".agents", "add", ".")
    git(user / ".agents", "commit", "-q", "-m", "mine")
    before, tlon_head = head(user / ".agents"), head(world.home)
    file = user / ".agents" / "AGENTS.md"
    file.chmod(0o640)
    assert save(call, "~/.agents/AGENTS.md", "Be brief: é\n") == (200, {
        "path": "~/.agents/AGENTS.md", "hash": context._hash("Be brief: é\n".encode()),
        "commit": None})
    assert file.read_text() == "Be brief: é\n" and file.stat().st_mode & 0o777 == 0o640
    code, data = save(call, "~/.agents/skills/web-search/scripts/go.py", "print('yo')\n")
    assert code == 200 and data["path"] == "~/.agents/skills/web-search/scripts/go.py"
    # Written, never committed, and nothing left behind.
    assert head(user / ".agents") == before and head(world.home) == tlon_head
    assert status(user / ".agents").split() == ["M", "AGENTS.md", "M",
                                                "skills/web-search/scripts/go.py"]
    assert not list(user.rglob(".tlon-write-*"))
    # No new files.
    assert call("PUT", url("~/.agents/skills/web-search/new.md"),
                {"text": "x", "base": "0"})[0] == 404


def test_save_checks_its_base_and_body(world, call, user):
    path, file = "~/.agents/AGENTS.md", user / ".agents" / "AGENTS.md"
    base = call("GET", url(path))[1]["hash"]
    file.write_text("someone else's\n")
    code, data = save(call, path, "mine\n", base)
    assert (code, data["reason"], data["changed_by"]) == (409, "changed", None)
    assert data["hash"] == context._hash(b"someone else's\n")
    assert file.read_text() == "someone else's\n"
    for body in ({}, {"text": "x"}, {"text": 3, "base": "x"}, {"text": "\ud800", "base": "x"},
                 {"text": "a" * (context.MAX_TEXT + 1), "base": "x"}):
        assert call("PUT", url(path), body)[0] == 400, body
    stamp = file.stat().st_mtime_ns
    assert save(call, path, "someone else's\n")[0] == 200  # the same text: nothing written
    assert file.stat().st_mtime_ns == stamp


def test_a_full_size_global_file_can_be_saved(world, call, user):
    path, file = "~/.agents/AGENTS.md", user / ".agents" / "AGENTS.md"
    file.write_bytes(b"\x01" * context.MAX_TEXT)  # 6 bytes each in JSON
    data = call("GET", url(path))[1]
    assert data["editable"] is True
    new = "b" + data["text"][1:]
    code, answer = save(call, path, new, data["hash"])
    assert code == 200, answer
    assert file.read_text() == new


def test_only_files_really_in_agents_are_editable(world, call, user, tmp_path):
    dotfiles = tmp_path / "dotfiles"
    write(dotfiles / "AGENTS.md", "linked\n")
    write(dotfiles / "pdf" / "SKILL.md", "# PDF\n")
    write(user / ".tau" / "AGENTS.md", "tau's\n")
    write(user / ".tau" / "skills" / "mine" / "SKILL.md", "tau's\n")
    write(world.home / "AGENTS.md", "above the agent\n")
    (user / ".agents" / "AGENTS.md").unlink()
    (user / ".agents" / "AGENTS.md").symlink_to(dotfiles / "AGENTS.md")
    (user / ".agents" / "skills" / "pdf").symlink_to(dotfiles / "pdf")
    (user / ".agents" / "skills" / "tau").symlink_to(user / ".tau" / "skills" / "mine")
    links = {"workspace.md": None, "~/.tau/AGENTS.md": None, "~/.tau/skills/mine": None,
             str(world.home / "AGENTS.md"): None,
             "~/.agents/AGENTS.md": str(dotfiles / "AGENTS.md"),
             "~/.agents/skills/pdf": str(dotfiles / "pdf"),
             "~/.agents/skills/pdf/SKILL.md": str(dotfiles / "pdf")}
    for path, link in links.items():
        code, data = call("GET", url(path))
        assert code == 200, (path, data)
        assert data["editable"] is False, path
        assert data["link"] == (os.path.realpath(link) if link else None), path
        code, answer = save(call, path, "changed", data["hash"])
        assert (code, answer["reason"]) == (403, "read_only"), path
        assert call("GET", url(path))[1]["text"] == data["text"]
    # Listed once, by the name in Tau's folder that isn't a link.
    assert call("GET", url("~/.agents/skills/tau"))[0] == 404


def test_a_linked_agents_folder_is_still_the_users(world, call, user, tmp_path):
    (user / ".agents").rename(tmp_path / "dotfiles")
    (user / ".agents").symlink_to(tmp_path / "dotfiles")
    code, data = call("GET", url("~/.agents/AGENTS.md"))
    assert code == 200 and data["editable"] is True and data["link"] is None
    assert save(call, "~/.agents/AGENTS.md", "new\n")[0] == 200
    assert (tmp_path / "dotfiles" / "AGENTS.md").read_text() == "new\n"
    # Unless it leads into Tau's folder.
    (user / ".agents").unlink()
    (tmp_path / "dotfiles").rename(user / ".tau")
    (user / ".agents").symlink_to(user / ".tau")
    listed = [i.path for i in autocontext.items(world_agent(world)) if i.source == "global"]
    assert listed
    for path in listed:
        assert call("GET", url(path))[1]["editable"] is False


def test_a_file_swapped_after_listing(world, user, tmp_path, monkeypatch):
    agent = world_agent(world)
    file = user / ".agents" / "AGENTS.md"
    listed = autocontext.items(agent)
    monkeypatch.setattr(autocontext, "items", lambda agent: listed)
    file.unlink()
    os.mkfifo(file)  # never blocks
    with pytest.raises(autocontext.skills.NotFound):
        autocontext.read(agent, "~/.agents/AGENTS.md")
    folder = user / ".agents" / "skills" / "web-search"
    write(tmp_path / "elsewhere" / "SKILL.md", "secret")
    (folder / "SKILL.md").unlink()
    (folder / "SKILL.md").symlink_to(tmp_path / "elsewhere" / "SKILL.md")
    with pytest.raises(autocontext.skills.Outside):
        autocontext.read(agent, "~/.agents/skills/web-search")


def test_a_swap_while_saving_writes_nowhere_else(world, user, tmp_path, monkeypatch):
    agent = world_agent(world)
    folder, elsewhere = user / ".agents" / "skills" / "web-search", tmp_path / "elsewhere"
    write(elsewhere / "SKILL.md", "# Web search\n")
    body = {"text": "new", "base": context._hash(b"# Web search\n")}
    replace = autocontext._replace

    def swap_folder(real, *args):
        folder.rename(tmp_path / "moved")
        folder.symlink_to(elsewhere)
        replace(real, *args)

    monkeypatch.setattr(autocontext, "_replace", swap_folder)
    with pytest.raises(context.Conflict):
        autocontext.save(agent, "~/.agents/skills/web-search", body)
    folder.unlink()
    (tmp_path / "moved").rename(folder)

    def swap_file(real, *args):
        real.unlink()
        real.symlink_to(elsewhere / "SKILL.md")
        replace(real, *args)

    monkeypatch.setattr(autocontext, "_replace", swap_file)
    with pytest.raises(context.Conflict):
        autocontext.save(agent, "~/.agents/skills/web-search", body)
    assert (elsewhere / "SKILL.md").read_text() == "# Web search\n"
    assert not list(tmp_path.rglob(".tlon-write-*"))


def test_a_failed_write_keeps_the_file(world, call, user, monkeypatch, tmp_path):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device", str(tmp_path))

    base = call("GET", url("~/.agents/AGENTS.md"))[1]["hash"]
    monkeypatch.setattr(autocontext.os, "fchmod", full)
    code, data = save(call, "~/.agents/AGENTS.md", "new", base)
    assert (code, data["reason"]) == (500, "failed") and str(tmp_path) not in data["error"]
    assert (user / ".agents" / "AGENTS.md").read_text() == "Be concise.\n"
    assert not list(user.rglob(".tlon-write-*"))
