"""Chats with Claude Code agents, through a fake `claude` that speaks stream-json and the
control protocol as Claude Code 2.1 does (shapes checked against a real one)."""
# ruff: noqa: F811 (the `api` fixture is imported, then taken as an argument)

import base64
import json
import stat
import sys
from pathlib import Path

from tests.test_chat import api  # noqa: F401  (the fixture)
from tests.test_cli import make_agent
from tlon import harnesses, manifest, registry, runs

# `claude -p --input-format stream-json --output-format stream-json ...`, faked. Control
# requests get control responses; each user line is echoed back (`--replay-user-messages`)
# when taken, then answered by its text: "hi", "tool", "slow" (works until a message steers
# it or an interrupt stops it), "fail", "/compact ...", "ask" (asks tlon a control request).
FAKE_CLAUDE = r'''
import json, os, sys, time, uuid
args = sys.argv[1:]
here = sys.argv[0]
old = os.environ.get("FAKE_CLAUDE_OLD")  # a version without --prompt-suggestions
if args == ["--help"]:
    open(here + ".helped", "a").write("help\n")
    print("Options:\n  --model <model>" + ("" if old else "\n  --prompt-suggestions [value]"))
    sys.exit(0)
if old and "--prompt-suggestions" in args:
    print("error: unknown option '--prompt-suggestions'", file=sys.stderr, flush=True)
    sys.exit(1)
open(here + ".argv", "a").write(json.dumps(args) + "\n")
open(here + ".env", "w").write(json.dumps({k: os.environ.get(k) for k in (
    "ANTHROPIC_API_KEY", "TAU_SUBAGENTS")}))
if os.environ.get("FAKE_CLAUDE_FAIL"):
    print("Error: something broke at start", file=sys.stderr, flush=True)
    sys.exit(1)
session = args[args.index("--resume") + 1] if "--resume" in args else \
    args[args.index("--session-id") + 1]
MODELS = [
    {"value": "default", "resolvedModel": "claude-opus-test", "displayName": "Default",
     "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high"]},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-test", "displayName": "Sonnet",
     "supportsEffort": True, "supportedEffortLevels": ["low", "medium", "high", "max"]},
    {"value": "haiku", "resolvedModel": "claude-haiku-test", "displayName": "Haiku"},
]
def resolve(value):
    return next((m["resolvedModel"] for m in MODELS if value in (m["value"], m["resolvedModel"])),
                None)
model = resolve(args[args.index("--model") + 1]) if "--model" in args else "claude-opus-test"
effort = "medium"
cost = 0.0
home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude")
folder = os.path.join(home, "projects", "-fake")
os.makedirs(folder, exist_ok=True)
file = os.path.join(folder, session + ".jsonl")
parent = None
def out(obj): print(json.dumps(obj), flush=True)
def save(kind, message, **extra):
    global parent
    entry = {"type": kind, "uuid": str(uuid.uuid4()), "parentUuid": parent,
             "timestamp": "2026-12-16T10:00:00.000Z", "message": message, **extra}
    parent = entry["uuid"]
    open(file, "a").write(json.dumps(entry) + "\n")
def respond(req, data=None, error=None, code=None):
    response = {"subtype": "error", "request_id": req["request_id"], "error": error,
                **({"error_code": code} if code else {})} if error else \
        {"subtype": "success", "request_id": req["request_id"],
         **({"response": data} if data is not None else {})}
    out({"type": "control_response", "response": response})
def replay(content, **extra):
    out({"type": "user", "message": {"role": "user", "content": content}, "isReplay": True,
         "session_id": session, "parent_tool_use_id": None, **extra})
def assistant(msg_id, block, usage=None):
    message = {"model": model, "id": msg_id, "role": "assistant", "content": [block],
               "stop_reason": None, "usage": usage or {"input_tokens": 3, "output_tokens": 5,
                                                       "cache_read_input_tokens": 100,
                                                       "cache_creation_input_tokens": 20}}
    out({"type": "assistant", "message": message, "parent_tool_use_id": None,
         "session_id": session})
    save("assistant", message)
def stream(msg_id, index, block, deltas):
    out({"type": "stream_event", "event": {"type": "content_block_start", "index": index,
                                           "content_block": block}})
    for delta in deltas:
        out({"type": "stream_event", "event": {"type": "content_block_delta", "index": index,
                                               "delta": delta}})
def text(msg_id, words, index=0):
    out({"type": "stream_event", "event": {"type": "message_start", "message": {
        "id": msg_id, "model": model, "role": "assistant", "content": []}}})
    stream(msg_id, index, {"type": "text", "text": ""},
           [{"type": "text_delta", "text": w} for w in words])
    assistant(msg_id, {"type": "text", "text": "".join(words)})
    out({"type": "stream_event", "event": {"type": "content_block_stop", "index": index}})
def tool(msg_id, call_id, command):
    out({"type": "stream_event", "event": {"type": "message_start", "message": {
        "id": msg_id, "model": model, "role": "assistant", "content": []}}})
    stream(msg_id, 0, {"type": "tool_use", "id": call_id, "name": "Bash", "input": {}},
           [{"type": "input_json_delta", "partial_json": '{"command": '}])
    assistant(msg_id, {"type": "tool_use", "id": call_id, "name": "Bash",
                       "input": {"command": command, "description": "Running it"}})
def tool_result(call_id, output, is_error=False, extra=None, meta=None):
    content = [{"type": "tool_result", "tool_use_id": call_id, "content": output,
                "is_error": is_error}]
    out({"type": "user", "message": {"role": "user", "content": content},
         "parent_tool_use_id": None, "session_id": session,
         **({"tool_use_result": extra} if extra is not None else {}),
         **({"tool_result_meta": meta} if meta else {})})
    save("user", {"role": "user", "content": content})
def result(text="", error=False, **extra):
    global cost
    cost += 0.01
    out({"type": "result", "subtype": "error_during_execution" if error else "success",
         "is_error": error, "result": text, "session_id": session, "total_cost_usd": cost,
         "usage": {"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": 100,
                   "cache_creation_input_tokens": 20}, "queued_turn_count": 0, **extra})
    if "--prompt-suggestions" in args and os.path.exists(here + ".suggest"):
        # After the result, paused or not (as 2.1.351); the next result's cost has it.
        cost += 0.002
        out({"type": "prompt_suggestion", "uuid": str(uuid.uuid4()), "session_id": session,
             **json.loads(open(here + ".suggest").read())})
working = None  # "slow": a tool call running until a steer or an interrupt
for line in sys.stdin:
    msg = json.loads(line)
    if msg["type"] == "control_response":  # tlon's answer to our "ask"
        open(here + ".asked", "w").write(json.dumps(msg))
        replay("ask")
        text("m-ask", ["Asked."])
        result("Asked.")
        continue
    if msg["type"] == "control_request":
        req = msg["request"]
        kind = req["subtype"]
        open(here + ".requests", "a").write(json.dumps(req) + "\n")
        if kind == "set_prompt_suggestions_paused":
            respond(msg)
        elif kind == "initialize":
            respond(msg, {"commands": [{"name": "compact"}], "models": MODELS,
                          "account": {"email": "someone@example.com", "organization": "Org",
                                      "subscriptionType": "Claude Team",
                                      "apiProvider": "firstParty"},
                          "session_state": "idle"})
        elif kind == "get_settings":
            respond(msg, {"effective": {}, "applied": {"model": model, "effort": effort}})
        elif kind == "set_model":
            found = resolve(req["model"])
            if not found:
                respond(msg, error=f"Model '{req['model']}' not found", code="not_found")
                continue
            model = found
            # Saved as a local command you ran: `/model <id>` reads as a message of yours.
            save("user", {"role": "user", "content": "<command-name>/model</command-name>\n"
                          "            <command-message>model</command-message>\n"
                          f"            <command-args>{req['model']}</command-args>"})
            save("user", {"role": "user", "content":
                          f"<local-command-stdout>Set model to {found}</local-command-stdout>"})
            replay(f"<local-command-stdout>Set model to {found}</local-command-stdout>",
                   local_command_run={"command": "model", "args": req["model"]})
            respond(msg, {"model": found})
        elif kind == "apply_flag_settings":
            effort = req["settings"].get("effortLevel", effort)
            respond(msg)
        elif kind == "get_context_usage":
            used = open(here + ".used").read() if os.path.exists(here + ".used") else 50000
            respond(msg, {"totalTokens": int(used), "maxTokens": 200000, "percentage": 25,
                          "model": model, "categories": []})
        elif kind == "mcp_status" and os.path.exists(here + ".mcp"):
            respond(msg, {"mcpServers": json.loads(open(here + ".mcp").read())})
        elif kind == "interrupt":
            if working:
                tool_result(working, "The user doesn't want to proceed with this tool use.",
                            is_error=True, extra="User rejected tool use",
                            meta=[{"id": working, "non_execution_kind": "user-rejected",
                                   "call_ended": "stopped_during_run"}])
                out({"type": "user", "message": {"role": "user", "content": [
                    {"type": "text", "text": "[Request interrupted by user for tool use]"}]},
                    "parent_tool_use_id": None, "session_id": session})
                result(error=True, terminal_reason="aborted_tools",
                       errors=["[ede_diagnostic] result_type=user"])
                working = None
            respond(msg, {"still_queued": []})
        else:
            respond(msg, error=f"Unsupported control request subtype: {kind}",
                    code="unsupported_request")
        continue
    content = msg["message"]["content"]
    said = content if isinstance(content, str) else \
        "".join(p.get("text", "") for p in content if p.get("type") == "text")
    images = 0 if isinstance(content, str) else sum(p.get("type") == "image" for p in content)
    if said.startswith("/compact"):
        out({"type": "system", "subtype": "status", "status": "compacting"})
        out({"type": "system", "subtype": "status", "status": None,
             "compact_result": "success"})
        out({"type": "system", "subtype": "compact_boundary", "compact_metadata": {
            "trigger": "manual", "pre_tokens": 46000, "post_tokens": 11000}})
        out({"type": "user", "message": {"role": "user", "content":
             "This session is being continued from a previous conversation. Summary"
             + said[len("/compact"):]}, "isReplay": False, "isSynthetic": True})
        replay("<local-command-stdout>Compacted </local-command-stdout>",
               local_command_run={"command": "compact", "args": said[9:]})
        result("", num_turns=0)
        continue
    if os.path.exists(here + ".init"):  # each turn starts with one (tools, MCP servers)
        out({"type": "system", "subtype": "init", "session_id": session,
             **json.loads(open(here + ".init").read())})
    replay(content)
    save("user", {"role": "user", "content": content})
    if working:  # a message while the tool runs: read after it, before the next step
        tool_result(working, "done", extra={"stdout": "done", "stderr": "",
                                            "interrupted": False})
        working = None
        text("m-steer", ["Steered."])
        result("Steered.")
        continue
    if said == "hi":
        text("m-hi", ["Hel", "lo!"])
        result("Hello!")
    elif said == "tool":
        tool("m-tool", "toolu_1", "pytest")
        tool_result("toolu_1", "1 failed\nExit code 1", is_error=True,
                    extra="Error: 1 failed\nExit code 1")
        text("m-tool2", ["Fixed."])
        result("Fixed.")
    elif said == "slow":
        tool("m-slow", "toolu_slow", "make build")
        working = "toolu_slow"
    elif said in ("delegate", "delegated"):  # a subagent works on in the background, or ended
        out({"type": "system", "subtype": "background_tasks_changed", "session_id": session,
             "tasks": [{"task_id": "t1", "task_type": "local_agent", "description": "Read"}]
             if said == "delegate" else []})
        result("Started.")
    elif said == "fail":
        result("API Error: 529 overloaded", error=True, subtype="error_during_execution")
    elif said == "ask":
        out({"type": "control_request", "request_id": "cc-1",
             "request": {"subtype": "can_use_tool", "tool_name": "Write"}})
    elif images:
        text("m-img", [f"Saw {images} image(s)."])
        result("Saw it.")
    else:
        text("m-x", ["OK."])
        result("OK.")
'''

