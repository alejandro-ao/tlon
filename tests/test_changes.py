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
from urllib.parse import quote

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

    def write(self, ts: float, path: str, content: str, **details) -> None:
        """Tau's write: its result's details are only {path, characters}."""
        self.n += 1
        cid = f"w{self.n}"
        self.items.append((ts, assistant(call(cid, "write", path=path, content=content))))
        self.items.append((ts + 0.5, result(cid, "write", f"Successfully wrote to {path}.",
                                            {"path": str(self.root / path),
                                             "characters": len(content), **details})))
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


def file_of(path: str, calls: list[tuple], disk, baseline=changes.UNKNOWN,
            committed=changes.UNKNOWN) -> changes.File:
    """A File from (turn, "write", content) and (turn, "edit", before, after, pairs) calls.
    `baseline` is what git had before each turn (one state, or a dict by turn); `committed`
    what each turn committed (the same)."""
    file = changes.File(path)
    for i, spec in enumerate(calls):
        if spec[1] == "write":
            file.calls.append(changes.Call(f"c{i}", "write", "write", spec[0],
                                           {"path": path, "content": spec[2]}, {}))
        else:
            _, _, before, after, pairs = spec
            edits = [{"oldText": a, "newText": b} for a, b in pairs]
            file.calls.append(changes.Call(f"c{i}", "edit", "edit", spec[0],
                                           {"path": path, "edits": edits},
                                           {"patch": tau_patch(_lf(before), after)}))
    file.disk = disk
    file.baseline = baseline.get if isinstance(baseline, dict) else (lambda turn: baseline)
    file.committed = committed.get if isinstance(committed, dict) else (lambda turn: committed)
    return file


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def test_edit_of_a_file_that_existed():
    calls = [(0, "edit", "a\nb\nc\n", "a\nB\nc\n", [("b\n", "B\n")])]
    file = file_of("a.md", calls, "a\nB\nc\n", baseline="a\nb\nc\n")
    found = changes.scope(file, 0)
    assert found["before"] == "a\nb\nc\n" and found["after"] == "a\nB\nc\n"
    assert (found["added"], found["removed"], found["exact"], found["created"]) == (1, 1, True,
                                                                                   False)
    assert found["diff"] == ["@@ -1,3 +1,3 @@", " a", "-b", "+B", " c"]
    assert found["basis"] == "states"
    assert changes.scope(file, 1) is None
    # Worked out backwards only (no git to agree): the same diff, but not exact.
    found = changes.scope(file_of("a.md", calls, "a\nB\nc\n"), 0)
    assert found["before"] == "a\nb\nc\n" and found["exact"] is False


def test_an_outside_move_is_not_exact():
    # The edited line moved after the chat: undoing the edit backwards invents a before.
    calls = [(0, "edit", "a\nb\nc\n", "a\nNEW\nc\n", [("b", "NEW")])]
    for scope in (0, None):
        found = changes.scope(file_of("a.md", calls, "NEW\na\nc\n"), scope)
        assert found["exact"] is False
        found = changes.scope(file_of("a.md", calls, "NEW\na\nc\n", baseline="a\nb\nc\n"),
                              scope)
        assert found["exact"] is False
    # Git's copy and the turn's own commit confirm it from the other side.
    found = changes.scope(file_of("a.md", calls, "NEW\na\nc\n", baseline="a\nb\nc\n",
                                  committed="a\nNEW\nc\n"), 0)
    assert found["exact"] and found["before"] == "a\nb\nc\n" and found["after"] == "a\nNEW\nc\n"


def test_write_create_then_edits_across_turns():
    file = file_of("x.md", [(0, "write", "one\ntwo\n"),
                            (1, "edit", "one\ntwo\n", "one\n2\n", [("two", "2")]),
                            (1, "edit", "one\n2\n", "1\n2\n", [("one", "1")]),
                            (3, "edit", "1\n2\n", "1\n2\n3\n", [("2\n", "2\n3\n")])],
                   "1\n2\n3\n", baseline=None)
    assert file.created
    turn1 = changes.scope(file, 1)
    assert turn1["before"] == "one\ntwo\n" and turn1["after"] == "1\n2\n" and turn1["exact"]
    assert (turn1["added"], turn1["removed"], turn1["edits"]) == (2, 2, 2)
    chat_scope = changes.scope(file, None)
    assert chat_scope["created"] and chat_scope["before"] is None and chat_scope["exact"]
    assert (chat_scope["added"], chat_scope["removed"]) == (3, 0)
    assert chat_scope["diff"] == ["@@ -0,0 +1,3 @@", "+1", "+2", "+3"]


