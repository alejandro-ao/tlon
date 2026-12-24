"""Context files' history, diffs, edits and undo (`context.py`) and their API routes.

Every test builds its own repositories under tmp_path: a shared home repository with two
agents, a root USER.md that one agent links to, a skill linked from a second repository, and a
bare remote to push to. TLON_HOME and HOME point there (see conftest.py)."""

import http.client
import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tlon import context, paths, registry, server

TOKEN = "secret-token"
MEMORY = "# Memory\n" + "".join(f"- line {i}\n" for i in range(1, 9))


def git(cwd: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(cwd: Path, message: str, date: str, *body: str) -> str:
    git(cwd, "add", "-A")
    args = ["commit", "-q", "-m", message]
    for paragraph in body:
        args += ["-m", paragraph]
    git(cwd, *args, date=date)
    return git(cwd, "rev-parse", "HEAD")


def write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = paths.home()
    assert home.is_relative_to(tmp_path)  # never the real ~/.tlon
    root = git(home, "rev-list", "--max-parents=0", "HEAD")

    other = tmp_path / "ledger-repo"
    write(other / "skills" / "ledger" / "SKILL.md",
          "---\nname: ledger\ndescription: Search what was published\n---\n# Ledger\n")
    git(other, "init", "-q")
    l1 = commit(other, "Add ledger", "2026-11-01T10:00:00+00:00")
    write(other / "skills" / "ledger" / "SKILL.md",
          "---\nname: ledger\ndescription: Search what was published\n---\n# Ledger\nMore.\n")
    l2 = commit(other, "Ledger: more", "2026-11-02T10:00:00+00:00")

    alpha, beta = home / "agents" / "alpha", home / "agents" / "beta"
    write(alpha / "agent.toml", 'name = "alpha"\ncontext = ["MISSION.md", "USER.md", '
          '"MEMORY.md"]\nskills = ".agents/skills"\n')
    write(alpha / "MISSION.md", "# Mission\nWrite posts.\n")
    write(alpha / "NOTES.md", MEMORY)
    (alpha / "USER.md").symlink_to("../../USER.md")
    skills = alpha / ".agents" / "skills"
    write(skills / "writing" / "SKILL.md",
          "---\nname: writing\ndescription: >\n  Write posts\n  in my voice\n---\n# Writing\n")
    (skills / "ledger").symlink_to(other / "skills" / "ledger")
    (skills / "dreaming").symlink_to("../../../../shared/skills/dreaming")
    write(beta / "agent.toml", 'name = "beta"\ncontext = ["MEMORY.md"]\n')
    write(beta / "MEMORY.md", "beta memory\n")
    c1 = commit(home, "alpha: create agents", "2026-12-01T10:00:00+00:00")
    git(home, "mv", "agents/alpha/NOTES.md", "agents/alpha/MEMORY.md")
    c1b = commit(home, "alpha: rename notes", "2026-12-01T11:00:00+00:00")

    write(alpha / "MEMORY.md", MEMORY.replace("- line 2\n", "- line two\n"))
    write(home / "USER.md", (home / "USER.md").read_text() + "Likes short posts.\n")
    write(skills / "writing" / "SKILL.md", (skills / "writing" / "SKILL.md").read_text()
          + "Keep it short.\n")
    write(beta / "MEMORY.md", "beta memory\nbeta learned something\n")
    c2 = commit(home, "DREAM(alpha): tidy memory", "2026-12-02T07:00:00+00:00",
                "- MEMORY.md: tidy")
    write(alpha / "MEMORY.md", (alpha / "MEMORY.md").read_text() + "- line 9\n")
    c3 = commit(home, "alpha: record results", "2026-12-03T09:00:00+00:00")
    write(beta / "MEMORY.md", "beta memory\nbeta again\n")
    cb = commit(home, "beta: note", "2026-12-03T10:00:00+00:00")

    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(home, "remote", "add", "origin", str(remote))
    git(home, "push", "-q", "-u", "origin", "HEAD")

    paths.runs_file().write_text("\n".join(json.dumps(e) for e in [
        {"event": "start", "run_id": "run-dream", "agent": "alpha",
         "started_at": "2026-12-02T06:59:00+00:00"},
        {"event": "end", "run_id": "run-dream", "ended_at": "2026-12-02T07:05:00+00:00",
         "exit_code": 0},
        {"event": "start", "run_id": "run-beta", "agent": "beta",
         "started_at": "2026-12-02T06:58:00+00:00"},
        {"event": "end", "run_id": "run-beta", "ended_at": "2026-12-02T07:10:00+00:00",
         "exit_code": 0},
    ]) + "\n")
    return SimpleNamespace(home=home, alpha=alpha, beta=beta, other=other, remote=remote,
                           root=root, l1=l1, l2=l2, c1=c1, c1b=c1b, c2=c2, c3=c3, cb=cb,
                           agent=lambda: registry.get("alpha"))


def status(repo: Path) -> str:
    return subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


# Reading


def test_overview(world):
    data = context.overview(world.agent())
    assert data["git"] is True
    files = {f["path"]: f for f in data["files"]}
    assert list(files) == ["MISSION.md", "USER.md", "MEMORY.md", "skills/dreaming/SKILL.md",
                           "skills/ledger/SKILL.md", "skills/writing/SKILL.md"]
    assert files["MISSION.md"] | {"modified": None, "last": None} == {
        "path": "MISSION.md", "kind": "context", "name": "MISSION.md",
        "description": "Mission", "bytes": 23, "modified": None, "editable": True,
        "shared": False, "link": None, "repo": str(world.home.resolve()), "last": None}
    assert files["MISSION.md"]["last"]["sha"] == world.c1
    assert files["USER.md"]["shared"] is True and files["USER.md"]["editable"] is True
    assert files["USER.md"]["last"]["sha"] == world.c2
    assert files["USER.md"]["last"]["by"] == "dream"
    last = files["MEMORY.md"]["last"]
    assert datetime.fromisoformat(last["date"]) == datetime(2026, 12, 3, 9, tzinfo=UTC)
    assert last == {
        "sha": world.c3, "short": world.c3[:7], "date": last["date"],
        "subject": "alpha: record results", "title": "record results", "by": "agent",
        "added": 1, "removed": 0}
    ledger = files["skills/ledger/SKILL.md"]
    assert ledger["kind"] == "skill" and ledger["name"] == "ledger"
    assert ledger["description"] == "Search what was published"
    assert ledger["link"] == str((world.other / "skills" / "ledger").resolve())
    assert ledger["editable"] is False and ledger["shared"] is False
    assert ledger["repo"] == str(world.other.resolve())
    assert ledger["last"]["sha"] == world.l2
    assert files["skills/dreaming/SKILL.md"]["shared"] is True
    assert files["skills/dreaming/SKILL.md"]["link"] is None
    assert files["skills/writing/SKILL.md"]["description"] == "Write posts in my voice"

    dream = data["last_dream"]
    assert dream["sha"] == world.c2 and dream["by"] == "dream"
    assert sorted(dream["files"], key=lambda f: f["path"]) == [
        {"path": "MEMORY.md", "added": 1, "removed": 1},
        {"path": "USER.md", "added": 1, "removed": 0},
        {"path": "skills/writing/SKILL.md", "added": 1, "removed": 0}]
    assert (dream["added"], dream["removed"]) == (3, 1)  # beta's change doesn't count


def test_read_file_has_hash_and_flags(world):
    data = context.read(world.agent(), "USER.md")
    import hashlib

    assert data["text"] == (world.home / "USER.md").read_text()
    assert data["hash"] == hashlib.sha256((world.home / "USER.md").read_bytes()).hexdigest()
    assert (data["editable"], data["shared"], data["link"]) == (True, True, None)
    ledger = context.read(world.agent(), "skills/ledger/SKILL.md")
    assert ledger["editable"] is False and ledger["link"].endswith("skills/ledger")
    with pytest.raises(context.NotFound):
        context.read(world.agent(), "agent.toml")


def test_by_classification(world):
    assert context._by({"subject": "DREAM(alpha): x", "body": ""}) == "dream"
    assert context._by({"subject": "alpha: x", "body": "why\n\nEdited-in: tlon-app\n"}) == "you"
    assert context._by({"subject": "alpha: x", "body": "Edited-in: tlon-app-ish"}) == "agent"
    assert context._by({"subject": "alpha: DREAM(x)", "body": ""}) == "agent"
    agent = world.agent()
    text = (world.alpha / "MISSION.md").read_text()
    context.save(agent, "MISSION.md", {"text": text + "More.\n", "message": "tweak",
                                       "base": context._hash(text.encode())})
    by = {kind: [c["subject"] for c in context.commits(agent, 20, kind)["commits"]]
          for kind in ("dream", "you", "agent")}
    assert by == {"dream": ["DREAM(alpha): tidy memory"], "you": ["alpha: tweak"],
                  "agent": ["alpha: record results", "alpha: rename notes",
                            "alpha: create agents", "Create tlon home"]}
    everything = context.commits(agent, 2)["commits"]
    assert [c["subject"] for c in everything] == ["alpha: tweak", "alpha: record results"]
    with pytest.raises(context.Invalid):
        context.commits(agent, 20, "robot")


def test_context_only_commits_and_titles(world, call):
    write(world.alpha / "drafts" / "post.md", "a draft\n")
    work = commit(world.home, "alpha: draft a post", "2026-12-04T09:00:00+00:00")
    write(world.alpha / ".agents" / "skills" / "writing" / "notes.md", "a skill note\n")
    skill = commit(world.home, "alpha: skill note", "2026-12-05T09:00:00+00:00")
    code, data = call("GET", "/agents/alpha/commits?context=1&limit=50")
    assert code == 200
    shas = [c["sha"] for c in data["commits"]]
    assert work not in shas and skill in shas  # any file in a skill's folder counts
    assert shas[:3] == [skill, world.c3, world.c2]
    titles = {c["sha"]: c["title"] for c in data["commits"]}
    assert titles[world.c2] == "tidy memory" and titles[world.c3] == "record results"
    code, data = call("GET", "/agents/alpha/commits?limit=50")
    assert work in [c["sha"] for c in data["commits"]]
    code, data = call("GET", "/agents/alpha/commits?context=1&by=dream")
    assert [c["sha"] for c in data["commits"]] == [world.c2]
    assert call("GET", "/agents/alpha/commits?context=2")[0] == 400
    assert context.title("DREAM(alpha): x: y", "alpha") == "x: y"
    assert context.title("Create tlon home", "alpha") == "Create tlon home"
    assert context.title("beta: theirs", "alpha") == "beta: theirs"


def test_history_follows_renames_symlinks_and_linked_repos(world):
    agent = world.agent()
    memory = context.history(agent, "MEMORY.md", 50)
    assert memory["path"] == "MEMORY.md"
    assert [(c["sha"], c["added"], c["removed"]) for c in memory["commits"]] == [
        (world.c3, 1, 0), (world.c2, 1, 1), (world.c1b, 0, 0), (world.c1, 9, 0)]
    assert [c["sha"] for c in context.history(agent, "MEMORY.md", 1)["commits"]] == [world.c3]
    user = context.history(agent, "USER.md", 50)["commits"]
    assert [c["sha"] for c in user] == [world.c2, world.root]
    ledger = context.history(agent, "skills/ledger/SKILL.md", 50)["commits"]
    assert [(c["sha"], c["subject"], c["by"]) for c in ledger] == [
        (world.l2, "Ledger: more", "agent"), (world.l1, "Add ledger", "agent")]
    with pytest.raises(context.NotFound):
        context.history(agent, "beta/MEMORY.md", 50)


def test_commit_detail_only_has_the_agents_files(world):
    data = context.commit(world.agent(), world.c2[:7])
    assert data["sha"] == world.c2 and data["parent"] == world.c1b
    assert data["body"] == "- MEMORY.md: tidy" and data["run_id"] == "run-dream"
    assert (data["by"], data["added"], data["removed"]) == ("dream", 3, 1)
    files = {f["path"]: f for f in data["files"]}
    assert set(files) == {"MEMORY.md", "USER.md", "skills/writing/SKILL.md"}
    memory = files["MEMORY.md"]
    assert memory["context"] is True and memory["change"] == "modified"
    assert memory["binary"] is False and memory["diff_truncated"] is False
    assert memory["diff"] == ["@@ -1,6 +1,6 @@", " # Memory", " - line 1", "-- line 2",
                              "+- line two", " - line 3", " - line 4", " - line 5"]
    assert [c["sha"] for c in memory["changed_since"]] == [world.c3]
    assert set(memory["changed_since"][0]) == {"sha", "short", "date", "subject", "title",
                                                  "by"}
    assert files["USER.md"]["changed_since"] == []

    first = context.commit(world.agent(), world.c1)
    assert first["run_id"] is None
    paths_ = {f["path"]: f["change"] for f in first["files"]}
    assert paths_["NOTES.md"] == "added" and "agent.toml" in paths_
    assert paths_["USER.md"] == "added"  # the symlink, as a file of the agent's folder
    assert not any("beta" in p for p in paths_)
    renamed = context.commit(world.agent(), world.c1b)["files"]
    assert [(f["path"], f["change"]) for f in renamed] == [("MEMORY.md", "renamed")]
    root = context.commit(world.agent(), world.root)
    assert root["parent"] is None
    # The shared dreaming skill, a symlink in the agent's skills, is named as its context path.
    assert [f["path"] for f in root["files"]] == ["USER.md", "skills/dreaming/SKILL.md"]

    for unknown in (world.cb, "deadbeef", "HEAD", "--all"):
        with pytest.raises(context.NotFound):
            context.commit(world.agent(), unknown)


def test_commit_detail_from_a_linked_repo_and_truncation(world, monkeypatch):
    data = context.commit(world.agent(), world.l2)
    assert [f["path"] for f in data["files"]] == ["skills/ledger/SKILL.md"]
    assert data["files"][0]["diff"][-1] == "+More."
    monkeypatch.setattr(context, "DIFF_LINES", 2)
    cut = context.commit(world.agent(), world.c2)["files"][1]
    assert len(cut["diff"]) == 2 and cut["diff_truncated"] is True


# Diff and merge


def test_diff_dry_run_writes_nothing(world):
    file = world.alpha / "MISSION.md"
    before = file.read_bytes()
    data = context.preview(world.agent(), "MISSION.md",
                           {"text": "# Mission\nWrite good posts.\nDaily.\n"})
    assert data == {"diff": ["@@ -1,2 +1,3 @@", " # Mission", "-Write posts.",
                             "+Write good posts.", "+Daily."],
                    "added": 2, "removed": 1, "hash": context._hash(before)}
    assert file.read_bytes() == before and status(world.home) == ""
    with pytest.raises(context.Invalid):
        context.preview(world.agent(), "MISSION.md", {"text": 3})


def test_merge(world):
    base = (world.alpha / "MEMORY.md").read_text()
    mine = base.replace("- line 1\n", "- line one\n")
    write(world.alpha / "MEMORY.md", base + "- line 10\n")  # the agent wrote meanwhile
    data = context.merge(world.agent(), "MEMORY.md", {"base": base, "text": mine})
    assert data["conflicts"] == 0
    assert data["text"] == mine + "- line 10\n"
    assert data["hash"] == context._hash((world.alpha / "MEMORY.md").read_bytes())

    clash = base.replace("- line 9\n", "- line nine\n")
    data = context.merge(world.agent(), "MEMORY.md", {"base": base, "text": clash})
    assert data["conflicts"] == 1
    assert "<<<<<<< yours\n- line nine\n=======\n- line 9\n- line 10\n>>>>>>> saved\n" \
        in data["text"]


# Save


def _save(world, path, text, message="update", **extra):
    file = Path(context.Scope(world.agent()).entry(path).real)
    body = {"text": text, "message": message, "base": context._hash(file.read_bytes()), **extra}
    return context.save(world.agent(), path, body)


def test_save_commits_only_that_file(world):
    write(world.beta / "MEMORY.md", "beta is mid-run\n")  # another agent's staged work
    git(world.home, "add", "agents/beta/MEMORY.md")
    write(world.alpha / "MISSION.md", "# Mission\nunsaved by the agent\n")  # unstaged
    text = (world.alpha / "MEMORY.md").read_text() + "- from the app\n"
    (world.alpha / "MEMORY.md").chmod(0o600)
    data = _save(world, "MEMORY.md", text, "alpha: add a line")
    assert data["path"] == "MEMORY.md" and data["pushed"] is False and data["push_error"] is None
    assert data["hash"] == context._hash(text.encode())
    assert data["commit"] == {"sha": head(world.home), "short": data["commit"]["short"],
                              "date": data["commit"]["date"], "subject": "alpha: add a line",
                              "title": "add a line", "by": "you", "added": 1, "removed": 0}
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == \
        "agents/alpha/MEMORY.md"
    assert git(world.home, "log", "-1", "--format=%B").endswith("Edited-in: tlon-app")
    assert (world.alpha / "MEMORY.md").read_text() == text
    assert (world.alpha / "MEMORY.md").stat().st_mode & 0o777 == 0o600
    assert sorted(status(world.home).splitlines()) == [" M agents/alpha/MISSION.md",
                                                       "M  agents/beta/MEMORY.md"]


def test_save_prefix_noop_and_symlink(world):
    data = _save(world, "MISSION.md", "# Mission\nNew.\n", "fix typo")
    assert data["commit"]["subject"] == "alpha: fix typo"
    data = _save(world, "MISSION.md", "# Mission\nNew.\n", "again")
    assert data == {"path": "MISSION.md", "hash": context._hash(b"# Mission\nNew.\n"),
                    "commit": None, "pushed": False, "push_error": None}

    user = world.home / "USER.md"
    data = _save(world, "USER.md", user.read_text() + "From the app.\n", "note in USER.md")
    assert (world.alpha / "USER.md").is_symlink()
    assert user.read_text().endswith("From the app.\n")
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == "USER.md"
    assert data["commit"]["subject"] == "alpha: note in USER.md"


def test_save_refusals(world, monkeypatch):
    agent = world.agent()
    good = context._hash((world.alpha / "MEMORY.md").read_bytes())
    with pytest.raises(context.Conflict) as exc:
        context.save(agent, "MEMORY.md", {"text": "x", "message": "m", "base": "0" * 64})
    assert str(exc.value) == "MEMORY.md changed since you opened it"
    assert exc.value.extra["hash"] == good
    assert exc.value.extra["changed_by"]["sha"] == world.c3
    for body in ({"text": 1, "message": "m", "base": good},
                 {"text": "x", "message": " ", "base": good},
                 {"text": "x", "base": good},
                 {"text": "x", "message": "m"},
                 {"text": "x", "message": "m", "base": good, "push": "yes"},
                 {"text": "x" * (context.MAX_TEXT + 1), "message": "m", "base": good}):
        with pytest.raises(context.Invalid):
            context.save(agent, "MEMORY.md", body)
    ledger = world.other / "skills" / "ledger" / "SKILL.md"
    with pytest.raises(context.Invalid, match="linked"):
        context.save(agent, "skills/ledger/SKILL.md",
                     {"text": "x", "message": "m", "base": context._hash(ledger.read_bytes())})
    assert head(world.home) == world.cb and status(world.home) == ""


def test_save_pushes(world):
    data = _save(world, "MISSION.md", "# Mission\nPushed.\n", "push it", push=True)
    assert data["pushed"] is True and data["push_error"] is None
    assert git(world.remote, "rev-parse", "HEAD") == data["commit"]["sha"]

    git(world.home, "remote", "set-url", "origin", str(world.home.parent / "missing.git"))
    data = _save(world, "MISSION.md", "# Mission\nNot pushed.\n", "push fails", push=True)
    assert data["pushed"] is False and data["push_error"]
    assert data["commit"]["sha"] == head(world.home)  # committed all the same


def test_save_waits_for_index_lock(world, monkeypatch):
    lock = world.home / ".git" / "index.lock"
    lock.write_text("")
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.2)
    before = (world.alpha / "MISSION.md").read_bytes()
    with pytest.raises(context.Busy):
        _save(world, "MISSION.md", "# Mission\nlocked\n")
    assert lock.exists()  # never deleted
    assert (world.alpha / "MISSION.md").read_bytes() == before and head(world.home) == world.cb

    monkeypatch.setattr(context, "LOCK_TIMEOUT", 5)
    threading.Timer(0.3, lock.unlink).start()
    data = _save(world, "MISSION.md", "# Mission\nunlocked\n")
    assert data["commit"]["sha"] == head(world.home)


