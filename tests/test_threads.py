"""Turns: saved sessions (Tau, pi, Claude Code) grouped into what the app shows."""

import json
from pathlib import Path

from tests.test_cli import make_agent
from tests.test_server import api, tau_session  # noqa: F401  (api is a fixture)
from tlon import harnesses, registry, runs, threads, titles

T0 = 1796410800.0  # 2026-12-04T19:00:00Z


def entry(id_, parent, ts, message):
    return {"id": id_, "parent_id": parent, "type": "message", "timestamp": T0 + ts,
            "message": message}


def user(text):
    return {"role": "user", "content": text}


def assistant(*parts, stop="toolUse", tokens=100, ms=None, error=None):
    message = {"role": "assistant", "content": list(parts), "model": "gpt-test",
               "usage": {"totalTokens": tokens, "cost": {"total": 0.01}}, "stopReason": stop}
    if ms is not None:
        message["timing"] = {"timeToFirstOutputMs": 10, "totalDurationMs": ms}
    if error:
        message["errorMessage"] = error
    return message


def call(id_, name, **args):
    return {"type": "toolCall", "id": id_, "name": name, "arguments": args}


def result(id_, name, text, details=None, error=False, image=False):
    content = [{"type": "text", "text": text}]
    if image:
        content.append({"type": "image", "data": "AAAA", "mimeType": "image/png"})
    return {"role": "toolResult", "toolCallId": id_, "toolName": name, "content": content,
            "details": details or {}, "isError": error}


def chain(*items):
    """Session entries, each the child of the one before; items are (seconds, message)."""
    entries, parent = [{"id": "s0", "type": "session_info", "timestamp": T0}], "s0"
    for i, (ts, message) in enumerate(items):
        entries.append(entry(f"e{i}", parent, ts, message))
        parent = f"e{i}"
    return entries


ROOT = Path("/agents/demo")

SESSION = chain(
    (0, user("Tidy the mission")),
    (12, assistant({"type": "thinking", "thinking": "Let me look."}, ms=12000)),
    (13, assistant(call("c1", "bash", command="git status", description="Checking the repo"))),
    (14, result("c1", "bash", "clean", {"exit_code": 0, "duration_seconds": 0.8})),
    (15, assistant(call("c2", "read", path="/agents/demo/MISSION.md"))),
    (16, result("c2", "read", "one\ntwo", {"path": "/agents/demo/MISSION.md",
                                            "truncation": {"output_lines": 48}})),
    (17, assistant({"type": "text", "text": "Found it, editing."},
                   call("c3", "edit", path="MISSION.md",
                        edits=[{"oldText": "a\nb", "newText": "a\nc\nd"}]))),
    (20, result("c3", "edit", "Successfully replaced 1 block(s).")),
    (21, assistant(call("c4", "write", path="notes/new.md", content="x\ny\n"))),
    (22, result("c4", "write", "ok")),
    (23, assistant(call("c5", "bash", command="pytest", description="Running tests"))),
    (64, result("c5", "bash", "1 failed\n\nCommand exited with code 1",
                {"exit_code": 1, "duration_seconds": 41})),
    (65, user("also check the README")),
    (100, assistant({"type": "text", "text": "Done: **tidied**."}, stop="stop", tokens=200)),
    # Turn 2: an attachment, an image read, no tools afterwards
    (200, user("What's this?\n\nAttached files:\n- attachments/2026-12-04/chart.png")),
    (201, assistant(call("c6", "read", path="attachments/2026-12-04/chart.png"))),
    (202, result("c6", "read", "Read image file [image/png]",
                 {"path": "/agents/demo/attachments/2026-12-04/chart.png",
                  "mime_type": "image/png"}, image=True)),
    (210, assistant({"type": "text", "text": "A chart."}, stop="stop")),
    # Turn 3: stopped; turn 4: a model error; turn 5: thinking only
    (300, user("slow")),
    (301, assistant(call("c7", "bash", command="sleep 100", description="Waiting"))),
    (309, assistant({"type": "text", "text": "partial"}, stop="aborted")),
    (400, user("again")),
    (401, assistant(stop="error", error="rate limit reached")),
    (500, user("hmm")),
    (501, assistant({"type": "thinking", "thinking": "Easy."}, ms=12000)),
    (512, assistant({"type": "text", "text": "Yes."}, stop="stop")),
)