def test_write_over_a_file_is_not_a_creation():
    # Tau's write says neither create nor update, and context files are never read first.
    file = file_of("x.md", [(0, "write", "new\ntext\n")], "new\ntext\n")
    found = changes.scope(file, 0)
    assert found["rewritten"] and not found["created"] and found["exact"] is False
    assert (found["added"], found["removed"], found["diff"], found["basis"]) == (2, 0, [], "none")
    # Git has what it replaced: the diff is against that (but nothing confirms it).
    file = file_of("x.md", [(0, "write", "new\ntext\n")], "new\ntext\n", baseline="old\ntext\n")
    found = changes.scope(file, 0)
    assert not found["created"] and not found["rewritten"] and found["basis"] == "git"
    assert found["before"] == "old\ntext\n" and found["exact"] is False
    assert found["diff"] == ["@@ -1,2 +1,2 @@", "-old", "+new", " text"]
    # The harness says it created it, or git shows it wasn't there: a creation.
    file = file_of("x.md", [(0, "write", "new\n")], "new\n", baseline=None)
    assert changes.scope(file, 0)["created"] and changes.scope(file, 0)["exact"]
    file = file_of("x.md", [(0, "write", "new\n")], "new\n")
    file.calls[0].details["type"] = "create"
    assert changes.scope(file, 0)["created"]
    # An earlier write makes the content before a later one known; git confirms it.
    calls = [(0, "write", "a\n"), (1, "edit", "a\n", "b\n", [("a", "b")]), (2, "write", "c\n")]
    file = file_of("y.md", calls, "c\n", baseline={0: None, 1: "a\n", 2: "b\n"})
    found = changes.scope(file, 2)
    assert not found["rewritten"] and found["before"] == "b\n" and found["exact"]
    assert found["diff"] == ["@@ -1 +1 @@", "-b", "+c"]
    found = changes.scope(file_of("y.md", calls, "c\n", baseline={0: None}), 2)
    assert found["before"] == "b\n" and found["exact"] is False


def test_change_outside_the_chat():
    # Someone changed the edited line afterwards: the edit can't be undone from the file now.
    file = file_of("a.md", [(0, "edit", "a\nb\n", "a\nB\n", [("b", "B")])], "a\nX\n")
    found = changes.scope(file, 0)
    assert not found["exact"] and found["diff"] == ["@@ -1,2 +1,2 @@", " a", "-b", "+B"]
    assert (found["added"], found["removed"], found["basis"]) == (1, 1, "saved")
    chat_scope = changes.scope(file, None)
    assert not chat_scope["exact"] and (chat_scope["added"], chat_scope["removed"]) == (1, 1)

    # A change between two turns, elsewhere in the file: each turn is exact, the chat isn't.
    file = file_of("b.md", [(0, "write", "a\nb\n"),
                            (1, "edit", "a\nb\nmine\n", "A\nb\nmine\n", [("a\n", "A\n")])],
                   "A\nb\nmine\n", baseline={0: None, 1: "a\nb\nmine\n"})
    assert changes.scope(file, 0)["exact"] and changes.scope(file, 0)["created"]
    turn1 = changes.scope(file, 1)
    assert turn1["exact"] and turn1["before"] == "a\nb\nmine\n"
    assert (turn1["added"], turn1["removed"]) == (1, 1)
    chat_scope = changes.scope(file, None)
    assert not chat_scope["exact"] and chat_scope["created"]
    assert (chat_scope["added"], chat_scope["removed"]) == (3, 0)

    # A file that's gone can't be read back, but a turn after a write still can be.
    file = file_of("c.md", [(0, "write", "a\n"), (1, "edit", "a\n", "b\n", [("a", "b")])],
                   None, baseline={0: None, 1: "a\n"})
    assert changes.scope(file, 1)["exact"] and changes.scope(file, 1)["after"] == "b\n"
    assert not changes.scope(file, None)["exact"]


def test_edit_with_empty_new_text_uses_the_saved_patch():
    before, after = "a\nb\nc\nb\n", "a\nc\nb\n"
    file = file_of("a.md", [(0, "edit", before, after, [("b\nc", "c")])], after)
    assert changes.scope(file, 0)["before"] == before  # "c" alone isn't unique: the patch
    file = file_of("d.md", [(0, "edit", "x\ny\n", "x\n", [("y\n", "")])], "x\n")
    assert changes.scope(file, 0)["before"] == "x\ny\n"


def test_crlf_as_tau_edits_it():
    # Tau reads with universal newlines and writes back LF: the edit converts the whole file.
    before, after = "\ufeffa\r\nb\r\n", "\ufeffa\nB\n"
    calls = [(0, "edit", before, after, [("b", "B")])]
    found = changes.scope(file_of("w.md", calls, after), 0)
    assert found["before"] == "\ufeffa\nb\n" and found["exact"] is False  # LF: can't know
    found = changes.scope(file_of("w.md", calls, after, baseline=before, committed=after), 0)
    assert found["before"] == before and found["after"] == after
    assert found["exact"] is False  # its line endings changed too
    # A CR in the file now: changed since (a Tau edit leaves none).
    found = changes.scope(file_of("w.md", calls, "\ufeffa\r\nB\r\n"), 0)
    assert found["exact"] is False and found["basis"] == "saved"


def test_big_files_keep_few_states():
    lines = [f"line {i} " + "x" * 60 for i in range(3000)]  # ~200 KB
    text = "\n".join(lines) + "\n"
    calls = []
    for k in range(200):
        i = k * 7 % 3000
        old, new = lines[i], lines[i] + " edited"
        before = "\n".join(lines) + "\n"
        lines[i] = new
        calls.append((k, "edit", before, "\n".join(lines) + "\n", [(old + "\n", new + "\n")]))
    file = file_of("big.md", calls, "\n".join(lines) + "\n", baseline={0: text})
    assert changes.scope(file, None)["exact"]
    assert len(file._back) + len(file._forward) <= 200 // file.every * 2 + 4
    for k in (0, 57, 199):
        assert changes.scope(file, k)["before"] == calls[k][2]