CLAUDE_AGENT = ('name = "claudy"\nharness = "claude"\ncontext = ["MISSION.md"]\n'
                '[models]\nclaude = "sonnet"\n')


def fake_claude(bin_dir: Path, monkeypatch) -> Path:
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return bin_dir / "claude.argv"


def _argv(path: Path) -> list[str]:
    return json.loads(path.read_text().splitlines()[-1])


def _open(api, tmp_path, monkeypatch, body=None):
    argv = fake_claude(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    code, chat = api("POST", "/api/v1/agents/claudy/chats", body or {})
    assert code == 201, chat
    return argv, chat


def _until_idle(api, cid, after=0):
    return api.events(cid, lambda e: e["type"] == "busy" and not e["busy"], after=after)


def test_claude_chat_starts_streams_and_records(tmp_path, monkeypatch, api):
    argv, chat = _open(api, tmp_path, monkeypatch)
    args = _argv(argv)
    assert args[:3] == ["--permission-mode", "bypassPermissions", "--model"]
    assert args[3] == "sonnet"
    for flag in ("--input-format", "--output-format", "--include-partial-messages",
                 "--replay-user-messages", "--verbose", "-p"):
        assert flag in args
    assert args[args.index("--disallowedTools") + 1] == "AskUserQuestion"
    assert args[args.index("--permission-prompts") + 1] == "none"
    assert "--resume" not in args
    session = args[args.index("--session-id") + 1]
    assert chat["session_id"] == session and len(session) == 36
    assert chat["harness"] == "claude" and chat["busy"] is False
    assert chat["model"] == {"provider": "anthropic", "id": "sonnet", "name": "Sonnet"}
    assert chat["thinking"] == "medium"
    assert chat["capabilities"] == {
        "commands": ["session", "compact", "thinking"], "attachments": True,
        "images": True, "subagents": False, "suggestions": True,
        "thinking": {"label": "Effort", "levels": ["low", "medium", "high", "max"]}}
    assert chat["account"] == {"plan": "Claude Team", "provider": "firstParty"}
    assert "example.com" not in json.dumps(chat)  # never the account's email
    env = json.loads((argv.parent / "claude.env").read_text())
    assert env["ANTHROPIC_API_KEY"] is None and env["TAU_SUBAGENTS"] is None
    cid = chat["chat_id"]

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"}) == (200, {"sent": "prompt"})
    seen = _until_idle(api, cid)
    assert [e["type"] for e in seen] == ["busy", "step", "partial", "partial", "step", "busy"]
    assert seen[1]["steps"][0] == {"kind": "user", "text": "hi"}
    assert [e["steps"][0]["text"] for e in seen[2:5]] == ["Hel", "Hello!", "Hello!"]

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "tool"})[0] == 200
    seen = _until_idle(api, cid, seen[-1]["seq"])
    kinds = [e["type"] for e in seen]
    assert kinds[:2] == ["busy", "step"] and "error" not in kinds
    start = next(e for e in seen if e["type"] == "tool_start")["call"]
    assert start["call_id"] == "toolu_1" and start["kind"] == "shell"
    assert start["title"] and start["status"] == "running" and start["started_at"]
    assert next(e for e in seen if e["type"] == "activity")["text"] == "running Bash"
    end = next(e for e in seen if e["type"] == "tool_end")["call"]
    assert end["status"] == "error" and end["exit_code"] == 1 and end["args"]["command"] == "pytest"
    assert "duration_s" in end and end["output"].startswith("1 failed")
    result_step = seen[kinds.index("tool_end") + 1]
    assert result_step["type"] == "step" and result_step["steps"][0]["kind"] == "result"
    assert seen[-2]["steps"][0]["text"] == "Fixed."

    # The saved conversation reads like any other Claude Code session.
    code, thread = api("GET", f"/api/v1/threads/{session}")
    assert code == 200 and [t["user"]["text"] for t in thread["turns"]] == ["hi", "tool"]

    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})
    ended = runs.history()[-1]
    assert ended["harness"] == "claude" and ended["mode"] == "chat" and ended["exit_code"] == 0
    assert ended["usage"] == {"model": "claude-sonnet-test", "tokens": 256, "cost_usd": 0.02}


