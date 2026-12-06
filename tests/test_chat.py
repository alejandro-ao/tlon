import http.client
import json
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import registry, runs, server
from tlon.chat import Chats

TOKEN = "secret-token"

# `tau --mode rpc`, faked: answers commands on stdin with JSONL responses and events. "slow"
# keeps the agent working until a steer or abort comes.
FAKE_RPC = r'''
import json, sys
args = sys.argv[1:]
session = args[args.index("--session") + 1] if "--session" in args else "fake-sess"
open(sys.argv[0] + ".argv", "w").write(json.dumps(args))
def out(obj): print(json.dumps(obj), flush=True)
def reply(cmd, data=None, ok=True, error=None):
    out({"type": "response", "id": cmd.get("id"), "command": cmd["type"], "success": ok,
         **({"data": data} if data is not None else {}), **({"error": error} if error else {})})
def assistant(text, tokens=100):
    return {"role": "assistant", "content": [{"type": "text", "text": text}],
            "model": "gpt-test", "usage": {"totalTokens": tokens, "cost": {"total": 0.001}}}
busy = False
for line in sys.stdin:
    cmd = json.loads(line)
    kind = cmd["type"]
    if kind == "get_state":
        reply(cmd, {"sessionId": session, "isStreaming": busy})
    elif kind == "prompt":
        if busy:
            reply(cmd, ok=False, error="already streaming")
            continue
        reply(cmd)
        busy = True
        out({"type": "agent_start"})
        out({"type": "message_end", "message": {"role": "user", "content": cmd["message"]}})
        if cmd["message"] == "slow":
            out({"type": "tool_execution_start", "toolName": "bash"})
            continue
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
    assert runs.history()[-1]["exit_code"] == 0
