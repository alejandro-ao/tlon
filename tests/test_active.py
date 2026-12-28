"""Active chats: whether a conversation is working, your turn or done (`active`), from session
files of Tau, pi and Claude Code, the run history and `active.json`, all in throwaway homes."""

import json
import multiprocessing
import os
import subprocess
import threading
import time
from datetime import UTC, datetime

import pytest

from tests.test_chat import api, fake_rpc_tau  # noqa: F401 (the `api` fixture)
from tests.test_claude_chat import CLAUDE_AGENT, fake_claude
from tests.test_cli import fake_tau, make_agent
from tlon import active, cli, harnesses, home, paths, registry, runs, server

HARNESSES = ("tau", "pi", "claude")
DAY = 86400


def iso(at: float, spec: str = "seconds") -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec=spec)


def secs(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


class Session:
    """A harness's saved conversation, written as each one writes it. Times are seconds from
    now (negative: ago)."""

    def __init__(self, harness: str, session_id: str = "s1"):
        self.harness, self.id = harness, session_id
        user = paths.home().parent / "user"
        self.file = {"tau": user / ".tau/sessions/demo-1a2b" / f"{session_id}.jsonl",
                     "pi": user / ".pi/agent/sessions/demo" / f"2026_{session_id}.jsonl",
                     "claude": user / ".claude/projects/-demo" / f"{session_id}.jsonl",
                     }[harness]
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.touched = None
        self.raw({"type": "session_info" if harness == "tau" else "summary", "id": "e0"})

    def raw(self, entry: dict, at: float = 0.0) -> None:
        with self.file.open("a") as out:
            out.write(json.dumps(entry) + "\n")
        when = time.time() + at
        os.utime(self.file, (when, when))

    def add(self, message: dict, at: float, **extra) -> "Session":
        when, before = time.time() + at, f"e{self.n}"
        self.n += 1
        entry = {"tau": {"type": "message", "id": f"e{self.n}", "parent_id": before,
                         "timestamp": when},
                 "pi": {"type": "message", "id": f"e{self.n}", "parentId": before,
                        "timestamp": iso(when, "milliseconds")},
                 "claude": {"type": message["role"], "uuid": f"e{self.n}", "parentUuid": before,
                            "timestamp": iso(when, "milliseconds").replace("+00:00", "Z")},
                 }[self.harness]
        self.raw({**entry, "message": message, **extra}, at)
        return self

    def you(self, text="hi", at=-60.0, **extra) -> "Session":
        return self.add({"role": "user", "content": text}, at, **extra)

    def says(self, text="Hello!", at=-50.0, stop="end", **extra) -> "Session":
        if self.harness == "claude":
            stops = {"end": "end_turn", "tool": "tool_use", None: None}
            message = {"id": f"m{self.n}", "model": "claude-test", "stop_reason": stops[stop]}
            tool = {"type": "tool_use", "id": f"c{self.n}", "name": "Bash", "input": {}}
        else:
            message = {"stopReason": {"end": "stop", "tool": "toolUse"}.get(stop, stop)}
            tool = {"type": "toolCall", "id": f"c{self.n}", "name": "bash", "arguments": {}}
        parts = [{"type": "text", "text": text}] if text else []
        return self.add({"role": "assistant", **message,
                         "content": parts + ([tool] if stop == "tool" else [])}, at, **extra)

    def fails(self, why="rate limit", at=-50.0) -> "Session":
        if self.harness == "claude":
            return self.add({"role": "assistant", "id": "x", "model": "<synthetic>",
                             "stop_reason": "stop_sequence",
                             "content": [{"type": "text", "text": why}]}, at,
                            isApiErrorMessage=True)
        return self.add({"role": "assistant", "content": [], "stopReason": "error",
                         "errorMessage": why}, at)

    def stops(self, at=-50.0) -> "Session":
        if self.harness == "claude":
            return self.you("[Request interrupted by user]", at)
        return self.add({"role": "assistant", "stopReason": "aborted",
                         "content": [{"type": "text", "text": "Half"}]}, at)


def run(run_id="r1", session_id="s1", start=-61.0, end: float | None = -40.0, code=0,
        harness="tau", **fields) -> None:
    """A recorded run; without `end` it's going, or was lost."""
    fields = {"mode": "chat", **fields}
    record = {"event": "start", "run_id": run_id, "agent": "demo", "harness": harness,
              "session_id": session_id, "started_at": iso(time.time() + start), **fields}
    runs._append(record)
    if end is not None:
        runs._append({"event": "end", "run_id": run_id, "ended_at": iso(time.time() + end),
                      "exit_code": code})


@pytest.fixture
def demo(tmp_path):
    registry.add(make_agent(tmp_path / "a"))


@pytest.fixture
def other():
    """A process that isn't this one, as a terminal's `tlon chat` is: how a run names it."""
    proc = subprocess.Popen(["sleep", "60"])
    yield {"pid": proc.pid, "pid_start": runs.process_start(proc.pid)}, proc
    proc.kill()
    proc.wait()


def row(session_id="s1", chats=None) -> dict:
    found = next(t for t in server.agent_threads("demo", chats)
                 if t["session_id"] == session_id)
    return {k: found[k] for k in ("state", "state_at", "last")}


def state(session_id="s1", chats=None) -> str | None:
    return row(session_id, chats)["state"]


def done(flag=True, session_id="s1", chats=None) -> dict:
    return server.edit_thread(session_id, {"done": flag}, chats)


# Your turn, until you say it's done


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_reply_is_your_turn_until_you_say_its_done(demo, harness):
    chat = Session(harness).you(at=-60).says("**Two** drafts.\n\n- One", at=-50)
    run(harness=harness)
    found = row()
    assert found["state"] == "turn"
    assert found["last"] == {"kind": "reply", "text": "Two drafts. One",
                             "at": found["state_at"]}
    assert abs(secs(found["state_at"]) - (time.time() - 50)) < 2

    marked = done()
    assert marked["state"] == "done" and marked["last"] is None
    assert abs(secs(marked["state_at"]) - time.time()) < 2
    assert marked["session_id"] == "s1" and marked["agent"] == "demo" and marked["title"]
    assert row() == {k: marked[k] for k in ("state", "state_at", "last")}
    time.sleep(0.01)
    assert done()["state_at"] == marked["state_at"]  # twice is the same as once

    assert done(False)["state"] == "turn" == done(False)["state"]
    assert row() == found
    # Written again, in a terminal: no server had a part in it.
    done()
    run("r2", harness=harness, start=0, end=None, mode="resume")
    chat.you("one more", at=0.5).says("Sure.", at=0.6)
    assert state() == "turn" and row()["last"]["text"] == "Sure."


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_failure_and_a_stop_are_your_turn_too(demo, harness):
    Session(harness, "s1").you().fails("rate limit reached")
    Session(harness, "s2").you().stops()
    run(harness=harness)
    run("r2", "s2", harness=harness)
    assert row("s1")["last"]["kind"] == "failed"
    assert row("s1")["last"]["text"] == "rate limit reached"
    assert row("s2")["state"] == "turn" and row("s2")["last"]["kind"] == "stopped"


def test_a_failed_message_from_the_terminal_says_why(demo, tmp_path):
    Session("tau").you().says()
    run()
    log = tmp_path / "log"
    log.write_text(json.dumps({"type": "message_end", "message": {
        "role": "assistant", "content": [], "stopReason": "error",
        "errorMessage": "no credits left"}}) + "\n")
    run("r2", start=-10, end=-5, code=1, mode="resume", prompt="go on", log=str(log))
    found = row()
    assert found["state"] == "turn"
    assert found["last"]["kind"] == "failed" and found["last"]["text"] == "no credits left"
    assert abs(secs(found["state_at"]) - (time.time() - 5)) < 2


def test_a_message_right_after_a_failure_isnt_that_failure(demo):
    Session("tau").you(at=-9).says(at=-8).you("again", at=-0.2)
    run("r1", start=-10, end=-1, code=1, mode="resume", prompt="go on")
    run("r2", start=-1, end=0, via="api", sent=True)
    assert row()["last"]["kind"] == "stopped"


# What changes nothing


def test_opening_and_leaving_changes_nothing(demo, other):
    owner, proc = other
    Session("tau", "s1").you().says()
    Session("tau", "s2").you().says()
    run("r1", "s1")
    run("r2", "s2")
    done(session_id="s2")
    before = row("s1"), row("s2")
    for sid in ("s1", "s2"):
        run(f"app-{sid}", sid, start=2, end=4, via="api", sent=False)  # opened, idled out
        run(f"tty-{sid}", sid, start=5, end=6, mode="resume")  # `tlon resume`, and out again
        run(f"now-{sid}", sid, start=7, end=None, mode="resume", **owner)  # open in a terminal
        runs.note(f"app-{sid}", model_choice="openai/gpt-test")
    server.edit_thread("s1", {"title": "Renamed"})
    server.edit_thread("s2", {"title": "Renamed"})
    assert (row("s1"), row("s2")) == before
    listed = server.agent_threads("demo")
    assert {t["last_status"] for t in listed} == {"running"}  # the runs did move


def test_what_the_harness_writes_by_itself_changes_nothing(demo):
    tau, claude = Session("tau", "s1").you().says(), Session("claude", "s2").you().says()
    run("r1", "s1", end=None)
    run("r2", "s2", harness="claude", end=None)
    done(session_id="s1")
    done(session_id="s2")
    tau.raw({"type": "model_change", "id": "x1", "model": "other", "timestamp": time.time() + 5}, 5)
    tau.raw({"type": "compaction", "id": "x2", "summary": "S", "timestamp": time.time() + 5}, 5)
    tau.raw({"type": "session_info", "id": "x3", "title": "T", "timestamp": time.time() + 5}, 5)
    tau.you("Terminal command executed by the user.\n\nCommand:\n```bash\nls\n```", at=5)
    tau.raw({"type": "custom_message", "id": "x4", "custom_type": "subagent", "content": "Done",
             "timestamp": time.time() + 5}, 5)
    claude.raw({"type": "custom-title", "customTitle": "T"}, 5)
    claude.you("<command-name>/model</command-name>\n<command-args>sonnet</command-args>", at=5)
    claude.you("<local-command-stdout>Set model</local-command-stdout>", at=5)
    claude.you("<command-name>/compact</command-name>", at=5)
    claude.you("This session is being continued", at=5, isCompactSummary=True)
    claude.you("<command-name>/exit</command-name>\n<command-args></command-args>", at=5)
    claude.you("<bash-input>ls</bash-input>", at=5)
    claude.you("Continue from where you left off.", at=5, isMeta=True)
    claude.add({"role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence",
                "content": [{"type": "text", "text": "No response requested."}]}, 5)
    claude.you("<task-notification>done</task-notification>", at=5,
               origin={"kind": "task-notification"})
    claude.says("The build finished.", at=6)
    assert state("s1") == "done" and state("s2") == "done"


def test_after_a_compaction_your_last_message_still_counts(demo):
    """Claude Code starts a new branch then, with none of the messages before it."""
    chat = Session("claude").you().says("The draft is ready.")
    run(harness="claude")
    chat.raw({"type": "system", "subtype": "compact_boundary", "uuid": "b", "parentUuid": None})
    chat.raw({"type": "user", "uuid": "c", "parentUuid": "b", "isCompactSummary": True,
              "timestamp": iso(time.time()), "message": {"role": "user", "content": "So far…"}})
    assert row()["last"]["text"] == "The draft is ready."


def test_a_command_of_yours_that_starts_a_turn_counts(demo):
    chat = Session("claude").you().says()
    run(harness="claude", end=None)
    done()
    chat.you("<command-name>/review</command-name>\n<command-args></command-args>", at=1)
    assert state() == "done"  # nobody answers `/exit`
    chat.says("Two problems.", at=2)
    assert state() == "turn"


# Working


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_terminal_works_only_while_its_process_lives(demo, harness, other):
    owner, proc = other
    chat = Session(harness).you(at=-30).says("Looking.", at=-20, stop="tool")
    run(harness=harness, start=-31, end=None, **owner)
    found = row()
    assert found["state"] == "working" and found["last"] is None
    assert abs(secs(found["state_at"]) - (time.time() - 30)) < 2
    with pytest.raises(server.HTTPError) as refused:
        done()
    assert refused.value.code == 409 and refused.value.extra["reason"] == "busy"

    proc.kill()  # it dies in the middle, and records no end
    proc.wait()
    assert row()["state"] == "turn"
    assert row()["last"]["kind"] == "stopped" and row()["last"]["text"] == "Looking."
    # Opened again: that turn is still over, whatever process is there now.
    run("r2", harness=harness, start=2, end=None, mode="resume", pid=os.getppid(),
        pid_start=runs.process_start(os.getppid()))
    assert state() == "turn" and done()["state"] == "done"
    chat.you("go on", at=3)
    assert state() == "working"
    chat.says("Done.", at=4)
    assert state() == "turn"


def test_a_reused_pid_isnt_the_process(demo, other):
    Session("tau").you(at=-30)
    run(start=-31, end=None, **{**other[0], "pid_start": "Mon Jan  1 00:00:00 2001"})
    assert state() == "turn"


def test_a_terminal_that_says_nothing_for_long_isnt_working(demo, other):
    Session("tau", "s1").you(at=-active.QUIET - 60)
    Session("claude", "s2").you(at=-20).says("Let me see", at=-10, stop=None)
    Session("claude", "s3").you(at=-900).says("That's all.", at=-800, stop=None)
    for n in (1, 2, 3):
        run(f"r{n}", f"s{n}", harness="tau" if n == 1 else "claude", start=-active.QUIET - 90,
            end=None, **other[0])
    assert [state(s) for s in ("s1", "s2", "s3")] == ["turn", "working", "turn"]


def test_a_headless_message_works_from_start_to_end(demo, other):
    chat = Session("tau").you(at=-90).says(at=-80)
    run(start=-91, end=-70)
    done()
    run("r2", start=2, end=None, mode="resume", prompt="go on", **other[0])
    assert state() == "working"  # its message isn't even saved yet
    chat.you("go on", at=3).says("Went on.", at=4)
    assert state() == "working"
    runs.end("r2", 0)
    assert row()["last"]["text"] == "Went on."


def test_a_terminals_subagents_count_as_work(demo, other):
    chat = Session("tau").you(at=-30).says("Two helpers are on it.", at=-20)
    run(start=-31, end=None, **other[0])
    folder = chat.file.parent / "s1.subagents"
    folder.mkdir()
    helper = {"id": "h1", "status": "running", "createdAt": time.time() - 25}
    (folder / "h1.json").write_text(json.dumps(helper))
    assert state() == "working"
    (folder / "h1.json").write_text(json.dumps({**helper, "status": "completed"}))
    assert state() == "turn"
    (folder / "h1.json").write_text(json.dumps(helper))
    other[1].kill()
    other[1].wait()
    assert state() == "turn"  # its process is gone, and its helpers with it


# Jobs, one-off runs, retries


def test_only_conversations_you_wrote_in_count(demo):
    for n, fields in enumerate([
            {"mode": "run", "job": "dream"}, {"mode": "run", "prompt": "Post it"},
            {"mode": "run", "job": "post", "code": 1}]):
        Session("tau", f"s{n}").you("Dream.", at=-60).says(at=-50)
        run(f"r{n}", f"s{n}", **fields)
    run("retry", "s2", start=-30, end=-20, mode="resume", retry=True, prompt="Try again",
        job="post")
    Session("tau", "s2").you("Try again", at=-29).says(at=-25)
    run("looked", "s0", start=-10, end=-5, via="api", sent=False)
    run("tty", "s1", start=-10, end=-5, mode="resume")
    for sid in ("s0", "s1", "s2"):
        assert row(sid) == {"state": None, "state_at": None, "last": None}
        assert done(session_id=sid)["state"] is None  # nothing to be done with
    assert active.load()["chats"] == {}


@pytest.mark.parametrize("fields", [
    {"via": "api", "sent": True}, {"mode": "resume"}, {"mode": "resume", "prompt": "And X?"}])
def test_a_job_you_wrote_in_later_counts(demo, fields):
    Session("tau").you("Dream.", at=-60).says(at=-50).you("And X?", at=-9).says("Yes.", at=-7)
    run(mode="run", job="dream")
    run("r2", start=-10, end=-5, **fields)
    assert row()["last"]["text"] == "Yes."
    assert done()["state"] == "done" and done(False)["state"] == "turn"


def test_a_job_can_be_kept_as_active(demo):
    chat = Session("tau").you("Dream.", at=-60).says("Tidied.", at=-50)
    run(mode="run", job="dream")
    kept = done(False)
    assert kept["state"] == "turn" and kept["last"]["text"] == "Tidied."
    assert row()["state"] == "turn" and done(False)["state_at"] == kept["state_at"]
    assert done()["state"] is None and state() is None  # never written in: as before
    done(False)
    run("r2", start=1, end=9, mode="resume")
    chat.you("Why?", at=2).says("Because.", at=3)
    assert done()["state"] == "turn"  # (written after you asked: these times are ahead)
    active.mark("s1", True, time.time() + 20)
    assert state() == "done"


# The first time


def test_the_first_time_a_day_decides_once(demo, monkeypatch):
    Session("tau", "old").you(at=-3 * DAY).says(at=-2 * DAY)
    Session("tau", "new").you(at=-3600).says(at=-3500)
    Session("claude", "tty").you(at=-3 * DAY).says(at=-3 * DAY + 9)
    run("r1", "old", start=-3 * DAY - 1, end=-2 * DAY + 60)
    run("r2", "new", start=-3601, end=-3400)
    run("r3", "tty", start=-3 * DAY - 1, end=None, harness="claude", pid=999999)  # lost
    assert not (paths.home() / "active.json").exists()
    assert [state(s) for s in ("old", "new", "tty")] == ["done", "turn", "done"]
    assert abs(secs(row("old")["state_at"]) - (time.time() - 2 * DAY + 60)) < 2
    kept, before = (paths.home() / "active.json").read_text(), row("old")

    # Opening an old one, or days going by, moves nothing.
    run("r4", "old", start=-20, end=-10, via="api", sent=False)
    assert row("old") == before
    later = time.time() + 5 * DAY
    monkeypatch.setattr(active, "datetime", type("Later", (datetime,), {
        "now": classmethod(lambda cls, tz=None: datetime.fromtimestamp(later, tz))}))
    assert [state(s) for s in ("old", "new", "tty")] == ["done", "turn", "done"]
    assert (paths.home() / "active.json").read_text() == kept

    assert done(False, "old")["state"] == "turn"  # and it can be moved back


def test_old_conversations_are_not_read(demo, monkeypatch):
    for n in range(5):
        Session("tau", f"s{n}").you(at=-3 * DAY).says(at=-2 * DAY)
        run(f"r{n}", f"s{n}", start=-3 * DAY, end=-2 * DAY)
    Session("tau", "now").you().says()
    run("r", "now")
    read = []
    update = active._Scan.update
    monkeypatch.setattr(active._Scan, "update", lambda self, file: (
        read.append(file.stem), update(self, file))[1])
    server.agent_threads("demo")
    assert read == ["now"]
    done(session_id="now")
    read.clear()
    server.agent_threads("demo")
    assert read == []


# Reading session files


def test_only_what_was_added_is_read(demo, monkeypatch):
    chat = Session("tau")
    for n in range(50):
        chat.you(f"message {n}", at=-500 + n).says(at=-499.5 + n)
    run(start=-501, model_title="A title")  # (else its first message is looked for too)
    assert state() == "turn"
    taken = []
    step = active.threads._pi_message
    monkeypatch.setattr(active.threads, "_pi_message",
                        lambda e: (taken.append(e["id"]), step(e))[1])
    state()
    assert taken == []
    with chat.file.open("a") as out:  # half a line: still being written
        out.write('{"type": "message", "id": "half", "timest')
    assert state() == "turn" and taken == []
    with chat.file.open("a") as out:
        out.write(f'amp": {time.time()}, "message": {{"role": "user", "content": "x"}}}}\n')
    assert row()["last"]["kind"] == "stopped" and taken == ["half"]
    # Another file in its place is read again.
    chat.file.write_text("")
    chat.n = 0
    chat.you("new", at=-3).says("Other words", at=-2)
    assert row()["last"]["text"] == "Other words"


def test_a_long_session_is_read_from_its_end(demo, monkeypatch):
    monkeypatch.setattr(active, "TAILS", (2000, 20000))
    chat = Session("tau")
    for n in range(300):
        chat.you(f"message {n}", at=-900 + n).says(at=-899.5 + n)
    chat.you("last", at=-90)
    for n in range(40):  # your message is further back than the first piece
        chat.says(f"step {n}", at=-80 + n, stop="tool")
    chat.says("There.", at=-30)
    run(start=-901)
    assert row()["last"]["text"] == "There."
    scan = active._SCANS[chat.file]
    assert 1 < len(scan.sent) < 100 and abs(scan.began - (time.time() - 90)) < 2


def test_a_session_file_that_is_gone(demo):
    run("r1", "s1", via="api", sent=True)
    run("r2", "s2", harness="claude")
    assert row("s1")["last"] == {"kind": "reply", "text": "", "at": row("s1")["state_at"]}
    assert done(session_id="s1")["state"] == "done"
    assert state("s2") is None  # nobody can tell whether you wrote in it


# The words shown


@pytest.mark.parametrize("text, shown", [
    ("# Done\n\nI **renamed** `my_file_name.py` and _moved_ it.",
     "Done I renamed my_file_name.py and moved it."),
    ("> quoted\n\n1. One\n2. Two\n- [x] three\n* four", "quoted 1. One 2. Two three four"),
    ("See [the docs](https://example.com/a_(b)) and ![a chart](x.png).",
     "See the docs and a chart."),
    ("| Name | Size |\n| --- | ---: |\n| a | 2 |", "Name | Size a | 2"),
    ("```python\nf(**kwargs)\n```\nDone", "f(**kwargs) Done"),
    ("Use `f(**kwargs)` or 2 * 3 * 4, snake_case_name, __init__ stays",
     "Use f(**kwargs) or 2 * 3 * 4, snake_case_name, init stays"),
    ("one<br>two <b>three</b> a < b > c\n\n---\n\nend", "one two three a < b > c end"),
    ("Title\n===\nBody\x07\u202e \\*not bold\\*", "Title Body *not bold*"),
    ("", ""), ("2 ** 3 ** 4", "2 ** 3 ** 4"),
])
def test_a_reply_as_one_plain_line(text, shown):
    assert active.plain(text) == shown


def test_the_words_are_cut_and_name_no_folders(demo, tmp_path):
    user = os.environ["HOME"]
    Session("tau").you().says(f"Saved {tmp_path}/a/x.md and {user}/y.md. " + "word " * 60)
    run()
    text = row()["last"]["text"]
    assert text.startswith("Saved demo/x.md and ~/y.md. word") and str(tmp_path) not in text
    assert len(text) == active.TEXT and text.endswith("…")


def test_odd_markdown_is_quick():
    for text in ("**a " * 700, "_a " * 900, "[" * 2000, "`" * 1999, "<!--" * 500, "| " * 1000,
                 "[a](" * 600, "- " * 1000):
        started = time.monotonic()
        active.plain(text)
        assert time.monotonic() - started < 0.5, text[:8]


# active.json


def test_it_stays_out_of_git():
    for name in ("active.json", "read.json"):
        assert name in (paths.home() / ".gitignore").read_text().splitlines()
        assert name in home.GITIGNORE.splitlines()


def _mark_many(first: int) -> None:
    for n in range(first, first + 20):
        active.mark(f"s{n}", True, time.time())
        active.read(f"s{n}", False, time.time())


def test_processes_that_write_at_once_lose_nothing():
    make = multiprocessing.get_context("spawn")
    writers = [make.Process(target=_mark_many, args=(100 * n,)) for n in range(4)]
    threads = [threading.Thread(target=_mark_many, args=(1000 * n,)) for n in range(1, 4)]
    for w in [*writers, *threads]:
        w.start()
    for w in [*writers, *threads]:
        w.join()
    for name in ("active", "read"):
        assert len(active.load(name)["chats"]) == 7 * 20
        assert not list(paths.home().glob(f".{name}.*"))


def test_a_broken_file_is_put_aside(demo):
    Session("tau").you().says()
    run()
    file = paths.home() / "active.json"
    for text in ("{", "[]", '{"since": "x"}'):
        file.write_text(text)
        assert state() == "turn"
        assert (paths.home() / "active.json.bad").read_text() == text
    assert done()["state"] == "done"


def test_a_home_that_cant_be_written_still_lists(demo, monkeypatch):
    Session("tau").you().says()
    run()

    def refuse(*args):
        raise PermissionError("no")

    monkeypatch.setattr(active, "_write", refuse)
    assert state() == "turn" and not (paths.home() / "active.json").exists()


# The API, with a chat the server holds


def wait(check, timeout: float = 10):
    end = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < end, "it never came"
        time.sleep(0.02)
    return found


def listed(api, session_id):  # noqa: F811
    code, rows = api("GET", "/api/v1/agents/demo/threads")
    assert code == 200
    return next((t for t in rows if t["session_id"] == session_id), None)


def test_a_chat_from_an_app(tmp_path, monkeypatch, api, demo):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    path = "/api/v1/threads/fake-sess"
    assert api("PATCH", path, {"done": True})[1]["state"] is None  # nothing sent yet
    assert api("PATCH", path, {"done": False})[1]["state"] is None

    before = time.time()
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})
    found = listed(api, "fake-sess")
    assert found["state"] == "working" and abs(secs(found["state_at"]) - before) < 3
    code, data = api("PATCH", path, {"done": True, "title": "Mine"})
    assert code == 409 and data["reason"] == "busy"
    assert not listed(api, "fake-sess")["title_is_custom"]  # both or neither
    began = listed(api, "fake-sess")["state_at"]
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hurry"})  # a steer ends its turn
    wait(lambda: listed(api, "fake-sess")["state"] == "turn")
    code, data = api("PATCH", path, {"done": True, "title": "Mine"})
    assert code == 200 and (data["state"], data["title"]) == ("done", "Mine")

    # A model switch, a compaction, a reload and a rename are no message.
    api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"})
    assert api("POST", f"/api/v1/chats/{cid}/commands/compact", {})[0] == 200
    assert api("POST", f"/api/v1/chats/{cid}/commands/reload", {})[0] == 200
    assert api("PATCH", path, {"title": "Again"})[1]["state"] == "done"
    assert listed(api, "fake-sess")["state_at"] == data["state_at"]

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})[0] == 200
    assert listed(api, "fake-sess")["state"] in ("working", "turn")
    wait(lambda: listed(api, "fake-sess")["state"] == "turn")
    assert began != listed(api, "fake-sess")["state_at"]
    assert api("DELETE", f"/api/v1/chats/{cid}")[0] == 200
    assert listed(api, "fake-sess")["state"] == "turn"