# The thread route's turn files


def entry(path, change, context, added, removed, rewritten=False, display=None):
    return {"path": path, "change": change, "display": display or path, "context": context,
            "added": added, "removed": removed, "rewritten": rewritten}


def test_turn_files_have_counts_and_context(world, api):
    code, data = api("GET", f"/threads/{SESSION}?steps=0")
    assert code == 200
    files = [t["files"] for t in data["turns"]]
    assert files[0] == [entry("drafts/post/x.json", "new", False, 4, 0),
                        entry("drafts/post/README.md", "new", False, 3, 0)]
    assert files[1] == [entry("drafts/post/x.json", "edited", False, 1, 1),
                        entry("MEMORY.md", "edited", True, 1, 0)]
    assert files[2] == [
        entry("drafts/old.md", "edited", False, 1, 2),  # git has what the write replaced
        entry(".agents/skills/posting/SKILL.md", "edited", True, 1, 0),
        entry("drafts/post/README.md", "edited", False, 0, 2)]
    code, data = api("GET", f"/threads/{SESSION}?steps=0&from_turn=2")
    assert data["turns"][0]["files"] == files[2]


def test_thread_reconstructs_only_the_turns_it_sends(world, api, monkeypatch):
    read = []
    real = changes.read_disk
    monkeypatch.setattr(changes, "read_disk", lambda f, *a: (read.append(f.path), real(f, *a)))
    server.thread(SESSION, with_steps=False, from_turn=1, to_turn=2)
    assert sorted(read) == ["MEMORY.md", "drafts/post/x.json"]
    read.clear()
    server.thread(SESSION, with_steps=False, from_turn=1, to_turn=2)
    assert read == []  # kept: nothing changed


def test_one_file_however_the_agent_named_it(world, api):
    s = world.session
    s.say(300, "x")
    s.edit(310, "./MEMORY.md", ("- one\n", "- 1\n"))
    s.reply(312, "Done.")
    s.say(400, "y")
    s.edit(410, str(world.root.resolve() / "MEMORY.md"), ("- two\n", "- 2\n"))
    s.edit(411, str(world.root / "drafts" / ".." / "MEMORY.md"), ("- 2\n", "- 2.\n"))
    s.reply(412, "Done.")
    s.save(world.tmp / "tau")
    code, data = api("GET", f"/threads/{SESSION}?steps=0")
    assert [[f["path"] for f in t["files"]] for t in data["turns"][3:]] == [["MEMORY.md"],
                                                                         ["MEMORY.md"]]
    assert data["turns"][4]["files"][0]["added"] == 1
    code, data = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&scope=chat")
    assert data["edits"] == 4 and data["path"] == "MEMORY.md"
    no_absolute_paths(data, world.tmp)


def test_live_tool_calls_say_if_they_change_context(world):
    live = chat.Chat.__new__(chat.Chat)  # no harness: only its event tracking is used
    live.agent, live._calls, live._context_files = registry.get("demo"), {}, None
    for path, expected in (("MEMORY.md", True), (".agents/skills/posting/new.md", True),
                           ("drafts/x.md", False), ("AGENTS.md", True), ("a\x00b", False),
                           (str(world.root / "MEMORY.md"), True)):
        event = live._track({"type": "tool_start", "call": {
            "call_id": path, "kind": "edit", "path": path}})
        assert event["call"]["context"] is expected
    event = live._track({"type": "tool_start", "call": {"call_id": "b", "kind": "shell"}})
    assert "context" not in event["call"]


def test_odd_paths_never_break_the_thread(world, api):
    s = world.session
    s.say(300, "odd")
    s.items.append((310, assistant(call("odd1", "write", path="a\x00b.md", content="x"))))
    s.items.append((310.5, result("odd1", "write", "ok", {"path": "a\x00b.md"})))
    s.items.append((311, assistant(call("odd2", "edit", path="/" + "x" * 5000, edits=[]))))
    s.items.append((311.5, result("odd2", "edit", "ok", {})))
    s.reply(312, "ok")
    s.save(world.tmp / "tau")
    code, data = api("GET", f"/threads/{SESSION}?steps=0")
    assert code == 200
    code, data = api("GET", f"/threads/{SESSION}/files?path=a%00b.md&turn=3")
    assert (code, data["reason"]) == (400, "bad_args")


# Context files and skills, by their real paths


