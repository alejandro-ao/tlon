"""An agent's Home (`GET /agents/<name>/home`): what it did, made and learned. Each test has
its own tlon home, git history and session files, all in temporary folders."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_actions import call, chats  # noqa: F401
from tests.test_changes import git
from tests.test_threads import T0, assistant, chain, result, user
from tests.test_threads import call as tool
from tlon import agenthome, context, create, paths, registry, runs, titles

NOW = datetime.fromtimestamp(T0, UTC) + timedelta(days=1)


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(T0 + seconds, UTC).isoformat(timespec="seconds")


def text(words: str) -> dict:
    return {"type": "text", "text": words}


def reply(words: str) -> dict:
    return assistant(text(words), stop="stop")


class World:
    def __init__(self):
        self.agent, _ = create.create("demo", dream=False)
        self.root, self.home = self.agent.path, paths.home()

    def run(self, run_id: str, start: float, end: float | None, code: int = 0, **fields) -> None:
        fields = {"agent": "demo", "harness": "tau", "session_id": f"s-{run_id}", "mode": "run",
                  "pid": os.getpid(), **fields}
        events = [{"event": "start", "run_id": run_id, "started_at": stamp(start), **fields}]
        if end is not None:
            events.append({"event": "end", "run_id": run_id, "ended_at": stamp(end),
                           "exit_code": code})
        with paths.runs_file().open("a") as out:
            out.writelines(json.dumps(e) + "\n" for e in events)

    def session(self, session_id: str, *items) -> None:
        folder = Path(os.environ["HOME"]) / ".tau" / "sessions" / "proj"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session_id}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in chain(*items)))

    def file(self, path: str, at: float | None = None, content: str = "x\n") -> Path:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
        if at is not None:
            os.utime(file, (T0 + at, T0 + at))
        return file

    def commit(self, message: str, path: Path, at: float, *body: str) -> str:
        path.write_text(f"{message} {at}\n")
        repo = context._toplevel(path.resolve().parent)
        git(repo, "add", "-A")
        args = [arg for part in (message, *body) for arg in ("-m", part)]
        git(repo, "commit", "-q", *args, date=stamp(at))
        return git(repo, "rev-parse", "HEAD")

    def page(self, name: str = "demo", since: float | None = None) -> dict:
        return agenthome.page(name, registry.load()[name],
                              None if since is None else datetime.fromtimestamp(T0 + since, UTC),
                              NOW)


@pytest.fixture
def world():
    return World()


def wrote(cid: str, path: str, at: float, error: bool = False) -> list:
    return [(at, assistant(tool(cid, "write", path=path, content="x"))),
            (at + 1, result(cid, "write", "ok", error=error))]


def test_a_new_agent_has_nothing_yet(world):
    page = world.page()
    assert page["since"] == stamp(-6 * 86400)
    assert datetime.fromisoformat(page["hatched"]) <= datetime.now(UTC)
    assert {k: page[k] for k in ("conversations", "did", "made", "learned")} == {
        "conversations": 0, "did": [], "made": [], "learned": []}


def test_did_newest_first(world):
    world.run("old", -9 * 86400, -9 * 86400 + 60)  # before the last 7 days
    world.run("posts", 0, 60, job="daily-posts", prompt="Write today's posts")
    world.session("s-posts", (0, user("Write today's posts")),
                  (50, reply("\nScheduled 2 posts.\nMore.")))
    world.run("ask", 100, 160, 1, prompt="Count the files\nplease")
    world.session("s-ask", (100, user("Count the files")), *wrote("c1", "a.md", 101))
    world.run("talk", 200, 900, mode="chat", sent=True)
    world.session("s-talk", (200, user("Hi there")), (210, reply("Hello!")))
    world.run("opened", 1000, 1100, mode="chat", sent=False)
    world.run("going", 1200, None)
    world.run("halted", 1300, 1400, 130)
    page = world.page()
    assert page["conversations"] == 6  # all but the one opened without a message
    assert page["did"] == [
        {"kind": "chat", "title": "Hi there", "at": stamp(900), "ok": True, "run_id": "talk",
         "session_id": "s-talk", "sha": None, "summary": "Hello!"},
        {"kind": "run", "title": "Count the files", "at": stamp(160), "ok": False,
         "run_id": "ask", "session_id": "s-ask", "sha": None, "summary": None},
        {"kind": "run", "title": "Daily posts", "at": stamp(60), "ok": True, "run_id": "posts",
         "session_id": "s-posts", "sha": None, "summary": "Scheduled 2 posts."}]
    assert [d["run_id"] for d in world.page(since=100)["did"]] == ["talk", "ask"]
    titles.rename("s-posts", "Monday's posts")
    assert world.page()["did"][2]["title"] == "Monday's posts"


def test_did_is_five_rows_at_most(world):
    for i in range(8):
        world.run(f"r{i}", i * 100, i * 100 + 50, prompt=f"Task {i}")
    assert [d["title"] for d in world.page()["did"]] == [f"Task {i}" for i in (7, 6, 5, 4, 3)]


def test_retries_are_one_row_once_they_are_over(world):
    world.run("first", 0, 10, 1, job="posts", session_id="s", retry_at=stamp(15))
    assert world.page()["did"] == []  # about to be retried (its process is still there)
    world.run("second", 20, None, job="posts", session_id="s", mode="resume", retry=True)
    runs.note("first", retried_by="second")
    assert world.page()["did"] == []  # being retried
    runs._append({"event": "end", "run_id": "second", "ended_at": stamp(30), "exit_code": 0})
    # Then you talked about it, and only looked at it again.
    world.run("chat", 100, 200, mode="chat", sent=True, session_id="s")
    world.run("look", 300, 400, mode="chat", sent=False, session_id="s")
    world.session("s", (0, user("go")), (29, reply("Posted.")), (110, user("Which?")),
                  (120, reply("Both.")))
    did = world.page()["did"]
    assert [(d["kind"], d["run_id"], d["ok"], d["summary"]) for d in did] == [
        ("chat", "chat", True, "Both."), ("run", "second", True, "Posted.")]


def test_a_dream_has_its_commit(world):
    memory = world.root / "MEMORY.md"
    world.commit("DREAM(demo): before", memory, -500)
    sha = world.commit("DREAM(demo): tidied MEMORY.md", memory, 50)
    world.commit("DREAM(other): not mine", memory, 55)
    world.commit("demo: noted", memory, 58)
    world.run("dream", 0, 60, job="dream")
    world.run("again", 1000, 1060, job="dream")  # changed nothing
    did = world.page()["did"]
    assert [(d["kind"], d["title"], d["sha"]) for d in did] == [
        ("dream", "Dream", None), ("dream", "Dream", sha)]
    assert context.commit(world.agent, sha)["title"] == "tidied MEMORY.md"  # "See changes"


def test_long_replies_are_cut_and_big_sessions_read_from_the_end(world, monkeypatch):
    monkeypatch.setattr(agenthome, "REPLY_TAIL", 2000)
    monkeypatch.setattr(agenthome, "OPENING", 2000)
    world.run("big", 0, 100, mode="chat", sent=True)
    world.session("s-big", (0, user("Start\n" + "x" * 5000)),
                  (1, assistant(tool("c", "bash", command="ls"))),
                  (2, result("c", "bash", "y" * 5000)), (90, reply("z" * 3000)))
    row = world.page()["did"][0]
    assert row["title"] == "Start" and row["summary"] == "z" * 199 + "…"


def test_made_files(world):
    for path in ("drafts/a.md", "b.md", ".hidden/x.md", "attachments/up.md", "failed.md"):
        world.file(path)
    skill = world.root / ".agents" / "skills" / "posting" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("# Posting\n")
    world.run("one", 0, 100)
    world.session("s-one", (0, user("go")), *wrote("c1", "drafts/a.md", 10),
                  *wrote("c2", str(world.root / "b.md"), 20), *wrote("c3", "MEMORY.md", 21),
                  *wrote("c4", ".agents/skills/posting/SKILL.md", 22),
                  *wrote("c5", "agent.toml", 23), *wrote("c6", "gone.md", 24),
                  *wrote("c7", ".hidden/x.md", 25), *wrote("c8", "attachments/up.md", 26),
                  *wrote("c9", "/etc/hosts", 27), *wrote("c10", "../../USER.md", 28),
                  *wrote("c11", "failed.md", 29, error=True), (90, reply("Done")))
    world.run("two", 200, 300)
    world.session("s-two", (200, user("again")), *wrote("c1", "./drafts/a.md", 210))
    assert world.page()["made"] == [
        {"kind": "file", "title": "a.md", "path": "drafts/a.md", "app": None, "at": stamp(210)},
        {"kind": "file", "title": "b.md", "path": "b.md", "app": None, "at": stamp(20)}]


def test_made_counts_linked_files_the_run_changed(world):
    world.file("outputs/a chart.png", 50)
    world.file("old.png", -1000)
    world.file("later.png", 5000)
    world.run("plot", 0, 100)
    world.session("s-plot", (0, user("plot")), (60, reply(
        "![chart](outputs/a%20chart.png) [old](old.png) [later](later.png) "
        "[site](https://example.com/x.png) [app](app:dash) [none](missing.png)")))
    assert [m["path"] for m in world.page()["made"]] == ["outputs/a chart.png"]


def test_made_is_five_at_most_and_stops_at_older_conversations(world, monkeypatch):
    for i in range(8):
        world.file(f"n{i}.md")
        world.run(f"r{i}", i * 1000, i * 1000 + 50)
        world.session(f"s-r{i}", (i * 1000, user("go")), *wrote("c", f"n{i}.md", i * 1000 + 5))
    read = []
    scan = agenthome._written
    monkeypatch.setattr(agenthome, "_written", lambda first, sid: (read.append(sid),
                                                                   scan(first, sid))[1])
    assert [m["path"] for m in world.page()["made"]] == [f"n{i}.md" for i in (7, 6, 5, 4, 3)]
    assert read == [f"s-r{i}" for i in (7, 6, 5, 4, 3)]


def test_made_has_the_declared_apps(world):
    world.file("outputs/report.html", 500)
    world.file("apps/dash/server.py", 300)
    toml = world.root / "agent.toml"
    toml.write_text(toml.read_text() + """