def test_claude_chat_steers_and_stops(tmp_path, monkeypatch, api):
    _, chat = _open(api, tmp_path, monkeypatch)
    cid = chat["chat_id"]
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[1] == {"sent": "prompt"}
    seen = api.events(cid, lambda e: e["type"] == "activity")
    assert api("GET", f"/api/v1/chats/{cid}")[1]["busy"] is True
    # A message while it works steers it: Claude Code reads it after the running tool.
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "go left"})[1] == {"sent": "steer"}
    seen = _until_idle(api, cid, seen[-1]["seq"])
    kinds = [e["type"] for e in seen]
    assert kinds.count("busy") == 1  # no second start: the steer joins the turn
    assert seen[0]["steps"][0] == {"kind": "user", "text": "go left"}
    assert next(e for e in seen if e["type"] == "tool_end")["call"]["status"] == "ok"
    assert seen[-2]["steps"][0]["text"] == "Steered."

    # Stop: the running call ends as stopped, and that's no error.
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[0] == 200
    seen = api.events(cid, lambda e: e["type"] == "activity", after=seen[-1]["seq"])
    assert api("POST", f"/api/v1/chats/{cid}/abort", {}) == (200, {})
    seen = _until_idle(api, cid, seen[-1]["seq"])
    kinds = [e["type"] for e in seen]
    assert "error" not in kinds
    assert next(e for e in seen if e["type"] == "tool_end")["call"]["status"] == "stopped"
    assert api("GET", f"/api/v1/chats/{cid}")[1]["busy"] is False


