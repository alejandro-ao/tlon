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
import json, sys
args = sys.argv[1:]
if "--print" in args:  # a title call (`autotitle`): answer like `tau --print --mode json`
    import hashlib, os, re, time
    def opt(name):
        return args[args.index(name) + 1] if name in args else None
    prompt = sys.stdin.read()
    log = sys.argv[0] + ".print"
    open(log, "a").write(json.dumps({"args": args, "stdin": prompt}) + "\n")
    busy_flag = sys.argv[0] + ".printing"
    try:
        os.close(os.open(busy_flag, os.O_CREAT | os.O_EXCL))
    except FileExistsError:
        open(sys.argv[0] + ".overlap", "a").write("1\n")
    # Like Tau: the session goes under $TAU_HOME/sessions/<slug>-<hash of the cwd>.
    cwd = os.path.realpath(opt("--cwd"))
    home = os.environ.get("TAU_HOME") or os.path.expanduser("~/.tau")
    parts = cwd.strip("/").split("/")
    user = os.path.realpath(os.path.expanduser("~"))
    if cwd.startswith(user + "/"):
        parts = ["home", *cwd[len(user) + 1:].split("/")]
    slugs = [x for x in (re.sub(r"[^a-zA-Z0-9._-]+", "-", p).strip(".-_").lower()
                         for p in parts) if x]
    slug = "-".join(slugs)
    while len(slug) > 72 and len(slugs) > 1:
        slugs = slugs[1:]
        slug = "-".join(slugs)
    project = os.path.join(home, "sessions",
                           f"{slug}-{hashlib.sha256(cwd.encode()).hexdigest()[:6]}")
    os.makedirs(project, exist_ok=True)
    sid = opt("--session-id")
    path = os.path.join(project, sid + ".jsonl")
    open(os.path.join(project, f".{sid}.jsonl.lock"), "w").close()
    open(os.path.join(project, "index.jsonl"), "a").write(json.dumps(
        {"id": sid, "path": path, "cwd": cwd, "model": opt("--model"),
         "created_at": 0, "updated_at": 0}) + "\n")
    open(path, "w").write(json.dumps({"type": "message", "role": "user"}) + "\n")
    try:
        time.sleep(float(os.environ.get("FAKE_TAU_TITLE_DELAY") or 0))
        if os.environ.get("FAKE_TAU_TITLE_FAIL"):
            print("Error: provider said no", file=sys.stderr)
            sys.exit(1)
        title = os.environ.get("FAKE_TAU_TITLE", "Fake chat title")
        print(json.dumps({"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": title}]}}), flush=True)
    finally:
        os.unlink(busy_flag)
    sys.exit(0)
session = args[args.index("--session") + 1] if "--session" in args else "fake-sess"
open(sys.argv[0] + ".argv", "w").write(json.dumps(args))
import os, time
open(sys.argv[0] + ".pids", "a").write(f"{os.getpid()}\n")
time.sleep(float(os.environ.get("FAKE_TAU_START_DELAY") or 0))  # a slow start
def out(obj): print(json.dumps(obj), flush=True)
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
        reply(cmd, {"sessionId": session, "isStreaming": busy or time.time() < lag,
                    "model": model,
                    "thinkingLevel": thinking if levels[model["id"]] else "off"})
    elif kind == "get_session_stats":
        reply(cmd, {"sessionFile": f"/sessions/{session}.jsonl", "sessionId": session,
                    "userMessages": said, "assistantMessages": said, "toolCalls": 3,
                    "toolResults": 3, "totalMessages": 2 * said + 3,
                    "tokens": {"input": 41000, "output": 9200, "cacheRead": 412000,
                               "cacheWrite": 38000, "total": 500200},
                    "cost": 0.41, "contextUsage": {"tokens": 118000, "contextWindow": 272000,
                                                   "percent": 43.38}})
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
        if busy:
            reply(cmd, ok=False, error="already streaming")
            continue
        reply(cmd)
        busy = True
        said += 1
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
    elif kind == "abort":
        reply(cmd)
        out({"type": "agent_settled"})
        busy = False
    else:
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
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    for var in ("TAU_HOME", "PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)  # the harnesses' folders, under that HOME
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


def test_chat_errors(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    registry.add(make_agent(tmp_path / "c", 'name = "claudy"\nharness = "claude"\n'
                                           'context = ["MISSION.md"]\n'))
    assert api("POST", "/api/v1/agents/ghost/chats", {})[0] == 404
    code, data = api("POST", "/api/v1/agents/claudy/chats", {})
    assert code == 400 and "Tau" in data["error"]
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