[apps.report]
title = "November report"
page = "outputs/report.html"
[apps.dash]
server = "uv run apps/dash/server.py"
[apps.odd]
server = "serve-something --now"
[apps.soon]
page = "outputs/soon.html"
""")
    world.run("one", 0, 400)
    world.file("note.md")
    world.session("s-one", (0, user("go")), *wrote("c1", "outputs/report.html", 10),
                  *wrote("c2", "apps/dash/server.py", 11), *wrote("c3", "note.md", 12))
    assert [(m["kind"], m["title"], m["path"], m["app"], m["at"])
            for m in world.page()["made"]] == [
        ("app", "November report", "outputs/report.html", "report", stamp(500)),
        ("app", "dash", None, "dash", stamp(300)),
        ("file", "note.md", "note.md", None, stamp(12)),
        ("app", "odd", None, "odd", None)]


def test_made_reads_claude_code_sessions(world):
    folder = Path(os.environ["HOME"]) / ".claude" / "projects" / "x"
    folder.mkdir(parents=True)
    world.file("post.md")
    world.file("bad.md")

    def line(n, role, content):
        return json.dumps({"type": role, "uuid": f"u{n}", "parentUuid": f"u{n - 1}",
                           "timestamp": stamp(n), "message": {"role": role, "content": content}})

    def use(cid, path):
        return [{"type": "tool_use", "id": cid, "name": "Write",
                 "input": {"file_path": str(world.root / path), "content": 'a "write"'}}]

    (folder / "s-cc.jsonl").write_text("\n".join([
        line(1, "user", "Write a post"), line(2, "assistant", use("t1", "post.md")),
        line(3, "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
        line(4, "assistant", use("t2", "bad.md")),
        line(5, "user", [{"type": "tool_result", "tool_use_id": "t2", "content": "no",
                          "is_error": True}]),
        line(6, "assistant", [{"type": "text", "text": "Written."}])]) + "\n")
    world.run("cc", 0, 10, harness="claude", mode="chat")
    page = world.page()
    assert [m["path"] for m in page["made"]] == ["post.md"]
    assert (page["did"][0]["title"], page["did"][0]["summary"]) == ("Write a post", "Written.")


def test_learned_is_the_agents_own_in_a_shared_repository(world):
    memory, user_file = world.root / "MEMORY.md", paths.user_file()
    skill = world.root / ".agents" / "skills" / "posting" / "SKILL.md"
    skill.parent.mkdir()
    world.commit("demo: ancient", memory, -40 * 86400)
    first = world.commit("demo: charts do better than screenshots", memory, 10)
    world.commit("demo: a draft", world.file("draft.md"), 20)  # not a context file
    dream = world.commit("DREAM(demo): merged duplicates", memory, 30)
    world.commit("other: about the user", user_file, 40)
    world.commit("fix typo", memory, 50)  # typed in a terminal
    world.commit("demo: edit MEMORY.md", memory, 60, context.TRAILER)  # yours, from the app
    shared = world.commit("demo: they prefer mornings", user_file, 70)
    procedure = world.commit("demo: how to post", skill, 80)
    assert world.page()["learned"] == [
        {"text": "how to post", "at": stamp(80), "sha": procedure,
         "file": "skills/posting/SKILL.md", "by": "agent"},
        {"text": "they prefer mornings", "at": stamp(70), "sha": shared, "file": "USER.md",
         "by": "agent"},
        {"text": "merged duplicates", "at": stamp(30), "sha": dream, "file": "MEMORY.md",
         "by": "dream"},
        {"text": "charts do better than screenshots", "at": stamp(10), "sha": first,
         "file": "MEMORY.md", "by": "agent"}]


def test_learned_in_its_own_repository(world, tmp_path):
    agent, _ = create.create("solo", dream=False, path=str(tmp_path / "solo"))
    sha = world.commit("Prefers short posts", agent.path / "MEMORY.md", 10)
    page = world.page("solo")
    assert [(x["text"], x["sha"]) for x in page["learned"]] == [("Prefers short posts", sha)]
    assert page["hatched"]


def test_hatched_when_its_folder_came_in_through_a_merge(world, tmp_path):
    """As `git subtree add` does: the other repository's commits have its files elsewhere."""
    other, _ = create.create("guest", dream=False, path=str(tmp_path / "guest"))
    git(world.home, "fetch", "-q", str(other.path), "HEAD")
    git(world.home, "merge", "-q", "-s", "ours", "--no-commit", "--allow-unrelated-histories",
        "FETCH_HEAD")
    git(world.home, "read-tree", "--prefix=agents/guest/", "-u", "FETCH_HEAD")
    git(world.home, "commit", "-q", "-m", "Add guest", date=stamp(50))
    world.commit("guest: noted", world.home / "agents" / "guest" / "MEMORY.md", 90)
    folder = world.home / "agents" / "guest"
    assert len(git(world.home, "rev-list", "--merges", "HEAD").split()) == 1
    page = agenthome.page("guest", folder, None, NOW)
    assert datetime.fromisoformat(page["hatched"]) == datetime.fromisoformat(stamp(50))