def test_claude_chat_models_and_effort(tmp_path, monkeypatch, api):
    argv, chat = _open(api, tmp_path, monkeypatch, {"thinking": "high"})
    cid = chat["chat_id"]
    assert chat["thinking"] == "high"
    sonnet = {"provider": "anthropic", "id": "sonnet", "name": "Sonnet"}
    haiku = {"provider": "anthropic", "id": "haiku", "name": "Haiku"}
    code, models = api("GET", f"/api/v1/chats/{cid}/models")
    assert code == 200 and models["current"] == sonnet and haiku in models["models"]
    assert api("POST", f"/api/v1/chats/{cid}/commands/thinking", {}) == \
        (200, {"current": "high", "levels": ["low", "medium", "high", "max"]})
    code, data = api("POST", f"/api/v1/chats/{cid}/commands/thinking", {"level": "huge"})
    assert code == 400 and data["reason"] == "bad_args"
    assert api("POST", f"/api/v1/chats/{cid}/commands/thinking", {"level": "max"}) == \
        (200, {"current": "max"})

    code, data = api("POST", f"/api/v1/chats/{cid}/model", {"provider": "openai", "model": "x"})
    assert code == 400
    code, data = api("POST", f"/api/v1/chats/{cid}/model",
                     {"provider": "anthropic", "model": "nope"})
    assert code == 502 and "not found" in data["error"]
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "anthropic", "model": "haiku"}) \
        == (200, {"current": haiku})
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    # Haiku has no effort levels: no chip. The switch's own echo isn't a message of yours.
    assert info["model"] == haiku and info["thinking"] is None
    assert info["capabilities"]["thinking"] == {"label": "Effort", "levels": []}
    assert not [e for e in api.chats.get(cid).events if e["type"] == "step"]

    # Reopening the conversation starts on the model and effort picked in it.
    session = chat["session_id"]
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})
    _until_idle(api, cid)
    api("POST", f"/api/v1/chats/{cid}/model", {"provider": "anthropic", "model": "sonnet"})
    api("POST", f"/api/v1/chats/{cid}/commands/thinking", {"level": "low"})
    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})
    code, again = api("POST", "/api/v1/agents/claudy/chats", {"session_id": session})
    assert code == 201 and again["model"] == sonnet and again["thinking"] == "low"
    args = _argv(argv)
    assert args[args.index("--resume") + 1] == session
    assert args[args.index("--model") + 1] == "sonnet"


