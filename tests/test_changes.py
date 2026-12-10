"""Files a conversation changed (`changes.py`): reconstruction, the turn files' counts, and the
/threads/<id>/files, /turns/<n>/learned and /files/undo routes.

Each test builds its own tlon home (a git repository, see conftest.py), an agent in it, and a
Tau session under a temporary TAU_HOME; nothing touches the real ~/.tlon or ~/.tau."""

import difflib
import http.client
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_threads import T0, assistant, call, chain, result, user
from tlon import changes, chat, context, paths, registry, runs, server, threads

TOKEN = "secret-token"
SESSION = "sess-files"


def git(cwd: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit_all(repo: Path, message: str, date: str, *body: str) -> str:
    git(repo, "add", "-A")
    args = ["commit", "-q", "-m", message]
    for paragraph in body:
        args += ["-m", paragraph]
    git(repo, *args, date=date)
    return git(repo, "rev-parse", "HEAD")


def at(seconds: float) -> str:
    """A git date `seconds` after the session's start (T0)."""
    return threads.iso(T0 + seconds)


def tau_patch(old: str, new: str) -> str:
    """The `patch` Tau saves with an edit's result."""
    return "".join(difflib.unified_diff(old.splitlines(keepends=True),
                                        new.splitlines(keepends=True), fromfile="f", tofile="f"))


class Session:
    """Builds a Tau session the way the agent would have made it, and the files on disk."""

    def __init__(self, root: Path):
        self.root, self.items, self.n = root, [], 0
        self.state: dict[str, str | None] = {}

    def say(self, ts: float, text: str) -> None:
        self.items.append((ts, user(text)))

    def reply(self, ts: float, text: str) -> None:
        self.items.append((ts, assistant({"type": "text", "text": text}, stop="stop")))

    def _current(self, path: str) -> str:
        if path not in self.state:
            self.state[path] = (self.root / path).read_text()
        return self.state[path]

    def write(self, ts: float, path: str, content: str) -> None:
        self.n += 1
        cid = f"w{self.n}"
        self.items.append((ts, assistant(call(cid, "write", path=path, content=content))))
        self.items.append((ts + 0.5, result(cid, "write", f"Successfully wrote to {path}.",
                                            {"path": str(self.root / path),
                                             "characters": len(content)})))
        self.state[path] = content
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    def edit(self, ts: float, path: str, *pairs: tuple[str, str]) -> None:
        self.n += 1
        cid = f"e{self.n}"
        old = self._current(path)
        new = old
        for find, put in pairs:
            assert old.count(find) == 1
            new = new.replace(find, put, 1)
        edits = [{"oldText": a, "newText": b} for a, b in pairs]
        self.items.append((ts, assistant(call(cid, "edit", path=path, edits=edits))))
        self.items.append((ts + 0.5, result(cid, "edit", "Successfully replaced.",
                                            {"path": str(self.root / path), "edits": len(pairs),
                                             "patch": tau_patch(old, new)})))
        self.state[path] = new
        (self.root / path).write_text(new)

    def read(self, ts: float, path: str) -> None:
        self.n += 1
        cid = f"r{self.n}"
        self.items.append((ts, assistant(call(cid, "read", path=path))))
        self.items.append((ts + 0.5, result(cid, "read", self._current(path))))

    def save(self, tau_home: Path, session_id: str = SESSION) -> None:
        folder = tau_home / "sessions" / "agents-demo-1a2b3c"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(e) for e in chain(*self.items)))