def text(entries):
    return "\n".join(json.dumps(e) for e in entries)


def test_turns_group_a_tau_session():
    messages = harnesses.get("tau").messages(text(SESSION))
    turns = threads.turns(messages, ROOT)
    assert [t["status"] for t in turns] == ["done", "done", "stopped", "error", "done"]

    first = turns[0]
    assert first["user"]["text"] == "Tidy the mission" and first["user"]["attachments"] == []
    assert first["started_at"] == "2026-12-04T19:00:00+00:00"
    kinds = [(w["type"], w.get("title") or w.get("text")) for w in first["work"]]
    assert kinds == [
        ("thinking", "Let me look."), ("tool", "Checking the repo"), ("tool", "Read MISSION.md"),
        ("text", "Found it, editing."), ("tool", "Edited MISSION.md"),
        ("tool", "Wrote notes/new.md"), ("tool", "Running tests"),
        ("steer", "also check the README")]
    thinking, bash, read, _, edit, write, tests, _ = first["work"]
    assert thinking["duration_s"] == 12
    assert bash | {"output": "clean"} == bash and bash["kind"] == "shell"
    assert (bash["status"], bash["exit_code"], bash["duration_s"]) == ("ok", 0, 0.8)
    assert bash["args"] == {"command": "git status", "description": "Checking the repo"}
    assert (read["kind"], read["path"], read["lines"], read["duration_s"]) == (
        "read", "MISSION.md", 48, 1)
    assert (edit["added"], edit["removed"], edit["change"]) == (2, 1, "edited")
    assert edit["diff"].splitlines()[1:] == [" a", "-b", "+c", "+d"]
    assert (write["kind"], write["added"], write["change"]) == ("write", 2, "new")
    assert (tests["status"], tests["exit_code"], tests["duration_s"]) == ("error", 1, 41)
    assert first["reply"]["text"] == "Done: **tidied**."
    assert first["reply"]["tokens"] == 800 and first["reply"]["model"] == "gpt-test"
    assert first["usage"]["tokens"] == 800
    assert first["summary"] == {"tool_calls": 5, "failed": 1, "steers": 1, "stopped": False,
                                "elapsed_s": 100, "thinking_s": 12}
    assert first["files"] == [{"path": "MISSION.md", "change": "edited"},
                              {"path": "notes/new.md", "change": "new"}]

    second = turns[1]
    assert second["user"]["text"] == "What's this?"
    assert second["user"]["attachments"] == [
        {"path": "attachments/2026-12-04/chart.png", "name": "chart.png", "kind": "image"}]
    image = second["work"][0]
    assert image["title"] == "Read attachments/2026-12-04/chart.png"
    assert image["image"] == {"mime_type": "image/png"} and "lines" not in image
    assert second["files"] == [] and second["reply"]["text"] == "A chart."

    stopped = turns[2]
    assert stopped["reply"] is None and stopped["summary"]["stopped"] is True
    assert [w["type"] for w in stopped["work"]] == ["tool", "text"]
    assert stopped["work"][0]["status"] == "stopped"

    assert turns[3]["error"] == "rate limit reached" and turns[3]["reply"] is None

    thought = turns[4]
    assert thought["summary"]["tool_calls"] == 0 and thought["summary"]["thinking_s"] == 12
    assert thought["summary"]["elapsed_s"] == 12 and thought["reply"]["text"] == "Yes."