def test_a_model_switch_before_the_first_message_is_no_title(tmp_path, monkeypatch, api):
    _, chat = _open(api, tmp_path, monkeypatch)
    cid, session = chat["chat_id"], chat["session_id"]
    assert api("POST", f"/api/v1/chats/{cid}/model",
               {"provider": "anthropic", "model": "haiku"})[0] == 200
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})
    _until_idle(api, cid)
    # Claude Code saved the switch as `/model haiku`, first; the title is the message.
    code, thread = api("GET", f"/api/v1/threads/{session}?steps=0")
    assert code == 200 and [t["user"]["text"] for t in thread["turns"]] == ["/model haiku", "hi"]
    assert (thread["title"], thread["title_source"]) == ("hi", "message")
    (listed,) = api("GET", "/api/v1/agents/claudy/threads")[1]
    assert (listed["title"], listed["title_source"]) == ("hi", "message")
    code, found = api("GET", "/api/v1/search?q=hi")
    assert [t["title"] for t in found["title_matches"]] == ["hi"]
    assert api("GET", "/api/v1/search?q=haiku")[1]["title_matches"] == []


def test_a_chat_left_before_its_first_message_is_no_conversation(tmp_path, monkeypatch, api):
    # The app opened a chat and picked a model, then died before sending anything.
    _, chat = _open(api, tmp_path, monkeypatch)
    cid, session = chat["chat_id"], chat["session_id"]
    assert api("POST", f"/api/v1/chats/{cid}/model",
               {"provider": "anthropic", "model": "haiku"})[0] == 200

    def listed():
        return api("GET", "/api/v1/agents/claudy/threads")[1]

    assert listed() == []  # only a `/model haiku` line: nothing said yet
    assert api("GET", "/api/v1/search?q=haiku")[1]["total_conversations"] == 0
    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})  # (the idle limit, say)
    assert listed() == []
    (run,) = runs.history()
    assert run["sent"] is False and run["exit_code"] == 0

    # Opening it again still works (the app reopens it on the model picked), and its first
    # message makes it a conversation, titled by that message.
    code, again = api("POST", "/api/v1/agents/claudy/chats",
                      {"session_id": session, "model": "anthropic/sonnet"})
    assert code == 201 and again["session_id"] == session
    assert listed() == []
    api("POST", f"/api/v1/chats/{again['chat_id']}/messages", {"text": "hi"})
    (thread,) = listed()
    assert (thread["session_id"], thread["runs"]) == (session, 2)
    _until_idle(api, again["chat_id"])
    assert listed()[0]["title"] == "hi"
    assert [t["title"] for t in api("GET", "/api/v1/search?q=hi")[1]["title_matches"]] == ["hi"]
    assert [r["sent"] for r in runs.history()] == [False, True]