MEMORY = "# Memory\n- one\n- two\n- three\n- four\n- five\n- six\n"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau"))
    home = paths.home()
    assert home.is_relative_to(tmp_path)  # never the real ~/.tlon
    root = home / "agents" / "demo"
    (root / ".agents" / "skills" / "posting").mkdir(parents=True)
    (root / "agent.toml").write_text('name = "demo"\ncontext = ["MEMORY.md"]\n'
                                     'skills = ".agents/skills"\n')
    (root / "AGENTS.md").write_text("# Demo\n")
    (root / "MEMORY.md").write_text(MEMORY)
    (root / ".agents" / "skills" / "posting" / "SKILL.md").write_text(
        "---\nname: posting\ndescription: Post things\n---\n# Posting\n- be brief\n")
    (root / "drafts").mkdir()
    (root / "drafts" / "old.md").write_text("an old draft\nline two\n")
    commit_all(home, "demo: create", at(-3600))

    s = Session(root)
    # Turn 0: two new draft files
    s.say(0, "draft a post")
    s.write(10, "drafts/post/x.json", '{\n  "text": "hello",\n  "at": "9am"\n}\n')
    s.write(12, "drafts/post/README.md", "# Post\n\nA draft.\n")
    s.reply(14, "Drafted.")
    # Turn 1: edit the draft, learn something, commit it
    s.say(100, "make it 10am and remember I like short posts")
    s.edit(110, "drafts/post/x.json", ('"9am"', '"10am"'))
    s.edit(112, "MEMORY.md", ("- three\n", "- three\n- likes short posts\n"))
    s.reply(114, "Done.")
    learned = commit_all(home, "demo: remember short posts", at(113))
    # Turn 2: rewrite a file it read (no earlier content known), edit a skill, delete a line
    s.say(200, "tidy up")
    s.read(205, "drafts/old.md")
    s.write(210, "drafts/old.md", "a new draft\n")
    s.edit(212, ".agents/skills/posting/SKILL.md", ("- be brief\n", "- be brief\n- no emoji\n"))
    s.edit(214, "drafts/post/README.md", ("\nA draft.\n", ""))  # empty newText
    s.reply(216, "Tidied.")
    s.save(tmp_path / "tau")
    commit_all(home, "demo: tidy the posting skill", at(215))

    runs.start("run-chat", agent="demo", harness="tau", session_id=SESSION, mode="chat")
    runs.end("run-chat", 0)
    return SimpleNamespace(home=home, root=root, session=s, learned=learned, tmp=tmp_path)


@pytest.fixture
def api(world):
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


def no_absolute_paths(data: dict, tmp: Path) -> None:
    text = json.dumps(data)
    assert str(tmp) not in text and "/private/" not in text and "/Users/" not in text


# Reconstruction, without the server


def file_of(path: str, calls: list[tuple], disk, read_before: bool = False) -> changes.File:
    """A File from (turn, "write", content) and (turn, "edit", before, after, pairs) calls."""
    file = changes.File(path, read_before=read_before)
    for i, spec in enumerate(calls):
        if spec[1] == "write":
            file.calls.append(changes.Call(f"c{i}", "write", "write", spec[0],
                                           {"path": path, "content": spec[2]}, {}))
        else:
            _, _, before, after, pairs = spec
            edits = [{"oldText": a, "newText": b} for a, b in pairs]
            file.calls.append(changes.Call(f"c{i}", "edit", "edit", spec[0],
                                           {"path": path, "edits": edits},
                                           {"patch": tau_patch(before, after)}))
    file.disk = disk
    changes.reconstruct(file)
    return file


def test_edit_of_a_file_that_existed():
    file = file_of("a.md", [(0, "edit", "a\nb\nc\n", "a\nB\nc\n", [("b\n", "B\n")])],
                   "a\nB\nc\n")
    found = changes.scope(file, 0)
    assert found["before"] == "a\nb\nc\n" and found["after"] == "a\nB\nc\n"
    assert (found["added"], found["removed"], found["exact"], found["created"]) == (1, 1, True,
                                                                                   False)
    assert found["diff"] == ["@@ -1,3 +1,3 @@", " a", "-b", "+B", " c"]
    assert changes.scope(file, 1) is None


def test_write_create_then_edits_across_turns():
    file = file_of("x.md", [(0, "write", "one\ntwo\n"),
                            (1, "edit", "one\ntwo\n", "one\n2\n", [("two", "2")]),
                            (1, "edit", "one\n2\n", "1\n2\n", [("one", "1")]),
                            (3, "edit", "1\n2\n", "1\n2\n3\n", [("2\n", "2\n3\n")])],
                   "1\n2\n3\n")
    assert file.created
    turn1 = changes.scope(file, 1)
    assert turn1["before"] == "one\ntwo\n" and turn1["after"] == "1\n2\n"
    assert (turn1["added"], turn1["removed"], turn1["edits"]) == (2, 2, 2)
    chat_scope = changes.scope(file, None)
    assert chat_scope["created"] and chat_scope["before"] is None and chat_scope["exact"]
    assert (chat_scope["added"], chat_scope["removed"]) == (3, 0)
    assert chat_scope["diff"] == ["@@ -0,0 +1,3 @@", "+1", "+2", "+3"]