def test_live_turn_runs_and_new_runs_start_new_turns():
    entries = chain(
        (0, user("go")),
        (1, assistant(call("c1", "bash", command="make", description="Building"))),
    )
    messages = harnesses.get("tau").messages(text(entries))
    (turn,) = threads.turns(messages, ROOT, live=True)
    assert turn["status"] == "running" and turn["ended_at"] is None
    assert turn["work"][0]["status"] == "running" and turn["reply"] is None
    (turn,) = threads.turns(messages, ROOT, live=False)
    assert turn["status"] == "stopped" and turn["work"][0]["status"] == "stopped"

    # The process died mid-turn; a later run's message is a new turn, not a steer.
    entries = chain(
        (0, user("go")),
        (1, assistant(call("c1", "bash", command="make", description="Building"))),
        (2, result("c1", "bash", "ok", {"exit_code": 0})),
        (60, user("are you there?")),
    )
    messages = harnesses.get("tau").messages(text(entries))
    assert [t["user"]["text"] for t in threads.turns(messages, ROOT)] == ["go"]
    later = threads.turns(messages, ROOT, run_starts=["2026-12-04T19:00:30+00:00"])
    assert [t["user"]["text"] for t in later] == ["go", "are you there?"]


def test_long_output_is_cut_and_served_whole():
    big = "line\n" * 3000
    entries = chain(
        (0, user("go")),
        (1, assistant(call("c1", "bash", command="cat big", description="Reading big",
                           ))),
        (2, result("c1", "bash", big, {"exit_code": 0})),
        (3, assistant(call("c2", "write", path="big.md", content="x" * 5000))),
        (4, result("c2", "write", "ok")),
        (5, assistant({"type": "text", "text": "ok"}, stop="stop")),
    )
    messages = harnesses.get("tau").messages(text(entries))
    tool, write = threads.turns(messages, ROOT)[0]["work"]
    assert tool["output_truncated"] is True and tool["output_chars"] == len(big)
    assert len(tool["output"]) < 4100 and "more characters" in tool["output"]
    assert write["args_truncated"] is True and len(write["args"]["content"]) < 2100
    full = threads.find_call(messages, "c1", ROOT)
    assert full["output"] == big and "output_truncated" not in full
    assert threads.find_call(messages, "c2", ROOT)["args"]["content"] == "x" * 5000
    assert threads.find_call(messages, "nope", ROOT) is None