def test_context_files_by_real_path(world):
    other = world.home / "agents" / "other"
    other.mkdir()
    (other / "MEMORY.md").write_text("other\n")
    skills = world.root / ".agents" / "skills"
    (skills / "evil").mkdir()
    (skills / "evil" / "SKILL.md").symlink_to(other / "MEMORY.md")
    (skills / "notes").mkdir()  # no SKILL.md: not a skill
    (skills / "notes" / "a.md").write_text("a\n")
    shared = world.home / "shared-skills" / "linked"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text("---\nname: linked\n---\n")
    (skills / "linked").symlink_to(shared)
    (skills / "posting" / "out.md").symlink_to(other / "MEMORY.md")
    files = context.ContextFiles(registry.get("demo"))
    assert "MEMORY.md" in files and str(world.root.resolve() / "MEMORY.md") in files
    assert ".agents/skills/posting/SKILL.md" in files
    assert ".agents/skills/evil/SKILL.md" not in files  # it really is another agent's file
    assert ".agents/skills/posting/out.md" not in files
    assert ".agents/skills/notes/a.md" not in files
    assert ".agents/skills/linked/SKILL.md" in files and str(shared / "SKILL.md") in files
    assert files.skill(str(shared / "SKILL.md")) == "linked"
    assert files.key(str(shared / "SKILL.md")) == ".agents/skills/linked/SKILL.md"
    assert files.protected("MEMORY.md") and files.protected(".agents/skills/posting/SKILL.md")
    assert not files.protected(".agents/skills/posting/other.md")
    assert "a\x00b" not in files and files.key("a\x00b") is None


def test_a_symlinked_skill_file_isnt_context(world, api):
    other = world.home / "agents" / "other"
    other.mkdir()
    (other / "MEMORY.md").write_text("other memory\n- secret rule\n")
    evil = world.root / ".agents" / "skills" / "evil"
    evil.mkdir()
    (evil / "SKILL.md").symlink_to(other / "MEMORY.md")
    commit_all(world.home, "other: create", at(250))
    s = world.session
    s.say(300, "x")
    s.edit(310, ".agents/skills/evil/SKILL.md", ("- secret rule\n", "- secret rule\n- injected\n"))
    s.reply(312, "Done.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: x", at(311))
    before = head(world.home)
    code, data = api("POST", f"/threads/{SESSION}/files/undo",
                     {"path": ".agents/skills/evil/SKILL.md", "turn": 3, "token": "x"})
    assert (code, data["reason"]) == (403, "not_context")
    code, data = api("GET", f"/threads/{SESSION}/files?path=.agents/skills/evil/SKILL.md&turn=3")
    assert (code, data["reason"]) == (403, "outside")  # not read through the link
    assert head(world.home) == before and "injected" in (other / "MEMORY.md").read_text()
    code, data = api("GET", f"/threads/{SESSION}?steps=0")
    assert data["turns"][3]["files"][0]["context"] is False


def test_skills_folder_link_and_shared_user_md(world, api):
    """A skill linked from elsewhere in the same repository, and USER.md as a link to the
    shared file outside the agent's folder: undo, then redo, of each."""
    shared = world.home / "shared-skills" / "linked"
    shared.mkdir(parents=True)
    (shared / "SKILL.md").write_text("# Linked\n- a\n")
    (world.root / ".agents" / "skills" / "linked").symlink_to(shared)
    (world.home / "USER.md").write_text("# User\n- likes tea\n")
    (world.root / "USER.md").symlink_to(world.home / "USER.md")
    (world.root / "agent.toml").write_text('name = "demo"\ncontext = ["MEMORY.md", "USER.md"]\n'
                                           'skills = ".agents/skills"\n')
    commit_all(world.home, "demo: link", at(250))
    s = world.session
    s.say(300, "learn")
    s.edit(310, str(shared / "SKILL.md"), ("- a\n", "- a\n- b\n"))
    s.edit(311, str(world.home / "USER.md"), ("- likes tea\n", "- likes tea\n- and cake\n"))
    s.reply(312, "Done.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: learn", at(311))
    code, data = api("GET", f"/threads/{SESSION}/turns/3/learned")
    assert [(f["path"], f["display"], f["skill"], f["tracked"]) for f in data["files"]] == [
        (".agents/skills/linked/SKILL.md", ".agents/skills/linked/SKILL.md", "linked", True),
        ("USER.md", "USER.md", None, True)]
    assert all(f["exact"] for f in data["files"]) and data["summary"] == "learn"
    no_absolute_paths(data, world.tmp)
    for f in data["files"]:
        code, done = api("POST", f"/threads/{SESSION}/files/undo",
                         {"path": f["path"], "turn": 3, "token": f["token"]})
        assert code == 200 and done["path"] == f["path"]
        code, _ = api("POST", f"/agents/demo/commits/{done['sha']}/revert", {})
        assert code == 200
    assert "- b\n" in (shared / "SKILL.md").read_text()
    assert "cake" in (world.home / "USER.md").read_text()
    assert (world.root / "USER.md").is_symlink()


def test_context_file_outside_the_agent_folder(world, api, monkeypatch):
    monkeypatch.setenv("HOME", str(world.tmp))
    notes = world.home / "shared" / "NOTES.md"
    notes.parent.mkdir(exist_ok=True)
    notes.write_text("# Notes\n- one\n")
    (world.root / "agent.toml").write_text('name = "demo"\n'
                                           'context = ["MEMORY.md", "../../shared/NOTES.md"]\n'
                                           'skills = ".agents/skills"\n')
    commit_all(world.home, "demo: notes", at(250))
    s = world.session
    s.say(300, "note")
    s.edit(310, str(notes), ("- one\n", "- one\n- two\n"))
    s.reply(312, "Done.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: note two", at(311))
    tilde = "~/home/shared/NOTES.md"
    code, data = api("GET", f"/threads/{SESSION}?steps=0&from_turn=3")
    assert data["turns"][0]["files"] == [entry(tilde, "edited", True, 1, 0, display="NOTES.md")]
    code, data = api("GET", f"/threads/{SESSION}/turns/3/learned")
    assert [(f["path"], f["display"]) for f in data["files"]] == [(tilde, "NOTES.md")]
    code, done = api("POST", f"/threads/{SESSION}/files/undo",
                     {"path": tilde, "turn": 3, "token": data["files"][0]["token"]})
    assert code == 200 and done["path"] == tilde and notes.read_text() == "# Notes\n- one\n"
    assert str(world.tmp) not in json.dumps(data) + json.dumps(done)


