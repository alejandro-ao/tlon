import http.client
import json
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import harnesses, registry, runs, server
from tlon.chat import Chats

TOKEN = "secret-token"

# `tau --mode rpc`, faked: answers commands on stdin with JSONL responses and events. "slow"
# keeps the agent working until a steer or abort comes.
FAKE_RPC = r'''
import json, sys, threading
args = sys.argv[1:]
session = args[args.index("--session") + 1] if "--session" in args else "fake-sess"
open(sys.argv[0] + ".argv", "w").write(json.dumps(args))
import os, time
open(sys.argv[0] + ".env", "w").write(json.dumps(
    {k: os.environ.get(k) for k in ("TAU_SUBAGENTS", "TAU_SUBAGENTS_MAX_DEPTH")}))
# Like Tau's subagents extension: summaries by id, and its settings.
subs = {}
sub_settings = {"enabled": os.environ.get("TAU_SUBAGENTS") != "0",
                "maxDepth": int(os.environ.get("TAU_SUBAGENTS_MAX_DEPTH") or 2),
                "maxConcurrent": 4}
def ext(event, data):
    out({"type": "extension_event", "extension": "subagents", "event": event, "data": data})
open(sys.argv[0] + ".pids", "a").write(f"{os.getpid()}\n")
time.sleep(float(os.environ.get("FAKE_TAU_START_DELAY") or 0))  # a slow start
def out(obj):  # (one write: a suggestion answers from its own thread)
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
def told(name):  # what a test left for the fake in `<script>.<name>` (JSON), if anything
    file = sys.argv[0] + "." + name
    return json.loads(open(file).read()) if os.path.exists(file) else None
def reply(cmd, data=None, ok=True, error=None):
    out({"type": "response", "id": cmd.get("id"), "command": cmd["type"], "success": ok,
         **({"data": data} if data is not None else {}), **({"error": error} if error else {})})
def assistant(text, tokens=100):
    return {"role": "assistant", "content": [{"type": "text", "text": text}],
            "model": "gpt-test", "usage": {"totalTokens": tokens, "cost": {"total": 0.001}}}
busy = False
models = [{"id": "gpt-test", "name": "GPT Test", "provider": "openai", "api": "x"},
          {"id": "qwen-test", "provider": "hf", "api": "x"}]
model = models[0]
if "--model" in args:  # agent.toml's model, or the one picked in the conversation
    model = next((m for m in models if m["id"] == args[args.index("--model") + 1]), model)
levels = {"gpt-test": ["off", "low", "medium", "high"], "qwen-test": []}
# Like Tau, the session keeps its thinking level: a resumed one starts with it.
saved = sys.argv[0] + ".thinking"
levels_by_session = json.loads(open(saved).read()) if os.path.exists(saved) else {}
thinking = levels_by_session.get(session, "medium") if "--session" in args else "medium"
if thinking not in levels[model["id"]]:
    thinking = (levels[model["id"]] or ["off"])[-1]
said = 0
# Like Tau, the session gets a name after its first message (FAKE_TAU_NAME, "none": never),
# FAKE_TAU_NAME_DELAY seconds later.
NAME = os.environ.get("FAKE_TAU_NAME", "Fake chat title")
named_at = None
lag = 0  # until when Tau still says it's streaming after a reply ends ("lag")
def save_settings(**fields):
    # Like Tau, a switch also saves the choice as the default for every session.
    home = os.environ.get("TAU_HOME") or os.path.expanduser("~/.tau")
    os.makedirs(home, exist_ok=True)
    open(os.path.join(home, "providers.json"), "w").write(json.dumps(fields))
for line in sys.stdin:
    cmd = json.loads(line)
    kind = cmd["type"]
    if kind == "get_state":
        name = NAME if named_at is not None and time.time() >= named_at and NAME != "none" \
            else None
        reply(cmd, {"sessionId": session, "sessionName": name,
                    "isStreaming": busy or time.time() < lag,
                    "model": model,
                    "thinkingLevel": thinking if levels[model["id"]] else "off"})
    elif kind == "get_session_stats":
        reply(cmd, {"sessionFile": f"/sessions/{session}.jsonl", "sessionId": session,
                    "userMessages": said, "assistantMessages": said, "toolCalls": 3,
                    "toolResults": 3, "totalMessages": 2 * said + 3,
                    "tokens": {"input": 41000, "output": 9200, "cacheRead": 412000,
                               "cacheWrite": 38000, "total": 500200},
                    "cost": 0.41, "contextUsage": {"tokens": 118000, "contextWindow": 272000,
                                                   "percent": told("percent") or 43.38}})
    elif kind == "get_available_thinking_levels":
        reply(cmd, {"levels": levels[model["id"]]})
    elif kind == "set_thinking_level":
        if cmd["level"] not in levels[model["id"]]:
            reply(cmd, ok=False, error=f"Thinking mode {cmd['level']} is not available")
            continue
        thinking = cmd["level"]
        levels_by_session[session] = thinking
        open(saved, "w").write(json.dumps(levels_by_session))
        save_settings(thinking={model["id"]: thinking})
        reply(cmd)
    elif kind == "compact":
        note = cmd.get("customInstructions")
        if note == "slow":
            time.sleep(1)
        if note == "hang":
            time.sleep(60)
        if said == 0:
            reply(cmd, ok=False, error="Nothing to compact (no messages yet)")
            continue
        reply(cmd, {"summary": "Summary" + (f" keeping {note}" if note else ""),
                    "firstKeptEntryId": "e9", "tokensBefore": 118000,
                    "estimatedTokensAfter": 14000, "details": {}})
    elif kind == "export_html":
        dest = cmd["outputPath"]
        if "slow" in dest:
            time.sleep(1)
        if "elsewhere" in dest:
            dest = dest.replace("elsewhere", "other")
        open(dest, "w").write(f"<html>{session}</html>")
        reply(cmd, {"path": dest})
    elif kind == "get_available_models":
        reply(cmd, {"models": models})
    elif kind == "set_model":
        found = [m for m in models if m["id"] == cmd["modelId"]
                 and m["provider"] == cmd.get("provider")]
        if not found:
            reply(cmd, ok=False, error=f"unknown model {cmd['modelId']}")
            continue
        model = found[0]
        if thinking not in levels[model["id"]]:
            thinking = levels_by_session[session] = (levels[model["id"]] or ["off"])[-1]
            open(saved, "w").write(json.dumps(levels_by_session))
        save_settings(default_provider=model["provider"], default_model=model["id"])
        reply(cmd, model)
    elif kind == "prompt":
        if busy and not cmd.get("streamingBehavior"):
            reply(cmd, ok=False, error="already streaming")
            continue
        if busy:  # Like Tau: with streamingBehavior, a prompt mid-run steers.
            reply(cmd)
            out({"type": "message_end", "message": {"role": "user", "content": cmd["message"]}})
            continue
        reply(cmd)
        busy = True
        said += 1
        if named_at is None:
            named_at = time.time() + float(os.environ.get("FAKE_TAU_NAME_DELAY") or 0)
        out({"type": "agent_start"})
        out({"type": "message_end", "message": {"role": "user", "content": cmd["message"]}})
        if cmd["message"] == "slow":
            out({"type": "tool_execution_start", "toolName": "bash"})
            continue
        if cmd["message"] == "tool":
            args = {"command": "pytest", "description": "Running tests"}
            out({"type": "message_end", "message": {
                "role": "assistant", "stopReason": "toolUse",
                "content": [{"type": "toolCall", "id": "c1", "name": "bash", "arguments": args}]}})
            out({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
                 "args": args})
            out({"type": "tool_execution_update", "toolCallId": "c1", "toolName": "bash",
                 "args": args, "partialResult": {"content": [{"type": "text", "text": "..."}]}})
            out({"type": "queue_update", "steering": ["hurry"], "followUp": []})
            out({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash",
                 "isError": False, "result": {
                     "content": [{"type": "text", "text": "1 failed\nCommand exited with code 1"}],
                     "details": {"exit_code": 1}}})
            out({"type": "message_end", "message": {
                "role": "toolResult", "toolCallId": "c1", "toolName": "bash", "isError": False,
                "content": [{"type": "text", "text": "1 failed"}], "details": {"exit_code": 1}}})
            failed = {"role": "assistant", "stopReason": "error", "errorMessage": "rate limit",
                      "content": []}
            out({"type": "message_end", "message": failed})
            out({"type": "agent_end", "messages": [failed], "willRetry": False})
            out({"type": "agent_settled"})
            busy = False
            continue
        if cmd["message"] == "delegate":
            sub = {"id": "sub1", "title": "Read payments", "task": "Read it", "depth": 1,
                   "parentId": None, "background": True, "status": "running",
                   "createdAt": 1765620000.0, "turns": 0, "toolCalls": 0,
                   "usage": {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0,
                             "cost": 0.002}}
            subs["sub1"] = sub
            ext("subagent_start", sub)
            ext("subagent_event", {"id": "sub1", "event": {"type": "message_end"}})
            ext("subagent_update", {**sub, "turns": 1})
        if cmd["message"] == "lag":
            lag = time.time() + 0.4
        out({"type": "message_update", "message": assistant("Hel")})
        out({"type": "message_end", "message": assistant("Hello!")})
        out({"type": "agent_settled"})
        busy = False
    elif kind == "steer":
        reply(cmd)
        out({"type": "message_end", "message": {"role": "user", "content": cmd["message"]}})
        out({"type": "message_end", "message": assistant("Steered.")})
        out({"type": "agent_settled"})
        busy = False
    elif kind in ("steer_subagent", "stop_subagent"):
        sub = subs.get(cmd.get("subagentId"))
        if sub is None:
            reply(cmd, ok=False, error=f"Unknown subagent: {cmd.get('subagentId')}")
        elif kind == "stop_subagent":  # as Tau: the summary now; the end follows
            reply(cmd, dict(sub))
            if sub["status"] == "running":
                sub["status"] = "stopped"
                ext("subagent_end", sub)
        elif sub["status"] != "running":
            reply(cmd, ok=False, error=f"Subagent {sub['id']} already finished ({sub['status']})")
        else:
            reply(cmd, sub)
    elif kind == "get_subagents":
        reply(cmd, {**sub_settings, "subagents": list(subs.values())})
    elif kind == "set_subagents":
        if "enabled" in cmd:
            sub_settings["enabled"] = cmd["enabled"]
        ext("subagents_settings", sub_settings)
        reply(cmd, sub_settings)
    elif kind == "abort":
        reply(cmd)
        out({"type": "agent_settled"})
        busy = False
    elif kind == "suggest_prompt" and told("suggest") is not None:
        # Like a newer Tau: no model call with nothing said, refused while streaming, and
        # answered beside other commands (after `delay` seconds).
        if busy or time.time() < lag:
            reply(cmd, ok=False, error="Cannot suggest a prompt while the agent is streaming")
            continue
        if said == 0:
            reply(cmd, {"suggestion": None, "usage": None})
            continue
        open(sys.argv[0] + ".asked", "a").write("asked\n")
        found = dict(told("suggest"))
        threading.Timer(found.pop("delay", 0), reply, (cmd, found)).start()
    elif kind == "get_tools" and os.path.exists(sys.argv[0] + ".tools"):
        # Like Tau's get_tools (a newer Tau): the tools listed in `<script>.tools`.
        reply(cmd, {"tools": json.loads(open(sys.argv[0] + ".tools").read())})
    else:  # (Tau says "Unknown command: <type>")
        reply(cmd, ok=False, error=f"unknown command {kind}")
'''