def test_claude_and_pi_sessions_make_turns():
    claude = [
        {"type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": "Dream."}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1",
         "timestamp": "2026-12-06T10:00:05Z",
         "message": {"id": "msg1", "role": "assistant", "stop_reason": "tool_use",
                     "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                  "input": {"command": "false", "description": "Failing"}}],
                     "usage": {"input_tokens": 10, "output_tokens": 5}}},
        {"type": "assistant", "uuid": "a2", "parentUuid": "a1",
         "timestamp": "2026-12-06T10:00:06Z",
         "message": {"id": "msg1", "role": "assistant", "stop_reason": "tool_use",
                     "content": [{"type": "tool_use", "id": "t2", "name": "Write",
                                  "input": {"file_path": "/agents/demo/MEMORY.md",
                                            "content": "a\n"}}],
                     "usage": {"input_tokens": 10, "output_tokens": 5}}},
        # Parallel calls: this result hangs off a side branch, but its call is on the branch.
        {"type": "user", "uuid": "r1", "parentUuid": "a1", "timestamp": "2026-12-06T10:00:07Z",
         "toolUseResult": {"stdout": "", "stderr": "", "interrupted": False},
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t1", "content": "Exit code 1",
              "is_error": True}]}},
        {"type": "user", "uuid": "r2", "parentUuid": "a2", "timestamp": "2026-12-06T10:00:08Z",
         "toolUseResult": {"type": "update", "filePath": "/agents/demo/MEMORY.md"},
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "t2", "content": "Updated"}]}},
        {"type": "assistant", "uuid": "a3", "parentUuid": "r2",
         "timestamp": "2026-12-06T10:01:42Z",
         "message": {"id": "msg2", "role": "assistant", "stop_reason": "end_turn",
                     "content": [{"type": "text", "text": "Done."}],
                     "usage": {"input_tokens": 100, "output_tokens": 20}}},
        {"type": "user", "uuid": "u2", "parentUuid": "a3", "timestamp": "2026-12-06T10:02:00Z",
         "message": {"role": "user", "content": "more"}},
        {"type": "assistant", "uuid": "a4", "parentUuid": "u2",
         "timestamp": "2026-12-06T10:02:01Z",
         "message": {"id": "msg3", "role": "assistant", "stop_reason": "tool_use",
                     "content": [{"type": "tool_use", "id": "t3", "name": "Grep",
                                  "input": {"pattern": "TODO"}}]}},
        {"type": "user", "uuid": "u3", "parentUuid": "a4", "timestamp": "2026-12-06T10:02:03Z",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "[Request interrupted by user for tool use]"}]}},
    ]
    turns = threads.turns(harnesses.get("claude").messages(text(claude)), ROOT)
    first, second = turns
    bash, write = first["work"]
    assert (bash["title"], bash["status"], bash["exit_code"]) == ("Failing", "error", 1)
    assert bash["duration_s"] == 1  # from the last model call entry to its result
    assert (write["title"], write["change"]) == ("Wrote MEMORY.md", "edited")
    assert first["files"] == [{"path": "MEMORY.md", "change": "edited"}]
    assert first["reply"]["text"] == "Done." and first["usage"]["tokens"] == 135
    assert first["summary"]["elapsed_s"] == 102 and first["summary"]["failed"] == 1
    assert second["status"] == "stopped" and second["work"][0]["title"] == "Searched TODO"

    pi = [
        {"type": "session", "id": "p0", "timestamp": "2026-12-06T10:00:00Z"},
        {"type": "message", "id": "p1", "parentId": "p0", "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "message", "id": "p2", "parentId": "p1", "timestamp": "2026-12-06T10:00:02Z",
         "message": assistant(call("k1", "bash", command="ls"))},
        {"type": "message", "id": "p3", "parentId": "p2", "timestamp": "2026-12-06T10:00:09Z",
         "message": {**result("k1", "bash", "a.md"), "durationMs": 1500}},
        {"type": "message", "id": "p4", "parentId": "p3", "timestamp": "2026-12-06T10:00:10Z",
         "message": assistant({"type": "text", "text": "One file."}, stop="stop")},
    ]
    (turn,) = threads.turns(harnesses.get("pi").messages(text(pi)), ROOT)
    tool = turn["work"][0]
    assert (tool["title"], tool["duration_s"], tool["exit_code"]) == ("Ran ls", 1.5, 0)
    assert turn["reply"]["text"] == "One file."


def test_titles_and_attachments():
    assert threads.tool_title("bash", {"command": "ls -la\nmore"}) == "Ran ls -la"
    assert threads.tool_title("Glob", {"pattern": "**/*.md"}) == "Searched **/*.md"
    assert threads.tool_title("WebFetch", {"url": "https://x.dev"}) == "Fetched https://x.dev"
    assert threads.tool_title("edit", {"path": "/elsewhere/x.md"}, ROOT) == "Edited /elsewhere/x.md"
    assert threads.tool_title("mcp_thing", {"q": "cats"}) == "mcp_thing cats"
    assert threads.tool_title("anything", {"description": "Doing it"}) == "Doing it"
    message = threads.attach("look", ["attachments/2026-12-04/a.pdf"])
    assert message == "look\n\nAttached files:\n- attachments/2026-12-04/a.pdf"
    assert threads.split_attachments(message) == ("look", [
        {"path": "attachments/2026-12-04/a.pdf", "name": "a.pdf", "kind": "file"}])
    assert threads.split_attachments(threads.attach("", ["attachments/x/b.png"]))[0] == ""
    assert threads.split_attachments("Attached files: none") == ("Attached files: none", [])