# Revert


def test_revert_whole_commit_and_redo(world):
    agent = world.agent()
    memory = world.alpha / "MEMORY.md"
    data = context.revert(agent, world.c2, {"reason": "too much"})
    assert data["reverted"] == world.c2 and data["pushed"] is False
    assert sorted(data["files"]) == ["MEMORY.md", "USER.md", "skills/writing/SKILL.md"]
    assert data["commit"]["subject"] == f"alpha: undo “DREAM(alpha): tidy memory” ({world.c2[:7]})"
    assert data["commit"]["by"] == "you" and data["commit"]["sha"] == head(world.home)
    assert (data["commit"]["added"], data["commit"]["removed"]) == (1, 3)
    assert git(world.home, "log", "-1", "--format=%b") == \
        f"too much\n\nReverts: {world.c2}\nEdited-in: tlon-app"
    assert memory.read_text() == MEMORY + "- line 9\n"  # c3's later line stays
    assert "Likes short posts." not in (world.home / "USER.md").read_text()
    assert (world.beta / "MEMORY.md").read_text() == "beta memory\nbeta again\n"
    assert status(world.home) == ""

    redo = context.revert(agent, data["commit"]["sha"], {})
    assert memory.read_text() == MEMORY.replace("- line 2\n", "- line two\n") + "- line 9\n"
    assert "Likes short posts." in (world.home / "USER.md").read_text()
    assert redo["commit"]["subject"].startswith("alpha: undo “alpha: undo “DREAM(alpha)")