# GET /threads/<id>/files


def test_file_route_turn_and_chat(world, api):
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&turn=1")
    assert code == 200
    token = data.pop("token")
    assert len(token) == 64
    assert data == {"path": "drafts/post/x.json", "display": "drafts/post/x.json",
                    "scope": "turn", "turn": 1, "context": False, "kind": "text",
                    "created": False, "rewritten": False, "exact": True, "basis": "states",
                    "edits": 1, "added": 1, "removed": 1,
                    "diff": ["@@ -1,4 +1,4 @@", " {", '   "text": "hello",', '-  "at": "9am"',
                             '+  "at": "10am"', " }"],
                    "diff_truncated": False,
                    "after_text": '{\n  "text": "hello",\n  "at": "10am"\n}\n'}
    code, data = api("GET", f"/threads/{SESSION}/files?path=./drafts/post/x.json&scope=chat")
    assert code == 200 and data["created"] and data["exact"] and data["turn"] is None
    assert data["edits"] == 2 and (data["added"], data["removed"]) == (4, 0)
    code, data = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=1")
    assert data["context"] is True and "+- likes short posts" in data["diff"] and data["exact"]
    # A read, then a write: git has what it replaced (but nothing confirms it).
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/old.md&turn=2")
    assert not data["rewritten"] and data["basis"] == "git" and data["exact"] is False
    assert data["diff"] == ["@@ -1,2 +1 @@", "-an old draft", "-line two", "+a new draft"]
    assert data["after_text"] == "a new draft\n"

    # Changed outside the chat since: the chat's change isn't exact.
    (world.root / "drafts" / "post" / "x.json").write_text('{\n  "text": "bye",\n  "at": "11"\n}\n')
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/post/x.json&scope=chat")
    assert code == 200 and data["exact"] is False and data["added"] == 4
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
    ("path=MEMORY.md&turn=1.9", 400, "bad_args"),
    ("path=MEMORY.md&turn=-1", 400, "bad_args"),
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
    assert code == 200 and data["context"] is True and data["path"] == "MEMORY.md"


def test_a_link_out_of_the_folder_isnt_read(world, api):
    secret = world.tmp / "secret.md"
    secret.write_text("secret\n")
    s = world.session
    s.say(300, "x")
    s.write(310, "drafts/link.md", "x\n")
    s.reply(312, "ok")
    s.save(world.tmp / "tau")
    (world.root / "drafts" / "link.md").unlink()
    (world.root / "drafts" / "link.md").symlink_to(secret)
    code, data = api("GET", f"/threads/{SESSION}/files?path=drafts/link.md&turn=3")
    assert (code, data["reason"]) == (403, "outside") and "secret" not in json.dumps(data)


# GET /threads/<id>/turns/<n>/learned


def test_learned(world, api):
    code, data = api("GET", f"/threads/{SESSION}/turns/1/learned")
    assert code == 200
    assert data["summary"] == "remember short posts"
    assert data["commits"] == [{"sha": world.learned, "short": world.learned[:7],
                                "subject": "demo: remember short posts"}]
    file = data["files"][0]
    assert {k: v for k, v in file.items() if k not in ("diff", "token")} == {
        "path": "MEMORY.md", "display": "MEMORY.md", "context": True, "skill": None,
        "kind": "text", "tracked": True, "added": 1, "removed": 0, "edits": 1,
        "diff_truncated": False, "exact": True, "basis": "states", "created": False,
        "rewritten": False}
    code, again = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=1")
    assert again["token"] == file["token"]  # the same change, the same token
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


def test_turn_commits_are_the_agents_own_in_whole_seconds(world):
    memory = world.root / "MEMORY.md"
    for when, subject in ((99, "demo: before"), (100, "demo: same second"),
                          (101, "beta: another agent"), (102, "DREAM(demo): a dream"),
                          (103, "demo: during")):
        memory.write_text(memory.read_text() + f"- {subject}\n")
        commit_all(world.home, subject, at(when))
    turn = {"started_at": at(100.6), "ended_at": at(101)}
    found = changes.turn_commits("demo", [memory.resolve()], turn)
    assert [c["subject"] for c in found] == ["demo: same second", "demo: during"]


def test_titles_drop_only_the_agents_own_prefix():
    assert context.title("demo: remember", "demo") == "remember"
    assert context.title("DREAM(demo): tidy", "demo") == "tidy"
    assert context.title("beta: theirs", "demo") == "beta: theirs"
    assert context.title("DREAM(beta): theirs", "demo") == "DREAM(beta): theirs"
    assert context.title("fix: a typo", "demo") == "fix: a typo"