def test_a_compaction_isnt_working(tmp_path, monkeypatch, api, demo):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    chat = api.chats.open("demo")
    chat.say("hi")
    wait(lambda: not chat.busy)
    going = threading.Thread(target=chat.compact, args=("slow",))
    going.start()
    wait(lambda: chat.running)
    assert chat.working and chat.replying is None
    assert listed(api, "fake-sess")["state"] == "turn"
    going.join()


def test_a_chats_subagents_count_as_work(tmp_path, monkeypatch, api, demo):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    chat = api.chats.open("demo")
    chat.say("delegate")
    wait(lambda: not chat.busy and chat.running_subagents())
    began = listed(api, "fake-sess")["state_at"]
    assert listed(api, "fake-sess")["state"] == "working"
    assert api("PATCH", "/api/v1/threads/fake-sess", {"done": True})[0] == 409
    assert listed(api, "fake-sess")["state_at"] == began
    chat.stop_subagent("sub1")
    wait(lambda: listed(api, "fake-sess")["state"] == "turn")


def test_a_harness_that_dies_mid_reply(tmp_path, monkeypatch, api, demo):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    chat = api.chats.open("demo")
    chat.say("slow")
    wait(lambda: listed(api, "fake-sess")["state"] == "working")
    chat.proc.kill()
    wait(lambda: listed(api, "fake-sess")["state"] == "turn")