def test_revert_one_path(world):
    data = context.revert(world.agent(), world.c2, {"paths": ["USER.md"]})
    assert data["files"] == ["USER.md"]
    assert data["commit"]["subject"].endswith(f"({world.c2[:7]}) in USER.md")
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == "USER.md"
    assert "line two" in (world.alpha / "MEMORY.md").read_text()
    with pytest.raises(context.Invalid):
        context.revert(world.agent(), world.c2, {"paths": ["MISSION.md"]})
    with pytest.raises(context.Invalid):
        context.revert(world.agent(), world.c2, {"paths": "USER.md"})


def test_revert_overlap_and_dirty_files_change_nothing(world):
    memory = world.alpha / "MEMORY.md"
    write(memory, memory.read_text().replace("- line two\n", "- line 2, again\n"))
    later = commit(world.home, "alpha: rewrite line 2", "2026-12-04T09:00:00+00:00")
    write(world.beta / "MEMORY.md", "staged by beta\n")
    git(world.home, "add", "-A")
    before = (status(world.home), memory.read_bytes(), (world.home / "USER.md").read_bytes())
    with pytest.raises(context.Conflict) as exc:
        context.revert(world.agent(), world.c2, {})
    assert str(exc.value) == ("Later changes to MEMORY.md overlap this one; edit the file "
                              "instead")
    assert exc.value.extra == {"reason": "overlap", "files": ["MEMORY.md"]}
    after = (status(world.home), memory.read_bytes(), (world.home / "USER.md").read_bytes())
    assert after == before and head(world.home) == later

    write(world.home / "USER.md", "edited by hand\n")
    with pytest.raises(context.Conflict, match="uncommitted") as exc:
        context.revert(world.agent(), world.c2, {"paths": ["USER.md"]})
    assert exc.value.extra == {"reason": "uncommitted", "files": ["USER.md"]}
    assert (world.home / "USER.md").read_text() == "edited by hand\n"
    assert head(world.home) == later


