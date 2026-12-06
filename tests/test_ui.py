import http.client
import json
import threading

import pytest

from tests.test_cli import fake_tau, make_agent
from tlon import cli, harnesses, launchd, manifest, registry, ui


@pytest.fixture
def server():
    srv = ui.make_server(0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def get(port: int, path: str, host: str | None = None) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    res = conn.getresponse()
    return res.status, res.read()


def test_pages_and_api(tmp_path, monkeypatch, server):
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["run", "demo", "-p", "write a post"]) == 0

    code, body = get(server, "/")
    assert code == 200 and b"<title>tlon</title>" in body

    code, body = get(server, "/api/status")
    assert code == 200 and json.loads(body)["agents"][0]["name"] == "demo"

    code, body = get(server, "/api/agents/demo/runs")
    runs = json.loads(body)
    assert code == 200 and runs[0]["usage"]["tokens"] == 1500

    code, body = get(server, f"/api/runs/{runs[0]['run_id'][:8]}")
    run = json.loads(body)
    assert code == 200
    assert run["prompt"] == "write a post" and run["final_text"] == "Hello there"
    assert [s["kind"] for s in run["transcript"]] == ["user", "text", "thinking", "text"]

    code, body = get(server, "/api/agents/demo/file?path=MISSION.md")
    assert code == 200 and json.loads(body)["text"] == "mission"


@pytest.mark.parametrize("path", [
    "/api/agents/demo/file?path=agent.toml",  # not a context file
    "/api/agents/demo/file?path=../../etc/passwd",
    "/api/agents/nope/runs",
    "/api/runs/zzzz",
    "/api/nothing",
])
def test_not_found(tmp_path, server, path):
    registry.add(make_agent(tmp_path / "a"))
    code, body = get(server, path)
    assert code == 404 and json.loads(body)["error"]


def test_rejects_other_hosts(server):
    code, _ = get(server, "/api/status", host="evil.example:80")
    assert code == 403


def test_transcripts():
    claude = "\n".join(json.dumps(e) for e in [
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": ""},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "a.md\n" * 2000}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
    ])
    steps = harnesses.get("claude").transcript(claude)
    assert [(s["kind"], s.get("name")) for s in steps] == [
        ("tool", "Bash"), ("result", "Bash"), ("text", None)]
    assert "more characters in the log" in steps[1]["text"]
    pi = "\n".join(json.dumps(e) for e in [
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "name": "read", "arguments": {"path": "x.md"}}]}},
        {"type": "message_end", "message": {"role": "toolResult", "toolName": "read",
                                             "content": [{"type": "text", "text": "hi"}]}},
    ])
    assert harnesses.get("pi").transcript(pi) == [
        {"kind": "tool", "text": '{\n  "path": "x.md"\n}', "name": "read"},
        {"kind": "result", "text": "hi", "name": "read"}]


def test_same_job_ignores_which_tlon(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a"))
    dev = tmp_path / "dev-tlon"
    dev.touch()
    wanted = launchd.plist(agent, "dream", launchd.executable(), "")
    installed = launchd.plist(agent, "dream", str(dev), "/usr/bin")
    assert launchd.same_job(installed, wanted)
    dev.unlink()  # the job would fail: its tlon is gone
    assert not launchd.same_job(installed, wanted)