def test_a_message_nobody_takes_up_isnt_work_for_long(tmp_path, monkeypatch, demo):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    chat = server.Chat("demo")
    try:
        chat._asked = time.monotonic()
        assert chat.replying
        chat._asked -= server.Chat.__init__.__globals__["TAKEN"]
        assert chat.replying is None
    finally:
        chat.close()


def test_a_restart_mid_reply(demo, other):
    """The next server doesn't hold the chat, and the process that did is gone."""
    Session("tau").you(at=-20).says("On it.", at=-10, stop="tool")
    owner, proc = other
    run(start=-21, end=None, via="api", sent=True, **owner)
    assert state(chats=server.Chats()) == "working"  # another tlon still has it
    proc.kill()
    proc.wait()
    assert row(chats=server.Chats())["last"]["kind"] == "stopped"


def test_claude_code_from_an_app(tmp_path, monkeypatch, api):  # noqa: F811
    fake_claude(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT.replace("claudy", "demo")))
    code, opened = api("POST", "/api/v1/agents/demo/chats", {})
    sid, cid = opened["session_id"], opened["chat_id"]
    say = f"/api/v1/chats/{cid}/messages"
    api("POST", say, {"text": "slow"})
    assert listed(api, sid)["state"] == "working"
    api("POST", f"/api/v1/chats/{cid}/abort", {})
    wait(lambda: listed(api, sid)["state"] != "working")
    api("POST", say, {"text": "delegate"})
    wait(lambda: not api.chats.get(cid).busy)
    assert listed(api, sid)["state"] == "working"  # a subagent goes on in the background
    api("POST", say, {"text": "delegated"})
    wait(lambda: listed(api, sid)["state"] != "working")