def test_revert_refusals(world):
    agent = world.agent()
    with pytest.raises(context.Invalid, match="first commit"):
        context.revert(agent, world.root, {})
    with pytest.raises(context.Invalid, match="linked"):
        context.revert(agent, world.l2, {})
    with pytest.raises(context.NotFound):
        context.revert(agent, world.cb, {})
    git(world.home, "checkout", "-q", "-b", "side")
    write(world.alpha / "MISSION.md", "# Mission\nside\n")
    commit(world.home, "alpha: side", "2026-12-05T09:00:00+00:00")
    git(world.home, "checkout", "-q", "-")
    write(world.alpha / "MEMORY.md", "main\n")
    commit(world.home, "alpha: main", "2026-12-05T10:00:00+00:00")
    git(world.home, "merge", "-q", "--no-edit", "side", date="2026-12-05T11:00:00+00:00")
    with pytest.raises(context.Invalid, match="merge"):
        context.revert(agent, head(world.home), {})
    assert status(world.home) == ""


def test_revert_waits_for_index_lock(world, monkeypatch):
    lock = world.home / ".git" / "index.lock"
    lock.write_text("")
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.2)
    with pytest.raises(context.Busy):
        context.revert(world.agent(), world.c2, {})
    assert lock.exists() and head(world.home) == world.cb
    assert "line two" in (world.alpha / "MEMORY.md").read_text()