def test_write_rewrite_of_unknown_content():
    file = file_of("x.md", [(0, "write", "new\ntext\n")], "new\ntext\n", read_before=True)
    found = changes.scope(file, 0)
    assert found["rewritten"] and not found["created"] and found["exact"]
    assert (found["added"], found["removed"], found["diff"]) == (2, 0, [])
    # An earlier write makes the content before a later one known.
    file = file_of("y.md", [(0, "write", "a\n"), (1, "edit", "a\n", "b\n", [("a", "b")]),
                            (2, "write", "c\n")], "c\n")
    found = changes.scope(file, 2)
    assert not found["rewritten"] and found["before"] == "b\n"
    assert found["diff"] == ["@@ -1 +1 @@", "-b", "+c"]


def test_change_outside_the_chat():
    # Someone changed the edited line afterwards: the edit can't be undone from the file now.
    file = file_of("a.md", [(0, "edit", "a\nb\n", "a\nB\n", [("b", "B")])], "a\nX\n")
    found = changes.scope(file, 0)
    assert not found["exact"] and found["diff"] == ["@@ -1,2 +1,2 @@", " a", "-b", "+B"]
    assert (found["added"], found["removed"]) == (1, 1)
    chat_scope = changes.scope(file, None)
    assert not chat_scope["exact"] and (chat_scope["added"], chat_scope["removed"]) == (1, 1)

    # A change between two turns, elsewhere in the file: each turn is exact, the chat isn't.
    file = file_of("b.md", [(0, "write", "a\nb\n"),
                            (1, "edit", "a\nb\nmine\n", "A\nb\nmine\n", [("a\n", "A\n")])],
                   "A\nb\nmine\n")
    assert changes.scope(file, 0)["exact"] and changes.scope(file, 0)["created"]
    turn1 = changes.scope(file, 1)
    assert turn1["exact"] and turn1["before"] == "a\nb\nmine\n"
    assert (turn1["added"], turn1["removed"]) == (1, 1)
    chat_scope = changes.scope(file, None)
    assert not chat_scope["exact"] and chat_scope["created"]
    assert (chat_scope["added"], chat_scope["removed"]) == (3, 1)  # the agent's own diffs

    # A file that's gone can't be read back, but a turn after a write still can be.
    file = file_of("c.md", [(0, "write", "a\n"), (1, "edit", "a\n", "b\n", [("a", "b")])],
                   None)
    assert changes.scope(file, 1)["exact"] and changes.scope(file, 1)["after"] == "b\n"
    assert not changes.scope(file, None)["exact"]


def test_edit_with_empty_new_text_uses_the_saved_patch():
    before, after = "a\nb\nc\nb\n", "a\nc\nb\n"
    file = file_of("a.md", [(0, "edit", before, after, [("b\nc", "c")])], after)
    assert changes.scope(file, 0)["before"] == before  # "c" alone isn't unique: the patch
    file = file_of("d.md", [(0, "edit", "x\ny\n", "x\n", [("y\n", "")])], "x\n")
    assert changes.scope(file, 0)["before"] == "x\ny\n"


def test_crlf_and_bom_are_kept():
    before, after = "﻿a\r\nb\r\n", "﻿a\r\nB\r\n"
    file = file_of("w.md", [(0, "edit", before, after, [("b", "B")])], after)
    assert changes.scope(file, 0)["before"] == before


# The thread route's turn files


def test_turn_files_have_counts_and_context(world, api):
    code, data = api("GET", f"/threads/{SESSION}?steps=0")
    assert code == 200
    files = [t["files"] for t in data["turns"]]
    assert files[0] == [
        {"path": "drafts/post/x.json", "change": "new", "context": False, "added": 4,
         "removed": 0, "rewritten": False},
        {"path": "drafts/post/README.md", "change": "new", "context": False, "added": 3,
         "removed": 0, "rewritten": False}]
    assert files[1] == [
        {"path": "drafts/post/x.json", "change": "edited", "context": False, "added": 1,
         "removed": 1, "rewritten": False},
        {"path": "MEMORY.md", "change": "edited", "context": True, "added": 1, "removed": 0,
         "rewritten": False}]
    assert files[2] == [
        {"path": "drafts/old.md", "change": "edited", "context": False, "added": 1,
         "removed": 0, "rewritten": True},
        {"path": ".agents/skills/posting/SKILL.md", "change": "edited", "context": True,
         "added": 1, "removed": 0, "rewritten": False},
        {"path": "drafts/post/README.md", "change": "edited", "context": False, "added": 0,
         "removed": 2, "rewritten": False}]
    code, data = api("GET", f"/threads/{SESSION}?steps=0&from_turn=2")
    assert data["turns"][0]["files"] == files[2]