def fake_rpc_tau(bin_dir: Path, monkeypatch) -> Path:
    bin_dir.mkdir()
    script = bin_dir / "tau"
    script.write_text(f"#!{sys.executable}\n{FAKE_RPC}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return bin_dir / "tau.argv"


@pytest.fixture
def api(tmp_path, monkeypatch):
    chats = Chats()
    srv = server.make_server(0, TOKEN, chats)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=None, content_type="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}"}
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers["Content-Type"] = content_type
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, json.loads(raw) if raw else None

    def events(chat_id, until, after=0):
        """Read the chat's SSE stream until `until(event)` is true; returns the events."""
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", f"/api/v1/chats/{chat_id}/events?after={after}&token={TOKEN}",
                     headers={"Host": f"127.0.0.1:{port}"})
        res = conn.getresponse()
        assert res.status == 200 and res.getheader("Content-Type") == "text/event-stream"
        seen = []
        while True:
            line = res.fp.readline().decode()
            assert line, "stream ended early"
            if line.startswith("data: "):
                seen.append(json.loads(line[6:]))
                if until(seen[-1]):
                    conn.close()
                    return seen

    call.events = events
    call.chats = chats
    yield call
    srv.shutdown()
    srv.server_close()
    chats.close_all()


def test_chat_streams_steers_aborts_and_ends(tmp_path, monkeypatch, api):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))

    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    assert code == 201, chat
    assert chat["session_id"] == "fake-sess" and chat["busy"] is False
    assert json.loads(argv.read_text())[-2:] == ["--mode", "rpc"]
    started = runs.history()[-1]
    assert started["mode"] == "chat" and started["via"] == "api"
    cid = chat["chat_id"]

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"}) == (200, {"sent": "prompt"})
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    kinds = [e["type"] for e in seen]
    assert kinds == ["busy", "step", "partial", "step", "busy"]
    assert seen[2]["steps"][0]["text"] == "Hel" and seen[3]["steps"][0]["text"] == "Hello!"
    assert [e["seq"] for e in seen] == sorted(e["seq"] for e in seen)

    # While it works, a message steers it; Stop aborts.
    last = seen[-1]["seq"]
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[1] == {"sent": "prompt"}
    seen = api.events(cid, lambda e: e["type"] == "activity", after=last)
    assert seen[-1]["text"] == "running bash"
    assert api("GET", f"/api/v1/chats/{cid}")[1]["busy"] is True
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "go left"})[1] == {"sent": "steer"}
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"], after=seen[-1]["seq"])
    assert seen[-2]["steps"][0]["text"] == "Steered."

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[1] == {"sent": "prompt"}
    api.events(cid, lambda e: e["type"] == "activity", after=seen[-1]["seq"])
    assert api("POST", f"/api/v1/chats/{cid}/abort", {}) == (200, {})
    for _ in range(50):
        if not api("GET", f"/api/v1/chats/{cid}")[1]["busy"]:
            break
        time.sleep(0.05)
    assert api("GET", "/api/v1/chats")[1][0]["chat_id"] == cid

    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})
    assert api("GET", "/api/v1/chats") == (200, [])
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "x"})[0] == 404
    ended = runs.history()[-1]
    assert ended["exit_code"] == 0 and ended["usage"]["tokens"] == 200