# Unread


def unread(session_id="s1", chats=None) -> bool:
    return next(t for t in server.agent_threads("demo", chats)
                if t["session_id"] == session_id)["unread"]


def edit(session_id="s1", **body) -> dict:
    return server.edit_thread(session_id, body)


@pytest.fixture
def seen(demo):
    """A `read.json` made long ago: what ends from then on is unread until it's read."""
    active._write("read", {"since": time.time() - DAY, "chats": {}})


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_reply_is_unread_until_you_read_it(seen, harness):
    chat = Session(harness).you(at=-60).says("One", at=-50)
    run(harness=harness, end=None, via="api", sent=True)
    found = row()
    assert found["state"] == "turn" and unread()
    read = edit(unread=False, until=found["state_at"])
    assert read["state"] == "turn" and read["unread"] is False  # active, still
    assert row() == found and not unread()
    # What you write, and what it says next: unread again, and reading the first isn't enough.
    chat.you("more", at=-40).says("Two", at=-30)
    assert unread()
    assert edit(unread=False, until=found["state_at"])["unread"]
    assert not edit(unread=False)["unread"]
    # Reading less far than before changes nothing.
    assert not edit(unread=False, until=found["state_at"])["unread"]


def test_a_failure_and_a_stop_are_unread_too(seen):
    Session("tau").you().fails()
    run(via="api", sent=True)
    Session("tau", "s2").you().stops()
    run("r2", "s2", via="api", sent=True)
    assert unread() and unread("s2")