def test_revert_symlinks_deletions_and_failed_commits(world, monkeypatch):
    agent = world.agent()
    write(world.alpha / "notes" / "extra.md", "extra\n")
    (world.alpha / "link.md").symlink_to("MISSION.md")
    commit(world.home, "alpha: add extra", "2026-12-05T09:00:00+00:00")
    (world.alpha / "notes" / "extra.md").unlink()
    (world.alpha / "link.md").unlink()
    (world.alpha / "link.md").symlink_to("MEMORY.md")
    change = commit(world.home, "alpha: drop extra", "2026-12-05T10:00:00+00:00")
    files = {f["path"]: f["change"] for f in context.commit(agent, change)["files"]}
    assert files == {"notes/extra.md": "deleted", "link.md": "modified"}

    before = status(world.home)
    real_advance = context._advance
    monkeypatch.setattr(context, "_advance", lambda *a: (_ for _ in ()).throw(
        context.Busy("locked")))
    with pytest.raises(context.Busy):
        context.revert(agent, change, {})
    assert status(world.home) == before == "" and head(world.home) == change
    assert not (world.alpha / "notes" / "extra.md").exists()
    assert os.readlink(world.alpha / "link.md") == "MEMORY.md"

    monkeypatch.setattr(context, "_advance", real_advance)
    data = context.revert(agent, change, {})
    assert sorted(data["files"]) == ["link.md", "notes/extra.md"]
    assert (world.alpha / "notes" / "extra.md").read_text() == "extra\n"
    assert os.readlink(world.alpha / "link.md") == "MISSION.md"
    assert status(world.home) == ""


# Outside git


def test_agent_outside_git(tmp_path, monkeypatch):
    folder = tmp_path / "loose"
    write(folder / "agent.toml", 'name = "loose"\ncontext = ["MEMORY.md"]\n')
    write(folder / "MEMORY.md", "memory\n")
    registry.add(folder)
    agent = registry.get("loose")
    data = context.overview(agent)
    assert data["git"] is False and data["last_dream"] is None
    assert data["files"][0]["last"] is None and data["files"][0]["repo"] is None
    assert data["files"][0]["editable"] is True
    assert context.history(agent, "MEMORY.md", 50)["commits"] == []
    assert context.commits(agent, 20) == {"commits": []}
    saved = context.save(agent, "MEMORY.md", {"text": "new\n", "message": "m",
                                              "base": context._hash(b"memory\n")})
    assert saved["commit"] is None and (folder / "MEMORY.md").read_text() == "new\n"
    with pytest.raises(context.NotFound):
        context.commit(agent, "abcdef1")
    with pytest.raises(context.NotFound):
        context.revert(agent, "abcdef1", {})


def test_agent_that_is_its_own_repo(tmp_path, monkeypatch):
    folder = tmp_path / "solo"
    write(folder / "agent.toml", 'name = "solo"\ncontext = ["MEMORY.md"]\n')
    write(folder / "MEMORY.md", "memory\n")
    git(folder, "init", "-q")
    first = commit(folder, "solo: start", "2026-12-01T10:00:00+00:00")
    registry.add(folder)
    agent = registry.get("solo")
    assert context.overview(agent)["files"][0]["last"]["sha"] == first
    saved = context.save(agent, "MEMORY.md", {"text": "more\n", "message": "solo: edit",
                                              "base": context._hash(b"memory\n")})
    listed = context.commits(agent, 20)["commits"]
    assert [c["subject"] for c in listed] == ["solo: edit", "solo: start"]
    assert listed[0]["files"] == [{"path": "MEMORY.md", "added": 1, "removed": 1}]
    undo = context.revert(agent, saved["commit"]["sha"], {"paths": ["MEMORY.md"]})
    assert undo["files"] == ["MEMORY.md"] and (folder / "MEMORY.md").read_text() == "memory\n"


# Review regressions


def _sha(world, path: str) -> str:
    return context._hash((world.alpha / path).read_bytes())


def test_undo_never_writes_through_a_symlinked_folder(world, tmp_path):
    """A vendored skill folder later replaced by a symlink to another repository: undoing
    that must not write into the other repository."""
    skills = world.alpha / ".agents" / "skills"
    write(skills / "led" / "SKILL.md", "vendored\n")
    write(skills / "led" / "extra.md", "extra\n")
    commit(world.home, "alpha: vendor led", "2026-12-05T09:00:00+00:00")
    ext = tmp_path / "ext"
    write(ext / "led" / "SKILL.md", "EXTERNAL\n")
    git(ext, "init", "-q")
    commit(ext, "ext", "2026-12-05T09:00:00+00:00")
    import shutil

    shutil.rmtree(skills / "led")
    (skills / "led").symlink_to(ext / "led")
    link = commit(world.home, "alpha: link led", "2026-12-05T10:00:00+00:00")
    for body in ({"paths": [".agents/skills/led/extra.md"]}, {}):
        with pytest.raises(context.Conflict, match="behind a symlink") as exc:
            context.revert(world.agent(), link, body)
        assert exc.value.extra["reason"] == "symlink"
    assert sorted(p.name for p in (ext / "led").iterdir()) == ["SKILL.md"]
    assert (ext / "led" / "SKILL.md").read_text() == "EXTERNAL\n"
    assert status(ext) == "" and status(world.home) == "" and head(world.home) == link