def test_continue_a_recorded_conversation(tmp_path, monkeypatch, api):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    runs.start("old", agent="demo", harness="tau", session_id="sess-1", mode="chat")
    runs.end("old", 0)

    assert api("POST", "/api/v1/agents/demo/chats", {"session_id": "nope"})[0] == 404
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})
    assert code == 201 and chat["session_id"] == "sess-1"
    assert json.loads(argv.read_text())[-2:] == ["--session", "sess-1"]
    assert runs.history()[-1]["resumed_from_session"] == "sess-1"
    # A second window opening the same conversation shares the chat.
    assert api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})[1]["chat_id"] == \
        chat["chat_id"]


def test_a_conversation_a_run_is_working_in_cant_be_opened(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    runs.start("old", agent="demo", harness="tau", session_id="sess-1", mode="run", prompt="x")
    runs.end("old", 1)
    # A headless run (the CLI, launchd, or run now) resuming it: its process is alive.
    runs.start("bg-run-1", agent="demo", harness="tau", session_id="sess-1", mode="resume",
               prompt="carry on")
    code, data = api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})
    assert code == 409 and data["reason"] == "running" and data["run_id"] == "bg-run-1"
    assert "bg-run-1" in data["error"] and api.chats.all() == []
    runs.end("bg-run-1", 0)
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})
    assert code == 201 and chat["session_id"] == "sess-1"
    # The chat's own run doesn't block a second window: it shares the chat.
    assert api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})[1]["chat_id"] == \
        chat["chat_id"]
    assert api("DELETE", f"/api/v1/chats/{chat['chat_id']}") == (200, {})

    # A run this server is starting in it, before it has recorded its start, counts too.
    monkeypatch.setitem(server._CLAIMS, ("session", "sess-1"), "starting-1")
    code, data = api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})
    assert code == 409 and data["reason"] == "running" and data["run_id"] == "starting-1"
    # A new conversation is never blocked.
    assert api("POST", "/api/v1/agents/demo/chats", {})[0] == 201