def test_marked_as_unread_until_its_read_again(seen):
    Session("tau").you().says()
    run(via="api", sent=True)
    edit(unread=False)
    assert edit(unread=True)["unread"] and edit(unread=True)["unread"] and unread()
    assert state() == "turn"
    assert not edit(unread=False, until=row()["state_at"])["unread"] and not unread()


def test_done_reads_it_and_undo_can_put_it_back(seen):
    Session("tau").you().says()
    run(via="api", sent=True)
    assert unread()
    assert edit(done=True)["unread"] is False
    assert edit(unread=True)["unread"] is False  # it isn't your turn: nothing to read
    back = edit(done=False)
    assert back["state"] == "turn" and not back["unread"]
    edit(done=True)
    back = edit(done=False, unread=True)
    assert back["state"] == "turn" and back["unread"] and unread()
    # Saying again that it's active reads nothing.
    assert edit(done=False)["unread"]


def test_only_your_turn_can_be_unread(seen, other):
    Session("tau").you(at=-60).says(at=-50).you("more", at=-10)
    run(end=None, **other[0])
    assert state() == "working" and not unread()
    assert edit(unread=True)["unread"] is False
    run("j1", "s2", mode="run", job="daily")
    Session("tau", "s2").you(at=-55).says(at=-50)
    assert state("s2") is None and not unread("s2")
    assert not edit("s2", done=False)["unread"]  # kept as active: you've just looked at it
    assert state("s2") == "turn"