def test_claude_chat_commands(tmp_path, monkeypatch, api):
    _, chat = _open(api, tmp_path, monkeypatch)
    cid = chat["chat_id"]
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "tool"})
    seen = _until_idle(api, cid)
    code, stats = api("POST", f"/api/v1/chats/{cid}/commands/session", {})
    assert code == 200
    assert stats["context"] == {"tokens": 50000, "window": 200000, "percent": 25.0}
    assert stats["tokens"] == {"input": 6, "output": 10, "cache_read": 200, "cache_write": 40,
                               "total": 256}
    assert stats["cost"] == 0.01
    assert stats["messages"] == {"user": 1, "assistant": 2, "tool_calls": 1, "total": 4}
    assert stats["model"]["id"] == "sonnet" and stats["thinking"] == "medium"
    assert stats["session_id"] == chat["session_id"] and stats["session_file"].endswith(".jsonl")

    code, data = api("POST", f"/api/v1/chats/{cid}/commands/compact",
                     {"instructions": "the plan"})
    assert code == 200
    assert data == {"summary": "This session is being continued from a previous conversation."
                               " Summary the plan", "tokens_before": 46000,
                    "tokens_after": 11000}
    assert api("GET", f"/api/v1/chats/{cid}")[1]["busy"] is False
    events = api.chats.get(cid).events
    assert any(e["type"] == "activity" and e["text"] == "compacting the conversation"
               for e in events if e["seq"] > seen[-1]["seq"])
    for name in ("export", "reload"):
        code, data = api("POST", f"/api/v1/chats/{cid}/commands/{name}", {})
        assert code == 400 and data["reason"] == "unknown_command"
    code, data = api("POST", f"/api/v1/chats/{cid}/subagents", {"enabled": False})
    assert code == 400