def test_writes_never_touch_the_shared_index(world, monkeypatch):
    """The commit is built in a temporary index: another agent's `git commit -- .` can't pick
    up our change, and its staged work stays staged."""
    write(world.beta / "MEMORY.md", "beta staged\n")
    git(world.home, "add", "agents/beta/MEMORY.md")
    before = status(world.home)
    real_tree = context._commit_tree
    seen = []

    def spy(*args):
        new = real_tree(*args)
        seen.append(status(world.home))  # built: nothing staged or written yet
        # The agent commits its folder meanwhile: there's nothing of ours for it to take.
        agent_commit = subprocess.run(["git", "commit", "-q", "-m", "alpha: own", "--", "."],
                                      cwd=world.alpha, capture_output=True, text=True)
        seen.append(agent_commit.returncode)
        return new

    monkeypatch.setattr(context, "_commit_tree", spy)
    context.revert(world.agent(), world.c3, {})
    assert seen == [before, 1]
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == "agents/alpha/MEMORY.md"
    assert status(world.home) == before  # beta still staged, nothing else


def test_writes_refuse_when_head_moved(world, monkeypatch):
    real_wait = context._wait_unlocked

    def interloper(repo, deadline):
        write(world.beta / "MEMORY.md", "beta commits meanwhile\n")
        git(world.home, "commit", "-q", "-am", "beta: meanwhile")
        real_wait(repo, deadline)

    monkeypatch.setattr(context, "_wait_unlocked", interloper)
    text = (world.alpha / "MISSION.md").read_text()
    with pytest.raises(context.Conflict, match="changed while saving") as exc:
        context.save(world.agent(), "MISSION.md", {"text": "new\n", "message": "m",
                                                   "base": _sha(world, "MISSION.md")})
    assert exc.value.extra == {"reason": "repo_moved"}
    assert (world.alpha / "MISSION.md").read_text() == text
    assert git(world.home, "log", "-1", "--format=%s") == "beta: meanwhile"
    assert status(world.home) == ""


def test_lock_timeout_leaves_index_and_files_alone(world, monkeypatch):
    write(world.beta / "MEMORY.md", "beta staged\n")
    git(world.home, "add", "agents/beta/MEMORY.md")
    before = status(world.home)
    (world.home / ".git" / "index.lock").write_text("")
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.3)
    started = time.monotonic()
    with pytest.raises(context.Busy):
        context.revert(world.agent(), world.c3, {})
    assert time.monotonic() - started < 2  # one budget for the whole request
    (world.home / ".git" / "index.lock").unlink()
    assert status(world.home) == before and head(world.home) == world.cb


def test_refuse_while_detached_or_mid_operation(world):
    base = _sha(world, "MISSION.md")
    body = {"text": "new\n", "message": "m", "base": base}
    git(world.home, "checkout", "-q", "--detach")
    with pytest.raises(context.Conflict, match="detached") as exc:
        context.save(world.agent(), "MISSION.md", body)
    assert exc.value.extra == {"reason": "repo_busy"}
    with pytest.raises(context.Conflict, match="detached"):
        context.revert(world.agent(), world.c3, {})
    git(world.home, "checkout", "-q", "-")
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge"):
        marker = world.home / ".git" / name
        marker.mkdir() if name.startswith("rebase") else marker.write_text(world.c1 + "\n")
        with pytest.raises(context.Conflict, match="in progress"):
            context.save(world.agent(), "MISSION.md", body)
        marker.rmdir() if name.startswith("rebase") else marker.unlink()
    assert head(world.home) == world.cb and status(world.home) == ""


def test_nothing_to_commit_is_not_an_error(world):
    memory = world.alpha / "MEMORY.md"
    write(memory, MEMORY + "- line 9\n")  # undo c2's line by hand
    commit(world.home, "alpha: undo by hand", "2026-12-05T09:00:00+00:00")
    with pytest.raises(context.Conflict, match="already undone") as exc:
        context.revert(world.agent(), world.c2, {"paths": ["MEMORY.md"]})
    assert exc.value.extra == {"reason": "already_undone", "files": ["MEMORY.md"]}
    err = context._err(subprocess.CompletedProcess([], 1, b"nothing to commit\n", b""))
    assert err == "nothing to commit"  # git's stdout is part of its error


def test_non_utf8_files_are_read_only(world):
    memory = world.alpha / "MEMORY.md"
    memory.write_bytes("caf\xe9\n".encode("latin-1"))
    commit(world.home, "alpha: latin-1", "2026-12-05T09:00:00+00:00")
    data = context.read(world.agent(), "MEMORY.md")
    assert data["editable"] is False and data["text"] == "caf�\n"
    files = {f["path"]: f for f in context.overview(world.agent())["files"]}
    assert files["MEMORY.md"]["editable"] is False
    with pytest.raises(context.Invalid, match="UTF-8"):
        context.save(world.agent(), "MEMORY.md", {"text": data["text"] + "x\n", "message": "m",
                                                  "base": data["hash"]})
    assert memory.read_bytes() == "caf\xe9\n".encode("latin-1")
    (world.alpha / "MISSION.md").write_bytes(b"a\r\nb")
    commit(world.home, "alpha: crlf", "2026-12-05T10:00:00+00:00")
    crlf = context.read(world.agent(), "MISSION.md")
    assert crlf["editable"] is True
    saved = context.save(world.agent(), "MISSION.md", {"text": crlf["text"] + "\r\nc",
                                                       "message": "m", "base": crlf["hash"]})
    assert (world.alpha / "MISSION.md").read_bytes() == b"a\r\nb\r\nc"
    assert saved["commit"]["added"] == 2 and saved["commit"]["removed"] == 1