def test_a_reply_in_a_terminal_you_left_is_read(seen, other):
    Session("tau").you(at=-60).says(at=-50)
    run(end=None, **other[0])
    assert unread()  # still open: maybe you're elsewhere
    runs._append({"event": "end", "run_id": "r1", "ended_at": iso(time.time() - 40),
                  "exit_code": 0})
    assert not unread()
    assert edit(unread=True)["unread"]
    assert not edit(unread=False)["unread"]
    # One that was cut short (its window closed), or a message sent without staying.
    Session("tau", "s2").you(at=-60).says(at=-50)
    run("r2", "s2", code=-1)
    Session("tau", "s3").you(at=-60).says(at=-50)
    run("r3", "s3", mode="resume", prompt="go on")
    assert unread("s2") and unread("s3")


def test_the_first_time_everything_is_read(demo):
    Session("tau").you(at=-60).says(at=-50)
    run(via="api", sent=True)
    assert state() == "turn" and not unread()
    kept = (paths.home() / "read.json").read_text()
    time.sleep(0.01)
    Session("tau", "s2").you(at=0.02).says(at=0.03)
    run("r2", "s2", start=0, end=1, via="api", sent=True)
    assert unread("s2") and not unread()
    assert (paths.home() / "read.json").read_text() == kept