def test_thread_route_returns_turns_and_full_calls(tmp_path, api):  # noqa: F811
    registry.add(make_agent(tmp_path / "a"))
    runs.start("r1", agent="demo", harness="tau", session_id="sess", mode="chat")
    runs.end("r1", 0)
    big = "x" * 9000
    root = str((tmp_path / "a").resolve())
    tau_session(tmp_path, "sess", chain(
        (0, user("go\n\nAttached files:\n- attachments/2026-12-04/a.txt")),
        (1, assistant(call("c1", "read", path=f"{root}/MISSION.md"))),
        (2, result("c1", "read", big)),
        (3, assistant({"type": "text", "text": "done"}, stop="stop")),
        (4, user("again")),
        (5, assistant({"type": "text", "text": "ok"}, stop="stop")),
    ))
    code, data, _ = api("/api/v1/threads/sess")
    assert code == 200 and data["turn_total"] == 2 and len(data["turns"]) == 2
    turn = data["turns"][0]
    assert turn["work"][0]["title"] == "Read MISSION.md"
    assert turn["work"][0]["output_truncated"] is True
    assert turn["user"]["attachments"][0]["name"] == "a.txt"
    tool_step = data["steps"][1]
    assert tool_step["call_id"] == "c1" and tool_step["title"] == "Read MISSION.md"
    assert data["steps"][2]["is_error"] is False and data["steps"][2]["duration_s"] == 1
    code, data, _ = api("/api/v1/threads/sess?from_turn=1")
    assert data["from_turn"] == 1 and [t["index"] for t in data["turns"]] == [1]
    assert len(data["steps"]) == data["total"] == 6
    code, data, _ = api("/api/v1/threads/sess?from_turn=1&steps=0")
    assert data["steps"] == [] and data["total"] == 6 and len(data["turns"]) == 1
    assert api("/api/v1/threads/sess?steps=2")[0] == 400
    code, data, _ = api("/api/v1/threads/sess/calls/c1")
    assert code == 200 and data["output"] == big
    assert api("/api/v1/threads/sess/calls/nope")[0] == 404
    assert api("/api/v1/threads/sess?from_turn=-1")[0] == 400
    code, data, _ = api("/api/v1/agents/demo/threads")
    assert data[0]["title"] == "go"


def test_claude_text_and_pasted_image_are_one_message():
    claude = [
        {"type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "what is this?"},
             {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                          "data": "AAAA"}}]}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1",
         "timestamp": "2026-12-06T10:00:04Z",
         "message": {"id": "msg1", "role": "assistant", "stop_reason": "end_turn",
                     "content": [{"type": "text", "text": "A cat."}]}},
    ]
    messages = harnesses.get("claude").messages(text(claude))
    assert [(m["role"], m.get("text"), m.get("images")) for m in messages] == [
        ("user", "what is this?", 1), ("assistant", None, None)]
    (turn,) = threads.turns(messages, ROOT)
    assert turn["status"] == "done" and turn["reply"]["text"] == "A cat."
    assert turn["user"]["text"] == "what is this?" and turn["user"]["images"] == 1


def test_a_retried_model_error_does_not_fail_the_turn():
    # Tau saves the failed call, compacts the context, and saves the retry's answer.
    session = chain(
        (0, user("hi")),
        (1, assistant(stop="error", error="context overflow")),
        (5, assistant(call("c1", "read", path="MISSION.md"))),
        (6, result("c1", "read", "one")),
        (8, assistant({"type": "text", "text": "Hello"}, stop="stop")),
        (10, user("again")),
        (11, assistant(stop="error", error="rate limit reached")),
    )
    retried, failed = threads.turns(harnesses.get("tau").messages(text(session)), ROOT)
    assert (retried["status"], retried["error"]) == ("done", None)
    assert retried["reply"]["text"] == "Hello" and retried["summary"]["tool_calls"] == 1
    assert (failed["status"], failed["error"]) == ("error", "rate limit reached")