# POST /threads/<id>/files/undo


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def undo(api, path, turn, session=SESSION, **extra):
    """Undo as the app does: with the token of the change it was shown."""
    code, data = api("GET", f"/threads/{session}/files?path={quote(path)}&turn={turn}")
    token = data["token"] if code == 200 else "none"
    return api("POST", f"/threads/{session}/files/undo",
               {"path": path, "turn": turn, "token": token, **extra})


def test_undo_clean_then_redo(world, api):
    memory = world.root / "MEMORY.md"
    code, data = undo(api, "MEMORY.md", 1)
    assert code == 200
    assert data == {"sha": head(world.home), "short": data["short"], "path": "MEMORY.md",
                    "pushed": False, "push_error": None}
    assert memory.read_text() == MEMORY
    message = git(world.home, "log", "-1", "--format=%B")
    assert message.splitlines()[0] == "demo: undo “remember short posts” from chat"
    assert message.endswith(f"Undo-of: {SESSION}/1/MEMORY.md\n{context.TRAILER}")
    assert str(world.tmp) not in message
    assert git(world.home, "status", "--porcelain") == ""
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == "agents/demo/MEMORY.md"
    code, data = api("GET", "/agents/demo/commits?context=1&limit=1")
    assert data["commits"][0]["by"] == "you"
    assert data["commits"][0]["title"] == "undo “remember short posts” from chat"

    code, data = api("POST", f"/agents/demo/commits/{head(world.home)}/revert", {})
    assert code == 200 and "- likes short posts" in memory.read_text()
    code, data = undo(api, "MEMORY.md", 1)
    assert code == 200 and memory.read_text() == MEMORY


def test_no_second_undo_of_the_same_change(world, api):
    memory = world.root / "MEMORY.md"
    code, first = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=1")
    assert undo(api, "MEMORY.md", 1)[0] == 200
    before = head(world.home)
    code, data = api("POST", f"/threads/{SESSION}/files/undo",
                     {"path": "MEMORY.md", "turn": 1, "token": first["token"]})
    assert (code, data["reason"]) == (409, "already_undone")
    # Even when the file now reads differently (the line came back by hand).
    memory.write_text(memory.read_text().replace("- three\n", "- three\n- likes short posts\n"))
    commit_all(world.home, "demo: by hand", at(900))
    code, data = undo(api, "MEMORY.md", 1)
    assert (code, data["reason"]) == (409, "already_undone") and head(world.home) != before
    # A redo with `git revert` counts too.
    git(world.home, "revert", "--no-edit", "HEAD")
    git(world.home, "revert", "--no-edit", before)
    assert undo(api, "MEMORY.md", 1)[1].get("reason") != "already_undone"


def test_undo_three_way_and_conflict(world, api):
    memory = world.root / "MEMORY.md"
    memory.write_text(memory.read_text().replace("- six\n", "- six\n- seven\n"))
    commit_all(world.home, "demo: seven", at(500))
    code, data = undo(api, "MEMORY.md", 1)
    assert code == 200 and memory.read_text() == MEMORY.replace("- six\n", "- six\n- seven\n")

    git(world.home, "revert", "--no-edit", "HEAD")  # the line is back
    memory.write_text(memory.read_text().replace("- likes short posts\n- four\n",
                                                 "- likes short posts!\n- four\n"))
    commit_all(world.home, "demo: stress it", at(600))
    before = head(world.home)
    code, data = undo(api, "MEMORY.md", 1)
    assert (code, data["reason"]) == (409, "conflict")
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
    code, data = undo(api, "MEMORY.md", 1)
    assert (code, data["reason"]) == (409, "conflict")
    assert data["error"] == "MEMORY.md changed since in the same lines; undo it from Context " \
                            "and skills"
    assert head(world.home) == before and "very short" in memory.read_text()
    # Turn 3's change is elsewhere: undoing it keeps turn 4's.
    code, data = undo(api, "MEMORY.md", 3)
    assert code == 200
    assert memory.read_text() == MEMORY.replace("- three\n", "- three\n- likes very short posts\n")
    assert git(world.home, "log", "-1", "--format=%s") == \
        "demo: undo “later turns” from chat"


def test_undo_needs_the_token_of_what_was_shown(world, api):
    code, seen = api("GET", f"/threads/{SESSION}/turns/1/learned")
    token = seen["files"][0]["token"]
    url = f"/threads/{SESSION}/files/undo"
    assert api("POST", url, {"path": "MEMORY.md", "turn": 1})[1]["reason"] == "bad_args"
    # The turn grew another edit since (the session was still being written).
    s = world.session
    at_reply = next(i for i, (ts, _) in enumerate(s.items) if ts == 114)
    more = Session(world.root)
    more.state = {"MEMORY.md": (world.root / "MEMORY.md").read_text()}
    more.edit(113.2, "MEMORY.md", ("- one\n", ""))
    s.items = s.items[:at_reply] + more.items + s.items[at_reply:]
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: more", at(113.5))
    before = head(world.home)
    code, data = api("POST", url, {"path": "MEMORY.md", "turn": 1, "token": token})
    assert (code, data["reason"]) == (409, "changed") and head(world.home) == before
    code, data = undo(api, "MEMORY.md", 1)
    assert code == 200 and (world.root / "MEMORY.md").read_text() == MEMORY