def test_live_tool_calls_say_if_they_change_context(world):
    live = chat.Chat.__new__(chat.Chat)  # no harness: only its event tracking is used
    live.agent, live._calls, live._context_files = registry.get("demo"), {}, None
    for path, expected in (("MEMORY.md", True), (".agents/skills/posting/new.md", True),
                           ("drafts/x.md", False), ("AGENTS.md", True)):
        event = live._track({"type": "tool_start", "call": {
            "call_id": path, "kind": "edit", "path": path}})
        assert event["call"]["context"] is expected
    event = live._track({"type": "tool_start", "call": {"call_id": "b", "kind": "shell"}})
    assert "context" not in event["call"]


# GET /threads/<id>/files


def test_file_route_turn_and_chat(world, api):
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&turn=1")
    assert code == 200
    assert data == {"path": "drafts/post/x.json", "scope": "turn", "turn": 1, "context": False,
                    "kind": "text", "created": False, "rewritten": False, "exact": True,
                    "edits": 1, "added": 1, "removed": 1,
                    "diff": ["@@ -1,4 +1,4 @@", " {", '   "text": "hello",', '-  "at": "9am"',
                             '+  "at": "10am"', " }"],
                    "diff_truncated": False,
                    "after_text": '{\n  "text": "hello",\n  "at": "10am"\n}\n'}
    code, data = api("GET", f"/threads/{SESSION}/files?path=./drafts/post/x.json&scope=chat")
    assert code == 200 and data["created"] and data["exact"] and data["turn"] is None
    assert data["edits"] == 2 and (data["added"], data["removed"]) == (4, 0)
    code, data = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=1")
    assert data["context"] is True and "+- likes short posts" in data["diff"]
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/old.md&turn=2")
    assert data["rewritten"] and data["diff"] == [] and data["added"] == 1
    assert data["after_text"] == "a new draft\n"

    # Changed outside the chat since: the chat's change is the agent's own edits.
    (world.root / "drafts" / "post" / "x.json").write_text('{\n  "text": "bye",\n  "at": "11"\n}\n')
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&scope=chat")
    assert code == 200 and data["exact"] is False and data["added"] == 5
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&turn=0")
    assert data["exact"] is True and data["added"] == 4  # before the change: still exact


def test_file_route_images_binary_and_limits(world, api, monkeypatch):
    s = world.session
    s.say(300, "chart and blob")
    s.write(310, "drafts/chart.svg", "<svg/>")
    s.write(312, "drafts/blob.txt", "x")
    s.write(314, "drafts/big.md", "line\n" * 50)
    s.reply(316, "Done.")
    s.save(world.tmp / "tau")
    (world.root / "drafts" / "blob.txt").write_bytes(b"\x00\x01")
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/chart.svg&turn=3")
    assert code == 200 and data["kind"] == "image" and data["diff"] == []
    assert data["after_text"] is None and data["created"] is True
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/blob.txt&scope=chat")
    assert code == 200 and data["kind"] == "binary" and data["after_text"] is None
    monkeypatch.setattr(changes, "DIFF_LINES", 10)
    monkeypatch.setattr(changes, "MAX_READ", 100)
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/big.md&turn=3")
    assert data["diff_truncated"] is True and len(data["diff"]) == 10 and data["added"] == 50
    assert data["after_text"] is None  # over the read limit
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/big.md&scope=chat")
    assert data["exact"] is False and data["added"] == 50  # too big to read: saved diffs


@pytest.mark.parametrize("query,code,reason", [
    ("turn=1", 400, "bad_args"),
    ("path=MEMORY.md", 400, "bad_args"),
    ("path=MEMORY.md&turn=9", 400, "bad_args"),
    ("path=MEMORY.md&turn=x", 400, "bad_args"),
    ("path=MEMORY.md&turn=1&scope=week", 400, "bad_args"),
    ("path=../beta/MEMORY.md&turn=1", 403, "outside"),
    ("path=/etc/hosts&turn=1", 403, "outside"),
    ("path=drafts/never.md&turn=1", 404, "missing"),
    ("path=MEMORY.md&turn=0", 404, "missing"),
])
def test_file_route_errors(world, api, query, code, reason):
    got, data = api("GET", f"/threads/{SESSION}/files?{query}")
    assert (got, data["reason"]) == (code, reason)
    no_absolute_paths(data, world.tmp)