def test_save_refuses_uncommitted_changes_to_the_file(world):
    memory = world.alpha / "MEMORY.md"
    write(memory, memory.read_text() + "agent wip\n")
    data = context.read(world.agent(), "MEMORY.md")
    with pytest.raises(context.Conflict, match="uncommitted changes") as exc:
        context.save(world.agent(), "MEMORY.md", {"text": "mine\n", "message": "m",
                                                  "base": data["hash"]})
    assert exc.value.extra == {"reason": "uncommitted", "files": ["MEMORY.md"]}
    assert memory.read_text().endswith("agent wip\n")
    git(world.home, "add", "agents/alpha/MEMORY.md")  # staged, same text on disk
    with pytest.raises(context.Conflict) as exc:
        context.save(world.agent(), "MEMORY.md", {"text": "mine\n", "message": "m",
                                                  "base": data["hash"]})
    assert exc.value.extra["reason"] == "uncommitted"
    with pytest.raises(context.Conflict) as exc:
        context.save(world.agent(), "MEMORY.md", {"text": "mine\n", "message": "m",
                                                  "base": "0" * 64})
    assert exc.value.extra["reason"] == "changed" and "hash" in exc.value.extra
    assert head(world.home) == world.cb


def test_git_never_waits_on_a_terminal_or_forever(world, monkeypatch):
    env = context._env()
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_OPTIONAL_LOCKS"] == "0"
    started = time.monotonic()
    with pytest.raises(context.Failed, match="stopped"):
        context._run(world.home, "-c", "alias.nap=!sleep 30", "nap", timeout=0.3)
    assert time.monotonic() - started < 3
    result = context._run(world.home, "hash-object", "--stdin")  # stdin is empty, not ours
    assert result.returncode == 0
    seen = {}
    real = context._run

    def spy(cwd, *args, **kwargs):
        if args and args[0] == "push":
            seen.update(kwargs.get("env") or {}, locked=context.WRITING.locked())
        return real(cwd, *args, **kwargs)

    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setattr(context, "_run", spy)
    context.save(world.agent(), "MISSION.md", {"text": "x\n", "message": "m", "push": True,
                                               "base": _sha(world, "MISSION.md")})
    assert seen == {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes", "locked": False}
    git(world.home, "config", "core.sshCommand", "ssh -i key")
    seen.clear()
    context.save(world.agent(), "MISSION.md", {"text": "y\n", "message": "m", "push": True,
                                               "base": _sha(world, "MISSION.md")})
    assert seen == {"locked": False}  # the user's own ssh command is left alone


def test_grep_works_with_extended_patterns_and_log_errors_surface(world):
    git(world.home, "config", "grep.patternType", "extended")
    dreams = context.commits(world.agent(), 5, "dream")["commits"]
    assert [c["sha"] for c in dreams] == [world.c2]
    with pytest.raises(context.Failed, match="git log failed"):
        context._log(world.home, "--no-such-option")


def test_commits_by_kind_read_one_streamed_log(world, monkeypatch):
    for i in range(30):
        write(world.alpha / "MEMORY.md", (world.alpha / "MEMORY.md").read_text() + f"{i}\n")
        commit(world.home, f"alpha: {i}", f"2026-12-06T{i // 60:02d}:{i % 60:02d}:00+00:00")
    started = []
    real = context._start
    monkeypatch.setattr(context, "_start", lambda cwd, args, env, stdin: (
        started.append(args[0]), real(cwd, args, env, stdin))[1])
    found = context.commits(world.agent(), 3, "agent")["commits"]
    assert [c["subject"] for c in found] == ["alpha: 29", "alpha: 28", "alpha: 27"]
    assert started.count("log") == 1


def test_temp_files_stay_out_of_the_agent_folder(world, monkeypatch):
    moved = []
    real = os.replace
    monkeypatch.setattr(context.os, "replace", lambda a, b: (moved.append((Path(a), Path(b))),
                                                             real(a, b))[1])
    context.save(world.agent(), "MISSION.md", {"text": "x\n", "message": "m",
                                               "base": _sha(world, "MISSION.md")})
    assert [(a.parent.name, b.name) for a, b in moved] == [(".git", "MISSION.md")]


def test_run_id_is_none_for_app_commits_and_unreachable_undo(world):
    paths.runs_file().write_text(json.dumps({"event": "start", "run_id": "open-run",
                                             "agent": "alpha",
                                             "started_at": "2000-01-01T00:00:00+00:00"}) + "\n")
    saved = context.save(world.agent(), "MISSION.md", {"text": "x\n", "message": "m",
                                                       "base": _sha(world, "MISSION.md")})
    assert context.commit(world.agent(), saved["commit"]["sha"])["run_id"] is None
    git(world.home, "checkout", "-q", "-b", "side")
    write(world.alpha / "MISSION.md", "side\n")
    side = commit(world.home, "alpha: side", "2026-12-07T09:00:00+00:00")
    git(world.home, "checkout", "-q", "-")
    assert context.commit(world.agent(), side)["sha"] == side
    with pytest.raises(context.Invalid, match="history"):
        context.revert(world.agent(), side, {})


def test_diff_counts_a_newline_at_the_end(world):
    (world.alpha / "MISSION.md").write_text("a\nb")
    data = context.preview(world.agent(), "MISSION.md", {"text": "a\nb\n"})
    assert (data["added"], data["removed"]) == (1, 1)
    assert data["diff"] == ["@@ -1,2 +1,2 @@", " a", "-b", "+b"]


# Routes


@pytest.fixture
def call(world):
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def request(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        headers = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, f"/api/v1{path}", body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, (json.loads(raw) if raw else None)

    yield request
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("char", ["a", "\n", "\x01", "é"])  # 1, 2, 6 and 3 bytes of JSON a byte
def test_a_full_size_file_can_be_saved(world, call, char):
    file = "/agents/alpha/files"
    size = context.MAX_TEXT // len(char.encode())
    old, new = char * size, "b" + char * (size - 1)
    (world.alpha / "MEMORY.md").write_text(old)
    commit(world.home, "alpha: big", "2026-12-08T09:00:00+00:00")
    code, data = call("GET", f"{file}?path=MEMORY.md")
    assert code == 200 and data["editable"] is True and data["text"] == old
    code, diff = call("POST", f"{file}/diff?path=MEMORY.md", {"text": new})
    assert code == 200, diff
    code, merged = call("POST", f"{file}/merge?path=MEMORY.md", {"base": old, "text": new})
    assert code == 200 and merged["text"] == new, merged.get("error")
    code, saved = call("PUT", f"{file}?path=MEMORY.md",
                       {"text": new, "base": data["hash"], "message": "big"})
    assert code == 200, saved
    assert (world.alpha / "MEMORY.md").read_text() == new
    # The limit on the text itself stays.
    code, data = call("PUT", f"{file}?path=MEMORY.md",
                      {"text": new + "b" * 2, "base": saved["hash"], "message": "bigger"})
    assert code == 400 and "over the 1 MB limit" in data["error"]


def test_read_routes(world, call):
    code, data = call("GET", "/agents/alpha/files?path=USER.md")
    assert code == 200 and data["shared"] is True and len(data["hash"]) == 64
    assert {"path", "file", "text", "hash", "editable", "shared", "link"} == set(data)
    code, data = call("GET", "/agents/alpha/context")
    assert code == 200 and data["git"] is True and data["last_dream"]["sha"] == world.c2
    code, data = call("GET", "/agents/alpha/history?path=MEMORY.md&limit=2")
    assert code == 200 and [c["sha"] for c in data["commits"]] == [world.c3, world.c2]
    assert call("GET", "/agents/alpha/history?path=nope.md")[0] == 404
    assert call("GET", "/agents/alpha/history?path=MEMORY.md&limit=501")[0] == 400
    code, data = call("GET", "/agents/alpha/commits?by=dream&limit=5")
    assert code == 200 and [c["sha"] for c in data["commits"]] == [world.c2]
    assert call("GET", "/agents/alpha/commits?by=robot")[0] == 400
    code, data = call("GET", f"/agents/alpha/commits/{world.c2}")
    assert code == 200 and data["run_id"] == "run-dream" and len(data["files"]) == 3
    code, data = call("GET", f"/agents/alpha/commits/{world.cb}")
    assert code == 404 and "error" in data
    assert call("GET", "/agents/ghost/context")[0] == 404


def test_write_routes(world, call):
    code, data = call("POST", "/agents/alpha/files/diff?path=MISSION.md",
                      {"text": "# Mission\n"})
    assert code == 200 and data["removed"] == 1
    base = (world.alpha / "MISSION.md").read_text()
    code, data = call("POST", "/agents/alpha/files/merge?path=MISSION.md",
                      {"base": base, "text": base + "Mine.\n"})
    assert code == 200 and data["conflicts"] == 0

    code, data = call("PUT", "/agents/alpha/files?path=MISSION.md",
                      {"text": "x\n", "base": "stale", "message": "m"})
    assert code == 409 and data["error"] == "MISSION.md changed since you opened it"
    assert data["reason"] == "changed"
    assert data["hash"] == context._hash(base.encode())
    assert data["changed_by"]["sha"] == world.c1
    code, data = call("PUT", "/agents/alpha/files?path=MISSION.md",
                      {"text": "x\n", "base": data["hash"], "message": "m", "push": True})
    assert code == 200 and data["commit"]["by"] == "you" and data["pushed"] is True
    code, _ = call("PUT", "/agents/alpha/files?path=skills/ledger/SKILL.md",
                   {"text": "x\n", "base": "b", "message": "m"})
    assert code == 400

    code, data = call("POST", f"/agents/alpha/commits/{data['commit']['sha']}/revert", {})
    assert code == 200 and (world.alpha / "MISSION.md").read_text() == base
    code, data = call("POST", f"/agents/alpha/commits/{world.root}/revert", {})
    assert code == 400

    memory = world.alpha / "MEMORY.md"
    write(memory, memory.read_text().replace("- line two\n", "- line 2 again\n"))
    commit(world.home, "alpha: again", "2026-12-06T09:00:00+00:00")
    code, data = call("POST", f"/agents/alpha/commits/{world.c2}/revert", {})
    assert code == 409 and data["files"] == ["MEMORY.md"]


def test_busy_route_is_503(world, call, monkeypatch):
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.1)
    (world.home / ".git" / "index.lock").write_text("")
    started = time.monotonic()
    code, data = call("PUT", "/agents/alpha/files?path=MISSION.md",
                      {"text": "x\n", "message": "m",
                       "base": context._hash((world.alpha / "MISSION.md").read_bytes())})
    assert code == 503 and "index.lock" in data["error"]
    assert time.monotonic() - started < 5


def test_options_allow_put(world):
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("OPTIONS", "/api/v1/agents/alpha/files",
                     headers={"Host": f"127.0.0.1:{srv.server_address[1]}"})
        res = conn.getresponse()
        assert res.status == 204 and "PUT" in res.getheader("Access-Control-Allow-Methods")
    finally:
        srv.shutdown()
        srv.server_close()


# AGENTS.md: loaded by every harness, so it's listed even when agent.toml doesn't name it


def test_agents_md_listed_first(world):
    write(world.alpha / "AGENTS.md", "# How alpha works\nCommit after each change.\n")
    sha = commit(world.home, "alpha: add AGENTS.md", "2026-12-04T09:00:00+00:00")
    data = context.overview(world.agent())
    paths_ = [f["path"] for f in data["files"]]
    assert paths_[:4] == ["AGENTS.md", "MISSION.md", "USER.md", "MEMORY.md"]
    agents = data["files"][0]
    assert agents["kind"] == "context" and agents["editable"] is True
    assert agents["description"] == "How alpha works" and agents["last"]["sha"] == sha
    assert context.read(world.agent(), "AGENTS.md")["text"].startswith("# How alpha works")
    saved = _save(world, "AGENTS.md", "# How alpha works\nCommit and push.\n", "tweak")
    assert saved["commit"]["subject"] == "alpha: tweak"
    from tlon import status as status_mod
    assert [c["file"] for c in status_mod.collect("alpha")["agents"][0]["context"]][0] \
        == "AGENTS.md"


def test_agents_md_named_in_toml_not_doubled(world):
    write(world.alpha / "AGENTS.md", "# Alpha\n")
    write(world.alpha / "agent.toml", 'name = "alpha"\ncontext = ["MISSION.md", "AGENTS.md"]\n')
    assert [f["path"] for f in context.overview(world.agent())["files"]] == \
        ["MISSION.md", "AGENTS.md"]


def test_no_agents_md_nothing_added(world):
    assert "AGENTS.md" not in [f["path"] for f in context.overview(world.agent())["files"]]