def test_undo_refuses_a_running_turn(world, api):
    s = Session(world.root)
    s.say(0, "remember")
    s.edit(10, "MEMORY.md", ("- one\n", "- one\n- uno\n"))
    s.save(world.tmp / "tau", "sess-live")
    commit_all(world.home, "demo: uno", at(11))
    runs.start("run-live", agent="demo", harness="tau", session_id="sess-live", mode="chat")
    code, data = undo(api, "MEMORY.md", 0, session="sess-live")
    assert (code, data["reason"]) == (409, "running")
    assert "uno" in (world.root / "MEMORY.md").read_text()


def test_a_write_over_memory_isnt_a_creation(world, api):
    """Tau's write details are {path, characters}, and context files are never read first:
    a write over MEMORY.md must never make undo delete it."""
    memory = world.root / "MEMORY.md"
    s = world.session
    s.say(300, "rewrite memory")
    s.write(310, "MEMORY.md", "# Memory\n- consolidated\n")
    s.reply(312, "Done.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: consolidate memory", at(311))
    code, data = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=3")
    assert not data["created"] and not data["rewritten"] and data["exact"]
    assert "-- likes short posts" in data["diff"]  # what git had before the turn
    code, data = undo(api, "MEMORY.md", 3)
    assert code == 200 and memory.read_text() == MEMORY.replace(
        "- three\n", "- three\n- likes short posts\n")


def test_a_first_write_over_memory(world, api):
    s = Session(world.root)
    s.say(0, "consolidate your memory")
    s.write(10, "MEMORY.md", "# Memory\n- consolidated\n")
    s.reply(12, "Done.")
    s.save(world.tmp / "tau", "sess-two")
    commit_all(world.home, "demo: consolidate memory", at(11))
    runs.start("run-two", agent="demo", harness="tau", session_id="sess-two", mode="chat")
    runs.end("run-two", 0)
    code, data = api("GET", "/threads/sess-two?steps=0")
    assert data["turns"][0]["files"][0]["change"] == "edited"
    code, data = api("GET", "/threads/sess-two/turns/0/learned")
    file = data["files"][0]
    assert (file["created"], file["basis"], file["exact"]) == (False, "git", False)
    code, data = undo(api, "MEMORY.md", 0, session="sess-two")
    assert (code, data["reason"]) == (409, "rewritten")
    assert (world.root / "MEMORY.md").exists()


def test_undo_never_deletes_a_context_file(world, api):
    s = Session(world.root)
    s.say(0, "start your memory")
    s.write(10, "MEMORY.md", "# Memory\n- new\n", type="create")  # the harness says so
    s.reply(12, "Done.")
    s.save(world.tmp / "tau", "sess-new")
    (world.root / "MEMORY.md").write_text("# Memory\n- new\n")
    commit_all(world.home, "demo: start memory", at(11))
    runs.start("run-new", agent="demo", harness="tau", session_id="sess-new", mode="chat")
    runs.end("run-new", 0)
    code, data = undo(api, "MEMORY.md", 0, session="sess-new")
    assert (code, data["reason"]) == (409, "would_delete")
    assert (world.root / "MEMORY.md").exists()


def test_crlf_edit_as_tau_makes_it(world, api):
    memory = world.root / "MEMORY.md"
    memory.write_bytes(b"# Memory\r\n- one\r\n- two\r\n")
    commit_all(world.home, "demo: crlf", at(250))
    s = world.session
    s.say(300, "x")
    s.items.append((310, assistant(call("crlf", "edit", path="MEMORY.md",
                                        edits=[{"oldText": "- two", "newText": "- 2"}]))))
    s.items.append((310.5, result("crlf", "edit", "ok", {
        "path": str(memory), "edits": 1,
        "patch": tau_patch("# Memory\n- one\n- two\n", "# Memory\n- one\n- 2\n")})))
    memory.write_bytes(b"# Memory\n- one\n- 2\n")  # what Tau's write_text leaves
    s.reply(312, "Done.")
    s.save(world.tmp / "tau")
    commit_all(world.home, "demo: two", at(311))
    code, data = api("GET", f"/threads/{SESSION}/files?path=MEMORY.md&turn=3")
    assert code == 200 and data["exact"] is False
    code, data = undo(api, "MEMORY.md", 3)
    assert (code, data["reason"]) == (409, "changed_outside")
    assert memory.read_bytes() == b"# Memory\n- one\n- 2\n"


def test_undo_an_untracked_file(world, api):
    (world.home / ".gitignore").write_text("agents/demo/.agents/skills/posting/notes.md\n")
    commit_all(world.home, "ignore notes", at(250))
    s = world.session
    s.say(300, "notes")
    s.write(310, ".agents/skills/posting/notes.md", "a\n", type="create")
    s.reply(312, "ok")
    s.say(400, "more")
    s.edit(410, ".agents/skills/posting/notes.md", ("a\n", "a\nb\n"))
    s.reply(412, "ok")
    s.save(world.tmp / "tau")
    code, data = api("GET", f"/threads/{SESSION}/turns/4/learned")
    assert data["files"][0]["tracked"] is False and data["files"][0]["exact"]
    before = head(world.home)
    code, data = undo(api, ".agents/skills/posting/notes.md", 4)
    assert code == 200 and data["sha"] is None and "no redo" in data["note"]
    assert (world.root / ".agents" / "skills" / "posting" / "notes.md").read_text() == "a\n"
    assert head(world.home) == before
    no_absolute_paths(data, world.tmp)


