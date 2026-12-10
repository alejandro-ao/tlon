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
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_threads import T0, assistant, call, chain, result, user
from tlon import changes, chat, paths, registry, runs, server, threads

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