def test_chat_errors(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    registry.add(make_agent(tmp_path / "p", 'name = "pie"\nharness = "pi"\n'
                                           'context = ["MISSION.md"]\n'))
    assert api("POST", "/api/v1/agents/ghost/chats", {})[0] == 404
    code, data = api("POST", "/api/v1/agents/pie/chats", {})
    assert code == 400 and "Tau and Claude Code" in data["error"]
    assert api("POST", "/api/v1/agents/demo/chats", b"{", )[0] == 400
    assert api("POST", "/api/v1/agents/demo/chats", {}, content_type="text/plain")[0] == 400
    assert api("POST", "/api/v1/agents/demo/chats", [1])[0] == 400
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "  "})[0] == 400
    assert api("GET", "/api/v1/chats/nope")[0] == 404
    assert api("DELETE", "/api/v1/chats/nope")[0] == 404
    assert api("GET", f"/api/v1/chats/nope/events?token={TOKEN}")[0] == 404


def test_chat_models(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    gpt = {"provider": "openai", "id": "gpt-test", "name": "GPT Test"}
    qwen = {"provider": "hf", "id": "qwen-test", "name": "qwen-test"}
    assert chat["model"] == gpt
    cid = chat["chat_id"]
    assert api("GET", f"/api/v1/chats/{cid}/models") == (200, {"current": gpt,
                                                              "models": [gpt, qwen]})
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        == (200, {"current": qwen})
    assert api("GET", f"/api/v1/chats/{cid}")[1]["model"] == qwen
    assert api("GET", f"/api/v1/chats/{cid}/models")[1]["current"] == qwen
    code, data = api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "nope"})
    assert code == 502 and "unknown model" in data["error"]
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf"})[0] == 400
    monkeypatch.setattr(harnesses.Tau, "rpc_models", False)
    code, data = api("GET", f"/api/v1/chats/{cid}/models")
    assert code == 400 and "can't switch models" in data["error"]
    assert api("GET", "/api/v1/chats/nope/models")[0] == 404