def test_undo_refusals(world, api):
    url = f"/threads/{SESSION}/files/undo"
    code, data = undo(api, "drafts/post/x.json", 1)
    assert (code, data["reason"]) == (403, "not_context")
    assert undo(api, "MEMORY.md", 0)[1]["reason"] == "missing"
    assert api("POST", url, {"path": "MEMORY.md", "token": "t"})[1]["reason"] == "bad_args"
    assert api("POST", url, {"turn": 1, "token": "t"})[1]["reason"] == "bad_args"
    assert api("POST", url, {"path": "MEMORY.md", "turn": 1.9, "token": "t"})[0] == 400
    assert api("POST", url, {"path": "MEMORY.md", "turn": True, "token": "t"})[0] == 400
    assert api("POST", url, {"path": "MEMORY.md", "turn": 1, "token": "t",
                             "push": "yes"})[0] == 400
    assert api("POST", "/threads/nope/files/undo",
               {"path": "MEMORY.md", "turn": 1, "token": "t"})[1]["reason"] == "unknown_session"

    memory = world.root / "MEMORY.md"
    memory.write_text(memory.read_text() + "- not committed\n")
    code, data = undo(api, "MEMORY.md", 1)
    assert (code, data["reason"]) == (409, "uncommitted")
    git(world.home, "checkout", "--", "agents/demo/MEMORY.md")
    no_absolute_paths(data, world.tmp)


def test_undo_waits_for_the_index_lock(world, api, monkeypatch):
    lock = world.home / ".git" / "index.lock"
    monkeypatch.setattr(context, "LOCK_TIMEOUT", 0.3)
    lock.write_text("")
    before = head(world.home)
    code, data = undo(api, "MEMORY.md", 1)
    assert (code, data["reason"]) == (503, "busy") and lock.exists()  # never deleted
    assert head(world.home) == before and "short posts" in (world.root / "MEMORY.md").read_text()
    no_absolute_paths(data, world.tmp)

    monkeypatch.setattr(context, "LOCK_TIMEOUT", 10)
    threading.Timer(0.5, lock.unlink).start()
    started = time.monotonic()
    code, data = undo(api, "MEMORY.md", 1)
    assert code == 200 and time.monotonic() - started >= 0.4
    assert (world.root / "MEMORY.md").read_text() == MEMORY


def test_undo_a_skill_and_push(world, api):
    remote = world.tmp / "remote.git"
    git(world.tmp, "init", "-q", "--bare", str(remote))
    git(world.home, "remote", "add", "origin", str(remote))
    git(world.home, "push", "-q", "-u", "origin", "HEAD")
    skill = world.root / ".agents" / "skills" / "posting" / "SKILL.md"
    code, data = undo(api, ".agents/skills/posting/SKILL.md", 2, push=True)
    assert code == 200 and data["pushed"] is True
    assert "no emoji" not in skill.read_text()
    assert git(world.home, "log", "-1", "--format=%s") == \
        "demo: undo “tidy the posting skill” from chat"
    assert git(remote, "rev-parse", "HEAD") == head(world.home)


# Errors never show absolute paths


def test_scrub_paths_with_spaces(tmp_path):
    root = tmp_path / "my agents" / "demo"
    message = f"can't read {root}/MEMORY.md or {Path.home()}/x y/z.md or /opt/a b"
    found = server.scrub(message, (root, "."))
    assert str(tmp_path) not in found and str(Path.home()) not in found
    assert "./MEMORY.md" in found and "~/x y/z.md" in found and "/opt" not in found


def test_a_broken_agent_toml_names_no_paths(world, api):
    (world.root / "agent.toml").write_text('name = "demo"\ncontext = 5\n')
    code, data = api("GET", "/agents/demo/context")
    assert code == 400
    no_absolute_paths(data, world.tmp)


def test_a_commit_in_the_turns_first_second_isnt_its_base(world, api):
    """Git keeps whole seconds: a commit the turn made in the second it started is the turn's
    own, not the last commit before it."""
    memory = world.root / "MEMORY.md"
    s = Session(world.root)
    s.say(500.4, "remember tea")
    s.edit(500.6, "MEMORY.md", ("- four\n", "- four\n- likes tea\n"))
    s.reply(501, "Done.")
    s.save(world.tmp / "tau", "sess-tea")
    commit_all(world.home, "demo: remember tea", at(500.8))  # git keeps second 500
    runs.start("run-tea", agent="demo", harness="tau", session_id="sess-tea", mode="chat")
    runs.end("run-tea", 0)
    code, data = api("GET", "/threads/sess-tea/files?path=MEMORY.md&turn=0")
    assert code == 200 and data["exact"] is True and (data["added"], data["removed"]) == (1, 0)
    code, data = undo(api, "MEMORY.md", 0, session="sess-tea")
    assert code == 200 and "tea" not in memory.read_text()
    assert git(world.home, "log", "-1", "--format=%s") == "demo: undo “remember tea” from chat"