def test_file_route_unknown_session_and_deleted_file(world, api):
    code, data = api("GET", "/threads/nope/files?path=MEMORY.md&turn=1")
    assert (code, data["reason"]) == (404, "unknown_session")
    (world.root / "drafts" / "post" / "x.json").unlink()
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&turn=1")
    assert (code, data["reason"]) == (404, "missing")
    no_absolute_paths(data, world.tmp)
    code, data = api("GET", f"/threads/{SESSION}/files?path={world.root}/MEMORY.md&turn=1")
    assert code == 200 and data["context"] is True  # an absolute path to a context file


# GET /threads/<id>/turns/<n>/learned


def test_learned(world, api):
    code, data = api("GET", f"/threads/{SESSION}/turns/1/learned")
    assert code == 200
    assert data["summary"] == "remember short posts"
    assert data["commits"] == [{"sha": world.learned, "short": world.learned[:7],
                                "subject": "demo: remember short posts"}]
    assert data["files"] == [{"path": "MEMORY.md", "skill": None, "added": 1, "removed": 0,
                              "diff": data["files"][0]["diff"], "diff_truncated": False,
                              "exact": True, "created": False, "rewritten": False}]
    code, data = api("GET", f"/threads/{SESSION}/turns/2/learned")
    assert [f["path"] for f in data["files"]] == [".agents/skills/posting/SKILL.md"]
    assert data["files"][0]["skill"] == "posting" and data["summary"] == "tidy the posting skill"
    code, data = api("GET", f"/threads/{SESSION}/turns/0/learned")
    assert data == {"turn": 0, "summary": None, "files": [], "commits": []}
    assert api("GET", f"/threads/{SESSION}/turns/7/learned")[1]["reason"] == "bad_args"
    assert api("GET", "/threads/nope/turns/0/learned")[1]["reason"] == "unknown_session"


def test_learned_ignores_commits_outside_the_turn(world, api):
    memory = world.root / "MEMORY.md"
    memory.write_text(memory.read_text() + "- later\n")
    commit_all(world.home, "demo: much later", at(10_000))
    code, data = api("GET", f"/threads/{SESSION}/turns/1/learned")
    assert [c["subject"] for c in data["commits"]] == ["demo: remember short posts"]


# POST /threads/<id>/files/undo


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def test_undo_clean_then_redo(world, api):
    memory = world.root / "MEMORY.md"
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert code == 200
    assert data == {"sha": head(world.home), "short": data["short"], "path": "MEMORY.md",
                    "pushed": False, "push_error": None}
    assert memory.read_text() == MEMORY
    message = git(world.home, "log", "-1", "--format=%B")
    assert message.splitlines()[0] == "demo: undo “remember short posts” from chat"
    assert context.TRAILER in message and str(world.tmp) not in message
    assert git(world.home, "status", "--porcelain") == ""
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == "agents/demo/MEMORY.md"
    code, data = api("GET", "/agents/demo/commits?context=1&limit=1")
    assert data["commits"][0]["by"] == "you"
    assert data["commits"][0]["title"] == "undo “remember short posts” from chat"

    code, data = api("POST", f"/agents/demo/commits/{head(world.home)}/revert", {})
    assert code == 200 and "- likes short posts" in memory.read_text()
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert code == 200 and memory.read_text() == MEMORY


def test_undo_three_way_and_conflict(world, api):
    memory = world.root / "MEMORY.md"
    memory.write_text(memory.read_text().replace("- six\n", "- six\n- seven\n"))
    commit_all(world.home, "demo: seven", at(500))
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert code == 200 and memory.read_text() == MEMORY.replace("- six\n", "- six\n- seven\n")

    git(world.home, "revert", "--no-edit", "HEAD")  # the line is back
    memory.write_text(memory.read_text().replace("- likes short posts\n- four\n",
                                                 "- likes short posts!\n- four\n"))
    commit_all(world.home, "demo: stress it", at(600))
    before = head(world.home)
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert (code, data["reason"]) == (409, "changed_outside")
    assert head(world.home) == before and "short posts!" in memory.read_text()
    no_absolute_paths(data, world.tmp)