def test_streamed_pieces_of_one_message_are_joined():
    # Tau streams a message's thinking and text in pieces, sometimes interleaved.
    session = chain(
        (0, user("ssh in")),
        (5, assistant({"type": "thinking", "thinking": "Let me try connecti"},
                      {"type": "text", "text": "It worked —"},
                      {"type": "thinking", "thinking": "ng as root."},
                      {"type": "text", "text": " the hostname is bob"}, stop="stop", ms=5000)),
    )
    messages = harnesses.get("tau").messages(text(session))
    (turn,) = threads.turns(messages, ROOT)
    assert turn["reply"]["text"] == "It worked — the hostname is bob"
    assert turn["reply"]["id"] == "e1.1"
    assert turn["work"] == [{"type": "thinking", "text": "Let me try connecting as root.",
                             "at": turn["work"][0]["at"], "id": "e1.0", "duration_s": 5}]
    assert turn["summary"]["thinking_s"] == 5  # the model call's time, counted once

    # Between tool calls, each stretch is joined on its own; the call's time counts once.
    session = chain(
        (0, user("go")),
        (5, assistant({"type": "thinking", "thinking": "a"}, {"type": "text", "text": "Note"},
                      {"type": "thinking", "thinking": "b"},
                      call("c1", "bash", command="ls", description="Listing"),
                      {"type": "thinking", "thinking": "c"}, {"type": "text", "text": "More"},
                      call("c2", "bash", command="pwd", description="Where"), ms=4000)),
        (6, result("c1", "bash", "x")), (7, result("c2", "bash", "/")),
        (8, assistant({"type": "text", "text": "Do"}, {"type": "text", "text": "ne."},
                      stop="stop")),
    )
    messages = harnesses.get("tau").messages(text(session))
    (turn,) = threads.turns(messages, ROOT)
    assert [(w["type"], w.get("title") or w["text"]) for w in turn["work"]] == [
        ("thinking", "ab"), ("text", "Note"), ("tool", "Listing"), ("thinking", "c"),
        ("text", "More"), ("tool", "Where")]
    assert [w.get("duration_s") for w in turn["work"] if w["type"] == "thinking"] == [4, None]
    assert turn["summary"]["thinking_s"] == 4 and turn["reply"]["text"] == "Done."
    # The flat steps join adjacent text, as they always did.
    assert [s["text"] for s in threads.steps(messages, ROOT) if s["kind"] == "text"] == [
        "Note", "More", "Done."]


def test_claude_commands_and_compaction_are_not_stopped_turns():
    def entry_(uuid, parent, content, **extra):
        return {"type": "user", "uuid": uuid, "parentUuid": parent,
                "timestamp": "2026-12-06T10:00:00Z",
                "message": {"role": "user", "content": content}, **extra}

    def reply(uuid, parent, said):
        return {"type": "assistant", "uuid": uuid, "parentUuid": parent,
                "timestamp": "2026-12-06T10:00:02Z",
                "message": {"id": uuid, "role": "assistant", "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": said}]}}

    claude = [
        entry_("u1", None, "hi"), reply("a1", "u1", "Hello."),
        entry_("c1", "a1", "<local-command-caveat>Caveat: The messages below were "
                           "generated by the user while running local commands."
                           "</local-command-caveat>"),
        entry_("c2", "c1", "<command-name>/compact</command-name>\n"
                           "            <command-message>compact</command-message>\n"
                           "            <command-args>keep it short</command-args>"),
        entry_("c3", "c2", [{"type": "text", "text": "<local-command-stdout>Compacted "
                                                     "</local-command-stdout>"}]),
        entry_("c4", "c3", "This session is being continued from a previous conversation…",
               isCompactSummary=True),
        entry_("u2", "c4", "next"), reply("a2", "u2", "Sure."),
    ]
    turns = threads.turns(harnesses.get("claude").messages(text(claude)), ROOT)
    assert [(t["user"]["text"], t["status"], t["summary"]["stopped"]) for t in turns] == [
        ("hi", "done", False), ("/compact keep it short", "done", False),
        ("next", "done", False)]
    assert turns[2]["reply"]["text"] == "Sure."

    # Tau: a shell command you ran and added to the context, then a message.
    session = chain(
        (0, user("Terminal command executed by the user.\n\nCommand:\n```bash\nls\n```")),
        (5, user("what's in there?")),
        (6, assistant({"type": "text", "text": "Two files."}, stop="stop")),
    )
    turns = threads.turns(harnesses.get("tau").messages(text(session)), ROOT)
    assert [t["status"] for t in turns] == ["done", "done"]
    # A last turn that never got an answer still reads as stopped.
    (last,) = threads.turns(harnesses.get("tau").messages(text(chain((0, user("hi"))))), ROOT)
    assert last["status"] == "stopped"