def test_claude_chat_images_errors_and_requests(tmp_path, monkeypatch, api):
    argv, chat = _open(api, tmp_path, monkeypatch)
    cid = chat["chat_id"]
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4"
                           "z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg==")
    (tmp_path / "c" / "dot.png").write_bytes(png)
    (tmp_path / "c" / "notes.txt").write_text("notes")
    body = {"text": "look", "attachments": ["dot.png", "notes.txt"]}
    assert api("POST", f"/api/v1/chats/{cid}/messages", body)[0] == 200
    seen = _until_idle(api, cid)
    assert seen[-2]["steps"][0]["text"] == "Saw 1 image(s)."

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "fail"})[0] == 200
    seen = _until_idle(api, cid, seen[-1]["seq"])
    assert [e for e in seen if e["type"] == "error"][0]["text"] == "API Error: 529 overloaded"

    # Claude Code asking tlon something (a permission, say) gets a refusal, not silence.
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "ask"})[0] == 200
    _until_idle(api, cid, seen[-1]["seq"])
    asked = json.loads((argv.parent / "claude.asked").read_text())
    assert asked["response"]["subtype"] == "error" and asked["response"]["request_id"] == "cc-1"


def test_claude_chat_that_cannot_start(tmp_path, monkeypatch, api):
    fake_claude(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "1")
    code, data = api("POST", "/api/v1/agents/claudy/chats", {})
    assert code == 502 and data["error"] == "claude stopped: Error: something broke at start"
    assert api("GET", "/api/v1/chats") == (200, [])
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    code, data = api("POST", "/api/v1/agents/claudy/chats", {})
    assert code == 502 and "claude not found" in data["error"]


def test_agents_say_whether_they_chat(tmp_path, monkeypatch, api):
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    registry.add(make_agent(tmp_path / "a"))
    registry.add(make_agent(tmp_path / "p", 'name = "pie"\nharness = "pi"\n'))
    assert api("GET", "/api/v1/agents/claudy")[1]["chat"] is True
    assert api("GET", "/api/v1/agents/demo")[1]["chat"] is True
    assert api("GET", "/api/v1/agents/pie")[1]["chat"] is False
    code, data = api("POST", "/api/v1/agents/pie/chats", {})
    assert code == 400 and "pi" in data["error"]


def test_claude_usage_adds_up_a_chat():
    """A chat's log has a result per turn: tokens add up; the cost is the process's running
    total, which starts again when the process does."""
    def result(cost):
        return {"type": "result", "total_cost_usd": cost,
                "usage": {"input_tokens": 1, "output_tokens": 2}}
    lines = [{"type": "assistant", "message": {"model": "m1", "content": []}},
             result(0.5), result(0.75), result(0.25)]
    usage = harnesses.get("claude").usage("\n".join(json.dumps(e) for e in lines))
    assert usage == {"model": "m1", "tokens": 9, "cost_usd": 1.0}


def test_claude_resumes_only_saved_sessions(tmp_path, monkeypatch):
    fake_claude(tmp_path / "bin", monkeypatch)
    claude = harnesses.get("claude")
    loaded = manifest.load(make_agent(tmp_path / "x", CLAUDE_AGENT))
    fresh = claude.rpc(loaded, "11111111-1111-1111-1111-111111111111")
    assert fresh[fresh.index("--session-id") + 1].startswith("1111") and "--resume" not in fresh
    saved = Path.home() / ".claude" / "projects" / "-x"
    saved.mkdir(parents=True)
    (saved / "22222222-2222-2222-2222-222222222222.jsonl").write_text("")
    again = claude.rpc(loaded, "22222222-2222-2222-2222-222222222222")
    assert again[again.index("--resume") + 1].startswith("2222")