def test_harness_that_fails_to_start(tmp_path, monkeypatch, api):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "tau").write_text("#!/bin/sh\necho 'no auth' >&2\nexit 2\n")
    (bin_dir / "tau").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    registry.add(make_agent(tmp_path / "a"))
    code, data = api("POST", "/api/v1/agents/demo/chats", {})
    assert code == 502 and "no auth" in data["error"]
    assert runs.history() == []


def test_idle_chats_are_closed(tmp_path, monkeypatch):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    chats = Chats(idle_limit=0.2)
    chat = chats.open("demo")
    for _ in range(100):
        if chat.closed:
            break
        time.sleep(0.05)
    assert chat.closed and chats.all() == []
    for _ in range(100):  # closing records the run's end just after `closed` is set
        if "exit_code" in runs.history()[-1]:
            break
        time.sleep(0.05)
    assert runs.history()[-1]["exit_code"] == 0


def test_idle_limit_zero_keeps_chats_open(tmp_path, monkeypatch):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    chats = Chats(idle_limit=0)
    chat = chats.open("demo")
    try:
        assert chats.idle(time.monotonic() + 10**6) == []
        chats.idle_limit = 60
        assert chats.idle(time.monotonic() + 10**6) == [chat]
    finally:
        chats.close_all()


def test_chat_events_show_tool_calls_live(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "tool"})
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    by_type = {}
    for event in seen:
        by_type.setdefault(event["type"], []).append(event)
        assert event["at"].endswith("+00:00")
    start = by_type["tool_start"][0]["call"]
    assert (start["call_id"], start["title"], start["kind"], start["status"]) == (
        "c1", "Running tests", "shell", "running")
    assert start["args"]["command"] == "pytest" and start["started_at"]
    assert by_type["tool_output"][0] == {**by_type["tool_output"][0], "call_id": "c1",
                                         "output": "..."}
    assert by_type["queue"][0]["steering"] == ["hurry"]
    end = by_type["tool_end"][0]["call"]
    assert (end["title"], end["status"], end["exit_code"]) == ("Running tests", "error", 1)
    assert end["args"]["command"] == "pytest" and end["duration_s"] >= 0 and end["ended_at"]
    tool_step = by_type["step"][1]["steps"][0]
    assert tool_step["kind"] == "tool" and tool_step["title"] == "Running tests"
    assert by_type["error"][0]["text"] == "rate limit"