def test_tlons_commands_are_never_the_title():
    def entry_(uuid, parent, content):
        return {"type": "user", "uuid": uuid, "parentUuid": parent,
                "timestamp": "2026-12-06T10:00:00Z",
                "message": {"role": "user", "content": content}}

    def command(name, args):
        return (f"<command-name>/{name}</command-name>\n            <command-message>{name}"
                f"</command-message>\n            <command-args>{args}</command-args>")

    # Claude Code: a model switch and a /compact before the first message, saved as yours.
    claude = [entry_("m1", None, command("model", "haiku")),
              entry_("m2", "m1", "<local-command-stdout>Set model to Haiku</local-command-stdout>"),
              entry_("m3", "m2", command("compact", "")),
              entry_("u1", "m3", "Plan the launch\nwith details")]
    messages = harnesses.get("claude").messages(text(claude))
    assert [(m["text"], bool(m.get("control"))) for m in messages] == [
        ("/model haiku", True), ("/compact", True), ("Plan the launch\nwith details", False)]
    assert titles.opening(messages) == "Plan the launch"
    assert titles.opening(messages[:2]) == ""  # only tlon's commands: nothing said yet
    # Tau saves no such lines: what you typed is a message, even one that starts with /model.
    tau = harnesses.get("tau").messages(text(chain((0, user("/model is my question")))))
    assert titles.opening(tau) == "/model is my question"


def test_edit_diffs_from_json_edits_and_saved_patches():
    edits = json.dumps([{"oldText": "a\nb", "newText": "a\nc"}])
    text_, added, removed = threads.diff("edit", {"path": "x", "edits": edits})
    assert (added, removed) == (1, 1) and text_.splitlines()[1:] == [" a", "-b", "+c"]
    assert threads.diff("edit", {"path": "x", "edits": "not json"}) == ("", 0, 0)
    # A removed line that starts with "--" is a change, not a file header.
    assert threads.diff("edit", {"old_string": "-- note", "new_string": "x"})[1:] == (1, 1)

    patch = ("--- /agents/demo/MISSION.md\n+++ /agents/demo/MISSION.md\n"
             "@@ -40,3 +40,3 @@\n one\n-b\n+c\n two\n")
    session = chain(
        (0, user("fix")),
        (1, assistant(call("c1", "edit", path="MISSION.md",
                           edits=json.dumps([{"oldText": "b", "newText": "c"}])))),
        (2, result("c1", "edit", "Successfully replaced 1 block(s).",
                   {"path": "/agents/demo/MISSION.md", "patch": patch, "diff": "  one"})),
        (3, assistant({"type": "text", "text": "Fixed."}, stop="stop")),
    )
    messages = harnesses.get("tau").messages(text(session))
    (edit,) = threads.turns(messages, ROOT)[0]["work"]
    assert edit["diff"] == "@@ -40,3 +40,3 @@\n one\n-b\n+c\n two"
    assert (edit["added"], edit["removed"]) == (1, 1)
    assert threads.find_call(messages, "c1", ROOT)["diff"] == edit["diff"]

    claude = {"structuredPatch": [{"oldStart": 7, "oldLines": 2, "newStart": 7, "newLines": 3,
                                   "lines": [" keep", "-old", "+new", "+more"]}]}
    call_ = threads.tool_call({"call_id": "t1", "name": "Edit",
                               "args": {"file_path": "a.md", "old_string": "old",
                                        "new_string": "new\nmore"}}, ROOT)
    assert call_["diff"].startswith("@@ -1")  # live: counted from the snippet
    threads.finish(call_, {"text": "ok", "details": claude})
    assert call_["diff"] == "@@ -7,2 +7,3 @@\n keep\n-old\n+new\n+more"
    assert (call_["added"], call_["removed"]) == (2, 1)