def test_undo_merges_with_later_turns(world, api):
    memory, s = world.root / "MEMORY.md", world.session
    s.say(300, "renumber")
    s.edit(310, "MEMORY.md", ("- six\n", "- 6\n"))
    s.reply(312, "Renumbered.")
    s.say(400, "stress it")
    s.edit(410, "MEMORY.md", ("- likes short posts\n", "- likes very short posts\n"))
    s.reply(412, "Stressed.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: later turns", at(420))
    before = head(world.home)
    # Turn 4 changed the same line since: a conflict, and nothing is written.
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert (code, data["reason"]) == (409, "conflict")
    assert data["error"] == "MEMORY.md changed since in the same lines; undo it from Context " \
                            "and skills"
    assert head(world.home) == before and "very short" in memory.read_text()
    # Turn 3's change is elsewhere: undoing it keeps turn 4's.
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 3})
    assert code == 200
    assert memory.read_text() == MEMORY.replace("- three\n", "- three\n- likes very short posts\n")
    assert git(world.home, "log", "-1", "--format=%s") == \
        "demo: undo “later turns” from chat"


def test_undo_refusals(world, api):
    undo = f"/threads/{SESSION}/files/undo"
    code, data = api("POST", undo, {"path": "drafts/post/x.json", "turn": 1})
    assert (code, data["reason"]) == (403, "not_context")
    assert api("POST", undo, {"path": "MEMORY.md", "turn": 0})[1]["reason"] == "missing"
    assert api("POST", undo, {"path": "MEMORY.md"})[1]["reason"] == "bad_args"
    assert api("POST", undo, {"turn": 1})[1]["reason"] == "bad_args"
    assert api("POST", undo, {"path": "MEMORY.md", "turn": 1, "push": "yes"})[0] == 400
    assert api("POST", "/threads/nope/files/undo",
               {"path": "MEMORY.md", "turn": 1})[1]["reason"] == "unknown_session"

    memory = world.root / "MEMORY.md"
    memory.write_text(memory.read_text() + "- not committed\n")
    code, data = api("POST", undo, {"path": "MEMORY.md", "turn": 1})
    assert (code, data["reason"]) == (409, "uncommitted")
    git(world.home, "checkout", "--", "agents/demo/MEMORY.md")

    memory.write_text(memory.read_text().replace("- likes short posts\n", "- likes long\n"))
    commit_all(world.home, "demo: changed my mind", at(800))
    code, data = api("POST", undo, {"path": "MEMORY.md", "turn": 1})
    assert (code, data["reason"]) == (409, "changed_outside")
    no_absolute_paths(data, world.tmp)


def test_undo_waits_for_the_index_lock(world, api, monkeypatch):
    lock = world.home / ".git" / "index.lock"
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.3)
    lock.write_text("")
    before = head(world.home)
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert (code, data["reason"]) == (503, "busy") and lock.exists()  # never deleted
    assert head(world.home) == before and "short posts" in (world.root / "MEMORY.md").read_text()
    no_absolute_paths(data, world.tmp)

    monkeypatch.setattr(context, "LOCK_TIMEOUT", 10)
    threading.Timer(0.5, lock.unlink).start()
    started = time.monotonic()
    code, data = api("POST", f"/threads/{SESSION}/files/undo", {"path": "MEMORY.md", "turn": 1})
    assert code == 200 and time.monotonic() - started >= 0.4
    assert (world.root / "MEMORY.md").read_text() == MEMORY


def test_undo_a_skill_and_push(world, api):
    remote = world.tmp / "remote.git"
    git(world.tmp, "init", "-q", "--bare", str(remote))
    git(world.home, "remote", "add", "origin", str(remote))
    git(world.home, "push", "-q", "-u", "origin", "HEAD")
    skill = world.root / ".agents" / "skills" / "posting" / "SKILL.md"
    code, data = api("POST", f"/threads/{SESSION}/files/undo",
                     {"path": ".agents/skills/posting/SKILL.md", "turn": 2, "push": True})
    assert code == 200 and data["pushed"] is True
    assert "no emoji" not in skill.read_text()
    assert git(world.home, "log", "-1", "--format=%s") == \
        "demo: undo “tidy the posting skill” from chat"
    assert git(remote, "rev-parse", "HEAD") == head(world.home)