def test_switching_a_chats_model_stays_in_that_chat(tmp_path, monkeypatch, api):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    settings = tmp_path / "user" / ".tau" / "providers.json"
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]

    # No settings file before: none after.
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        [0] == 200
    assert not settings.exists()
    # Tau's default stays what it was.
    settings.write_text('{"default_provider": "openai", "default_model": "gpt-test"}\n')
    assert api("POST", f"/api/v1/chats/{cid}/model",
               {"provider": "openai", "model": "gpt-test"})[0] == 200
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        [0] == 200
    assert settings.read_text() == '{"default_provider": "openai", "default_model": "gpt-test"}\n'

    # Reopening the conversation (after the idle limit, say) starts it with that model, not
    # the one agent.toml pins (openai-codex/gpt-test).
    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})
    assert runs.history()[-1]["model_choice"] == "hf/qwen-test"
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert code == 201
    args = json.loads(argv.read_text())
    assert args[args.index("--provider") + 1] == "hf"
    assert args[args.index("--model") + 1] == "qwen-test"
    # A new conversation uses agent.toml's model.
    api("DELETE", f"/api/v1/chats/{chat['chat_id']}")
    api("POST", "/api/v1/agents/demo/chats", {})
    args = json.loads(argv.read_text())
    assert args[args.index("--model") + 1] == "gpt-test"


def test_a_chat_left_before_its_first_message_is_not_listed(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        [0] == 200
    assert api("GET", "/api/v1/agents/demo/threads") == (200, [])
    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})
    assert api("GET", "/api/v1/agents/demo/threads") == (200, [])
    assert api("GET", "/api/v1/search?q=chat")[1]["title_matches"] == []

    # Opened again, its first message makes it a conversation.
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert code == 201
    assert api("POST", f"/api/v1/chats/{chat['chat_id']}/messages", {"text": "hello"})[0] == 200
    assert [t["session_id"] for t in api("GET", "/api/v1/agents/demo/threads")[1]] == \
        ["fake-sess"]
    assert [r["sent"] for r in runs.history()] == [False, True]