def test_hatched_is_null_until_it_is_in_git(world):
    git(world.home, "rm", "-q", "--cached", "agents/demo/agent.toml")
    git(world.home, "commit", "-q", "--amend", "-m", "without it")
    assert world.page()["hatched"] is None
    world.commit("demo: noted", world.root / "MEMORY.md", 10)  # adds agent.toml too
    assert world.page()["hatched"]  # the miss wasn't kept


def test_a_part_that_fails_is_empty(world, monkeypatch):
    world.run("posts", 0, 60, job="posts")
    world.session("s-posts", (0, user("go")), (50, reply("Done.")))
    world.commit("demo: noted", world.root / "MEMORY.md", 10)

    def broken(*args, **kwargs):
        raise context.Failed("git log took too long")

    monkeypatch.setattr(context, "_log", broken)
    monkeypatch.setattr(context, "ContextFiles", broken)
    agenthome._added.cache_clear()
    page = world.page()
    assert (page["hatched"], page["made"], page["learned"]) == (None, [], [])
    assert page["did"][0]["summary"] == "Done."
    monkeypatch.setattr(agenthome, "_file", broken)
    assert (world.page()["did"][0]["title"], world.page()["did"][0]["summary"]) == ("Posts", None)


def test_an_agent_that_does_not_load_still_has_a_home(world):
    world.run("posts", 0, 60, job="posts")
    (world.root / "agent.toml").write_text("nope [")
    page = world.page()
    assert page["conversations"] == 1 and page["did"][0]["title"] == "Posts" and page["hatched"]
    assert (page["made"], page["learned"]) == ([], [])


def test_the_route(call, world):  # noqa: F811
    code, page = call("GET", "/agents/demo/home")
    assert code == 200
    assert set(page) == {"since", "hatched", "conversations", "did", "made", "learned",
                         "ideas"}
    for raw, read in (("2026-12-01T09:00:00Z", "2026-12-01T09:00:00+00:00"),
                      ("2026-12-01T09:00:00+02:00", "2026-12-01T09:00:00+02:00"),  # + unescaped
                      ("2026-12-01T09:00:00.123%2B02:00", "2026-12-01T09:00:00+02:00"),
                      ("2026-12-01", "2026-12-01T00:00:00+00:00")):
        code, page = call("GET", f"/agents/demo/home?since={raw}")
        assert (code, page["since"]) == (200, read)
    code, data = call("GET", "/agents/demo/home?since=yesterday")
    assert code == 400 and "ISO 8601" in data["error"]
    assert call("GET", "/agents/nobody/home")[0] == 404