def test_a_call_cancelled_by_a_stop_is_stopped_not_failed():
    call_ = threads.tool_call({"call_id": "c1", "name": "bash",
                               "args": {"command": "sleep 30", "description": "Waiting"}}, ROOT)
    threads.finish(call_, {"text": "(no output)\n\nCommand cancelled", "is_error": False,
                           "details": {"exit_code": -9, "cancelled": True,
                                       "duration_seconds": 0.27}})
    assert call_["status"] == "stopped"
    assert call_["exit_code"] == -9

    session = chain(
        (0, user("wait")),
        (1, assistant(call("c1", "bash", command="sleep 30", description="Waiting"))),
        (2, result("c1", "bash", "(no output)\n\nCommand cancelled",
                   {"exit_code": -9, "cancelled": True})),
        (3, assistant(stop="aborted")),
    )
    (turn,) = threads.turns(harnesses.get("tau").messages(text(session)), ROOT)
    assert turn["status"] == "stopped"
    assert turn["work"][0]["status"] == "stopped"
    assert (turn["summary"]["failed"], turn["summary"]["stopped"]) == (0, True)


def test_compactions_show_where_they_happened():
    def compaction(id_, parent, ts, summary, **extra):
        return {"id": id_, "parent_id": parent, "type": "compaction", "timestamp": T0 + ts,
                "summary": summary, "first_kept_entry_id": "e0", **extra}

    session = chain(
        (0, user("hi")),
        (2, assistant({"type": "text", "text": "Hello"}, stop="stop")),
    )
    # /compact between turns, then a turn that overflows and is compacted mid-way.
    session.append(compaction("k1", "e1", 3, "We said hello.", tokens_before=1200))
    session += [entry("e2", "k1", 5, user("next")),
                entry("e3", "e2", 6, assistant(call("c1", "read", path="MISSION.md"))),
                compaction("k2", "e3", 7, "Reading the mission.", tokensBefore=9000),
                entry("e4", "k2", 8, result("c1", "read", "one")),
                entry("e5", "e4", 9, assistant({"type": "text", "text": "Done."}, stop="stop"))]
    messages = harnesses.get("tau").messages(text(session))
    assert [m["role"] for m in messages] == [
        "user", "assistant", "compaction", "user", "assistant", "compaction", "result",
        "assistant"]
    first, marker, last = threads.turns(messages, ROOT)
    assert first["reply"]["text"] == "Hello"
    assert marker["index"] == 1 and marker["kind"] == "compaction" and marker["id"] == "k1"
    assert marker["compaction"] == {"summary": "We said hello.", "tokens_before": 1200}
    assert (marker["user"], marker["work"], marker["reply"], marker["status"]) == (
        None, [], None, "done")
    assert "kind" not in first and last["user"]["text"] == "next"
    assert [w["type"] for w in last["work"]] == ["tool", "compaction"]
    assert last["work"][1] == {"type": "compaction", "summary": "Reading the mission.",
                               "tokens_before": 9000, "at": last["work"][1]["at"], "id": "k2"}
    assert last["status"] == "done" and last["reply"]["text"] == "Done."
    # The flat steps leave compactions out.
    assert "compaction" not in {s["kind"] for s in threads.steps(messages, ROOT)}

    # Compacted last (right after /compact): the marker ends the thread.
    messages = harnesses.get("tau").messages(text(session[:4]))
    assert [t.get("kind") for t in threads.turns(messages, ROOT)] == [None, "compaction"]


def test_an_overflow_compaction_continues_the_failed_turn():
    # Real Tau: the call fails on the overflow, Tau compacts, and the retry answers.
    session = chain((0, user("big task")),
                    (2, assistant(stop="error", error="context_length_exceeded")))
    session.append({"id": "k1", "parent_id": "e1", "type": "compaction", "timestamp": T0 + 3,
                    "summary": "sum", "tokens_before": 300000})
    session.append(entry("e2", "k1", 5, assistant({"type": "text", "text": "Done."},
                                                  stop="stop")))
    (turn,) = threads.turns(harnesses.get("tau").messages(text(session)), ROOT)
    assert (turn["status"], turn["error"], turn["reply"]["text"]) == ("done", None, "Done.")
    assert [w["type"] for w in turn["work"]] == ["compaction"]
    assert turn["user"]["text"] == "big task"