def test_a_chat_starts_on_the_model_and_thinking_picked_for_it(tmp_path, monkeypatch, api):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    settings = tmp_path / "user" / ".tau" / "providers.json"
    code, chat = api("POST", "/api/v1/agents/demo/chats",
                     {"model": "hf/qwen-test"})
    assert code == 201, chat
    args = json.loads(argv.read_text())
    assert args[args.index("--provider") + 1] == "hf"
    assert args[args.index("--model") + 1] == "qwen-test"
    assert chat["model"]["id"] == "qwen-test"
    assert runs.history()[-1]["model_choice"] == "hf/qwen-test"  # reopening keeps it
    api("DELETE", f"/api/v1/chats/{chat['chat_id']}")

    code, chat = api("POST", "/api/v1/agents/demo/chats",
                     {"model": "openai/gpt-test", "thinking": "high"})
    assert code == 201, chat
    assert (chat["model"]["id"], chat["thinking"]) == ("gpt-test", "high")
    assert not settings.exists()  # Tau's defaults stay as they were
    api("DELETE", f"/api/v1/chats/{chat['chat_id']}")

    # A level the model doesn't have: refused, and no chat (nor run) left behind.
    before = len(runs.history())
    code, data = api("POST", "/api/v1/agents/demo/chats",
                     {"model": "hf/qwen-test", "thinking": "high"})
    assert code == 400 and data["reason"] == "bad_args" and "no thinking levels" in data["error"]
    assert api("GET", "/api/v1/chats")[1] == [] and len(runs.history()) == before
    for body in ({"model": "qwen-test"}, {"model": "hf/a b"}, {"thinking": ""},
                 {"thinking": 3}, {"nope": 1}):
        assert api("POST", "/api/v1/agents/demo/chats", body)[0] == 400, body


def test_continuing_a_conversation_on_another_model(tmp_path, monkeypatch, api):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    api("DELETE", f"/api/v1/chats/{cid}")
    # Ended: it starts again on the model picked now.
    code, chat = api("POST", "/api/v1/agents/demo/chats",
                     {"session_id": "fake-sess", "model": "hf/qwen-test"})
    assert code == 201 and chat["model"]["id"] == "qwen-test"
    args = json.loads(argv.read_text())
    assert args[args.index("--model") + 1] == "qwen-test"
    # Still open: the same chat switches.
    code, again = api("POST", "/api/v1/agents/demo/chats",
                      {"session_id": "fake-sess", "model": "openai/gpt-test",
                       "thinking": "low"})
    assert code == 201 and again["chat_id"] == chat["chat_id"]
    assert (again["model"]["id"], again["thinking"]) == ("gpt-test", "low")


def test_a_retried_model_error_is_not_reported():
    events = harnesses.pi_rpc_events
    failed = {"role": "assistant", "stopReason": "error", "errorMessage": "context overflow",
              "content": []}
    answer = {"role": "assistant", "stopReason": "stop",
              "content": [{"type": "text", "text": "Hello"}]}
    # Tau compacts and retries: no error, though the failed call ended a message.
    assert [e["type"] for e in events({"type": "message_end", "message": failed})] == ["step"]
    assert events({"type": "agent_end", "messages": [failed], "willRetry": True}) == []
    assert events({"type": "compaction_end", "reason": "overflow", "willRetry": True}) == []
    assert events({"type": "auto_retry_start", "attempt": 1, "maxAttempts": 1,
                   "errorMessage": "context overflow"})[0]["type"] == "activity"
    assert events({"type": "agent_end", "messages": [answer], "willRetry": False}) == []
    # It gives up: then it's an error.
    assert events({"type": "agent_end", "messages": [failed]}) == [
        {"type": "error", "text": "context overflow"}]
    assert events({"type": "compaction_end", "reason": "overflow", "willRetry": False,
                   "aborted": True, "errorMessage": "Overflow compaction failed"}) == [
        {"type": "error", "text": "Overflow compaction failed"}]