def test_reading_twice_writes_once(seen, monkeypatch):
    Session("tau").you().says()
    run(via="api", sent=True)
    until, writes, write = row()["state_at"], [], active._write
    monkeypatch.setattr(active, "_write", lambda *a: (writes.append(a), write(*a)))
    for _ in range(3):
        edit(unread=False, until=until)
    assert len(writes) == 1


def test_an_older_tlons_marks_leave_what_you_read(seen):
    """One still running keeps `active.json` its own way: `read.json` isn't its."""
    Session("tau").you().says()
    run(via="api", sent=True)
    edit(unread=False)
    assert "unread" not in (paths.home() / "active.json").read_text()
    (paths.home() / "read.json").write_text("{")
    assert not unread() and (paths.home() / "read.json.bad").exists()


@pytest.mark.parametrize("body, code", [
    ({"unread": None}, 400), ({"unread": 1}, 400), ({"unread": False, "until": 5}, 400),
    ({"unread": False, "until": "soon"}, 400), ({"unread": True, "until": iso(0)}, 400),
    ({"until": iso(0)}, 400), ({"done": True, "until": iso(0)}, 400),
    ({}, 400), ({"done": None}, 400), ({"done": "yes"}, 400), ({"done": 1}, 400),
    ({"done": True, "title": 5}, 400), ({"done": True, "title": "x" * 201}, 400)])
def test_what_patch_refuses(api, demo, body, code):  # noqa: F811
    Session("tau").you().says()
    run()
    assert api("PATCH", "/api/v1/threads/s1", body)[0] == code
    assert api("PATCH", "/api/v1/threads/nope", {"done": True})[0] == 404
    assert listed(api, "s1")["state"] == "turn" and not listed(api, "s1")["title_is_custom"]


# From a terminal, with no server in between


def test_tlon_resume_makes_a_done_chat_active(tmp_path, monkeypatch, demo):
    fake_tau(tmp_path / "bin", monkeypatch)
    Session("tau").you().says()
    run()
    done()
    time.sleep(1.1)  # (runs are recorded to the second)
    assert cli.main(["resume", "r1"]) == 0  # opened, and nothing written
    assert state() == "done"
    assert cli.main(["resume", "r1", "-p", "go on"]) == 0
    assert state() == "turn"


def test_tlon_chat_is_your_turn(tmp_path, monkeypatch, demo):
    fake_tau(tmp_path / "bin", monkeypatch)
    assert cli.main(["chat", "demo"]) == 0
    assert state("new-chat") is None  # you left without a word
    Session("tau", "new-chat").you(at=0).says(at=0.1)
    assert state("new-chat") == "turn"


def test_every_harness_is_one_of_these():
    assert set(harnesses.ADAPTERS) == set(HARNESSES)
