import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from tests.test_cli import fake_tau, make_agent
from tlon import cli, harnesses, launchd, manifest, registry, runs, server

TOKEN = "secret-token"


@pytest.fixture
def api(tmp_path, monkeypatch):
    """A server on a free port with a known token; returns a GET helper."""
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def get(path, token=TOKEN, host=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{port}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, headers=headers)
        res = conn.getresponse()
        body = res.read()
        return res.status, (json.loads(body) if body else None), res

    get.port = port
    yield get
    srv.shutdown()
    srv.server_close()


def tau_session(tmp_path, session_id: str, entries: list[dict]) -> None:
    folder = tmp_path / "user" / ".tau" / "sessions" / "agents-demo-1a2b3c"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.jsonl").write_text("\n".join(json.dumps(e) for e in entries))


def message(id_, parent, role, content, ts):
    return {"id": id_, "parent_id": parent, "type": "message", "timestamp": ts,
            "message": {"role": role, "content": content}}


def test_routes(tmp_path, monkeypatch, api):
    fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["run", "demo", "-p", "write a post"]) == 0
    run_id = runs.history()[-1]["run_id"]
    tau_session(tmp_path, run_id, [
        {"id": "s0", "type": "session_info"},
        message("m1", "s0", "user", "write a post", 1796410877.7),
        message("m2", "m1", "assistant", [{"type": "text", "text": "Draft one"}], 1796410880.0),
    ])

    code, data, _ = api("/api/v1")
    assert code == 200 and data["api"] == "v1"
    assert data["home"] == os.environ["TLON_HOME"]
    code, data, _ = api("/api/v1/status")
    assert data["agents"][0]["name"] == "demo"
    code, data, _ = api("/api/v1/agents/demo")
    assert data["health"] in {"ok", "attention"}

    code, data, _ = api("/api/v1/agents/demo/runs?limit=1")
    assert code == 200 and len(data) == 1 and data[0]["usage"]["tokens"] == 1500

    code, data, _ = api(f"/api/v1/runs/{run_id[:8]}")
    assert data["prompt"] == "write a post" and data["final_text"] == "Hello there"
    assert data["session_id"] == run_id
    assert [s["kind"] for s in data["transcript"]] == ["user", "text", "thinking", "text"]
    assert data["error"] is None and data["retries"] == [] and data["stderr"] == ""

    code, data, _ = api("/api/v1/agents/demo/threads")
    assert data == [{"session_id": run_id, "harness": "tau", "title": "write a post",
                     "title_is_custom": False, "title_source": "prompt",
                     "kinds": ["run"], "runs": 1,
                     "started_at": data[0]["started_at"], "last_at": data[0]["last_at"],
                     "last_status": "ok", "state": None, "state_at": None, "last": None,
                     "unread": False}]

    # A chat has no prompt: its title is its first message.
    runs.start("chat-1", agent="demo", harness="tau", session_id="sess-chat", mode="chat")
    runs.end("chat-1", 0)
    tau_session(tmp_path, "sess-chat", [message("c1", None, "user", "what's new?\nmore", 1.0)])
    code, data, _ = api("/api/v1/agents/demo/threads")
    assert {t["session_id"]: t["title"] for t in data} == {
        "sess-chat": "what's new?", run_id: "write a post"}

    code, data, _ = api(f"/api/v1/threads/{run_id}")
    assert code == 200 and data["total"] == 2 and data["live"] is False
    assert [(s["kind"], s["text"]) for s in data["steps"]] == [
        ("user", "write a post"), ("text", "Draft one")]
    assert data["steps"][0]["at"].startswith("2026-12-04T") and data["runs"][0]["run_id"] == run_id
    code, data, _ = api(f"/api/v1/threads/{run_id}?since=1")
    assert data["since"] == 1 and [s["text"] for s in data["steps"]] == ["Draft one"]

    code, data, _ = api("/api/v1/agents/demo/files?path=MISSION.md")
    assert data["text"] == "mission"


def test_failed_run_detail_has_error_stderr_and_retries(tmp_path, api):
    registry.add(make_agent(tmp_path / "a"))
    runs.start("r1", agent="demo", harness="tau", job="dream", mode="run")
    runs.end("r1", 1)
    runs.start("r2", agent="demo", harness="tau", job="dream", mode="resume", retry=True,
               resumed_from="r1")
    runs.end("r2", 1)
    err = server.paths.logs_dir() / "demo" / "dream.err.log"
    err.parent.mkdir(parents=True, exist_ok=True)
    err.write_text("demo: run r1 started; log: /r1.jsonl\nstarting\nRate limit reached.\n"
                   "demo: tau exited with 1; see /r1.jsonl\n"
                   "demo: resuming run r1 in 30s to retry\n"
                   "demo: run r2 started; log: /r2.jsonl\nOverloaded.\n")
    code, data, _ = api("/api/v1/runs/r1")
    assert code == 200 and data["status"] == "failed"
    assert data["stderr"] == ("demo: run r1 started; log: /r1.jsonl\nstarting\n"
                              "Rate limit reached.\ndemo: tau exited with 1; see /r1.jsonl\n"
                              "demo: resuming run r1 in 30s to retry")
    assert data["error"] == "Rate limit reached."
    assert [(r["run_id"], r["status"]) for r in data["retries"]] == [("r2", "failed")]
    assert data["attempt"] == 1
    # The retry has its own part of the file, and knows it's the second attempt.
    assert api("/api/v1/runs/r2")[1]["error"] == "Overloaded."
    assert api("/api/v1/runs/r2")[1]["attempt"] == 2
    # Later runs, and skipped runs of a paused job, add to the same file: they aren't r1's.
    runs.start("r3", agent="demo", harness="tau", job="dream", mode="run")
    runs.end("r3", 2)
    with err.open("a") as out:
        out.write("demo: dream is paused, so this scheduled run was skipped; "
                  "`tlon unpause demo dream` resumes it\n"
                  "demo: run r3 started; log: /r3.jsonl\nInvalid API key.\n")
    assert api("/api/v1/runs/r1")[1]["error"] == "Rate limit reached."
    assert api("/api/v1/runs/r2")[1]["error"] == "Overloaded."
    assert api("/api/v1/runs/r3")[1]["error"] == "Invalid API key."
    # A quiet failed run doesn't take an earlier run's error.
    runs.start("r4", agent="demo", harness="tau", job="dream", mode="run")
    runs.end("r4", 1)
    with err.open("a") as out:
        out.write("demo: run r4 started; log: /r4.jsonl\ndemo: tau exited with 1; see /r4.jsonl\n"
                  "demo: dream is paused, so this scheduled run was skipped; "
                  "`tlon unpause demo dream` resumes it\n")
    assert api("/api/v1/runs/r4")[1]["error"] == "tau exited with 1"
    # Starts that weren't due, and a catch-up's first line, end a run's part too.
    with err.open("a") as out:
        out.write("demo: run r4 started; log: /r4.jsonl\nQuota exceeded.\n"
                  "demo: dream already ran since its last time (Wed 02 Dec 07:00): run r4 at "
                  "Wed 02 Dec 07:00, so this scheduled run was skipped\n"
                  "demo: dream missed Wed 02 Dec 07:00, but its next time (Thu 03 Dec 07:00) is "
                  "less than 60 minutes away, so this catch-up was skipped\n"
                  "demo: dream missed Thu 03 Dec 07:00; running it now to catch up\n")
    assert api("/api/v1/runs/r4")[1]["stderr"] == ("demo: run r4 started; log: /r4.jsonl\n"
                                                   "Quota exceeded.")
    # No start line in the shared file: nothing of it is the run's.
    runs.start("r5", agent="demo", harness="tau", job="other", mode="run")
    runs.end("r5", 1)
    (server.paths.logs_dir() / "demo" / "other.err.log").write_text("Rate limit reached.\n")
    assert api("/api/v1/runs/r5")[1]["stderr"] == ""
    assert api("/api/v1/runs/r5")[1]["error"] == "exit 1"
    # A run started from the API has its own stderr file.
    (server.paths.logs_dir() / "demo" / "r3.err.log").write_text("tlon: tau not found\n")
    assert api("/api/v1/runs/r3")[1]["error"] == "tau not found"
    # tlon's own lines (started, exited, resuming) give way to the harness's.
    (server.paths.logs_dir() / "demo" / "r3.err.log").write_text(
        "demo: run r3 started; log: /x.jsonl\nfake tau: only --mode rpc is supported\n"
        "demo: tau exited with 2; see /x.jsonl\ndemo: resuming run r3 in 30s to retry\n")
    assert api("/api/v1/runs/r3")[1]["error"] == "fake tau: only --mode rpc is supported"
    (server.paths.logs_dir() / "demo" / "r3.err.log").write_text(
        "demo: run r3 started; log: /x.jsonl\ndemo: tau exited with 2; see /x.jsonl\n")
    assert api("/api/v1/runs/r3")[1]["error"] == "tau exited with 2"
    # Its automatic retries write to that file too, each after its own start line.
    runs.start("r6", agent="demo", harness="tau", job="dream", mode="resume", retry=True,
               resumed_from="r3")
    runs.end("r6", 1)
    with (server.paths.logs_dir() / "demo" / "r3.err.log").open("a") as out:
        out.write("demo: run r6 started; log: /r6.jsonl\nStill overloaded.\n")
    assert api("/api/v1/runs/r3")[1]["error"] == "tau exited with 2"
    assert api("/api/v1/runs/r6")[1]["error"] == "Still overloaded."


def test_auth_host_and_cors(tmp_path, api):
    registry.add(make_agent(tmp_path / "a"))
    assert api("/api/v1/status", token=None)[0] == 401
    assert api("/api/v1/status", token="wrong")[0] == 401
    assert api(f"/api/v1/status?token={TOKEN}", token=None)[0] == 200
    assert api("/api/v1/status", host="evil.example:80")[0] == 403
    assert api("/", token=None)[0] == 404
    code, _, res = api("/api/v1/status", token=None, method="OPTIONS")
    assert code == 204 and "Authorization" in res.getheader("Access-Control-Allow-Headers")
    assert api("/api/v1/status")[2].getheader("Access-Control-Allow-Origin") == "*"


@pytest.mark.parametrize("path, code", [
    ("/api/v1/agents/demo/files?path=agent.toml", 404),  # not a context file
    ("/api/v1/agents/demo/files?path=../../etc/passwd", 404),
    ("/api/v1/agents/nope", 404),
    ("/api/v1/agents/nope/threads", 404),
    ("/api/v1/runs/zzzz", 404),
    ("/api/v1/threads/never-recorded", 404),
    ("/api/v1/agents/demo/runs?limit=0", 400),
    ("/api/v1/threads/x?since=-1", 400),
    ("/api/v1/nothing", 404),
])
def test_errors(tmp_path, api, path, code):
    registry.add(make_agent(tmp_path / "a"))
    got, data, _ = api(path)
    assert got == code and data["error"]


def test_serve_process(tmp_path):
    """`tlon serve` prints its URL and token, leaves them in serve.json, and cleans up."""
    proc = subprocess.Popen([sys.executable, "-m", "tlon.cli", "serve", "--port", "0",
                             "--idle-limit", "120"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "TLON_SERVE_TOKEN": TOKEN})
    try:
        info = json.loads(proc.stdout.readline())
        assert info["token"] == TOKEN and info["url"].endswith("/api/v1")
        assert json.loads(server.info_file().read_text())["pid"] == proc.pid
        assert oct(server.info_file().stat().st_mode & 0o777) == "0o600"
        port = int(info["url"].split(":")[2].split("/")[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/v1", headers={"Authorization": f"Bearer {TOKEN}"})
        res = conn.getresponse()
        assert res.status == 200 and json.loads(res.read())["idle_limit_s"] == 7200
    finally:
        proc.send_signal(signal.SIGTERM)  # how an app stops it
        proc.wait(timeout=10)
    assert proc.returncode == 0
    assert not server.info_file().exists()


def test_threads_follow_the_current_branch():
    # m2 was retried as m3: the branch ending in the newest message wins.
    tau = "\n".join(json.dumps(e) for e in [
        message("m1", None, "user", "hi", 1.0),
        message("m2", "m1", "assistant", [{"type": "text", "text": "old answer"}], 2.0),
        message("m3", "m1", "assistant", [{"type": "text", "text": "new answer"}], 3.0),
    ])
    assert [s["text"] for s in harnesses.get("tau").thread(tau)] == ["hi", "new answer"]
    old_tau = "\n".join(json.dumps(e) for e in [  # older Tau: `parent` and `data`
        {"id": "a", "parent": None, "type": "message", "data": {"role": "user", "content": "q"}},
        {"id": "b", "parent": "a", "type": "message", "data": {"role": "error", "content": "x"}},
    ])
    assert [s["kind"] for s in harnesses.get("tau").thread(old_tau)] == ["user", "error"]
    claude = "\n".join(json.dumps(e) for e in [
        {"type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": "Dream."}},
        {"type": "user", "uuid": "u2", "parentUuid": "u1", "isMeta": True,
         "message": {"role": "user", "content": "<system-reminder>"}},
        {"type": "attachment", "uuid": "x1", "parentUuid": "u2"},
        {"type": "assistant", "uuid": "a1", "parentUuid": "x1", "isSidechain": True,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "subagent"}]}},
        {"type": "assistant", "uuid": "a2", "parentUuid": "x1",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
    ])
    steps = harnesses.get("claude").thread(claude)
    assert [(s["kind"], s["text"]) for s in steps] == [("user", "Dream."), ("text", "Done.")]
    assert steps[0]["id"] == "u1.0" and steps[0]["at"] == "2026-12-06T10:00:00Z"


def test_session_files_are_found_safely(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for rel in (".tau/sessions/agents-demo-1/abc.jsonl", ".claude/projects/-x-demo/abc.jsonl",
                ".pi/agent/sessions/--x-demo--/2026-12-06T10-15-34-080Z_abc.jsonl"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    for name in ("tau", "claude", "pi"):
        assert harnesses.get(name).session_file("abc").name.endswith("abc.jsonl")
        assert harnesses.get(name).session_file("*") is None
        assert harnesses.get(name).session_file("../abc") is None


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
    # A model call that failed (Tau and pi end it with stopReason "error") is an error step,
    # which is also the failed run's error line.
    failed = json.dumps({"type": "message_end", "message": {
        "role": "assistant", "content": [], "stopReason": "error",
        "errorMessage": "Rate limit reached for gpt-x."}})
    assert harnesses.get("tau").transcript(failed) == [
        {"kind": "error", "text": "Rate limit reached for gpt-x."}]


def test_same_job_ignores_which_tlon(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a"))
    dev = tmp_path / "dev-tlon"
    dev.touch()
    wanted = launchd.plist(agent, "dream", launchd.executable(), "")
    installed = launchd.plist(agent, "dream", str(dev), "/usr/bin")
    assert launchd.same_job(installed, wanted)
    dev.unlink()  # the job would fail: its tlon is gone
    assert not launchd.same_job(installed, wanted)


def test_server_info(api):
    code, data, _ = api("/api/v1/server")
    assert code == 200
    assert set(data) == {"hostname", "os", "home", "version"}
    assert data["os"] == {"darwin": "darwin"}.get(sys.platform, "linux")
    assert data["home"] == os.path.expanduser("~") and data["version"]


def test_host_any_loopback_port(tmp_path, api):
    """Through an SSH tunnel the client's port isn't the server's: any port is fine, the
    name must be loopback."""
    assert api("/api/v1/server", host="127.0.0.1:9000")[0] == 200
    assert api("/api/v1/server", host="localhost:51234")[0] == 200
    assert api("/api/v1/server", host="localhost")[0] == 200
    assert api("/api/v1/server", host="evil.example:7777")[0] == 403
    assert api("/api/v1/server", host="localhost.evil.example:7777")[0] == 403
    assert api("/api/v1/server", host="127.0.0.1:x")[0] == 403


def fetch(api, path):
    """GET a file's bytes (the `api` helper reads JSON)."""
    port = api.port
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}",
                                       "Authorization": f"Bearer {TOKEN}"})
    res = conn.getresponse()
    return res.status, res.read(), res


def test_download(tmp_path, api, monkeypatch):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (root / "outputs").mkdir()
    report = root / "outputs" / "résumé \"v2\".pdf"
    report.write_bytes(b"%PDF-1")
    from urllib.parse import quote
    code, body, res = fetch(api, f"/api/v1/files/download?path={quote(str(report))}")
    assert code == 200 and body == b"%PDF-1"
    assert res.getheader("Content-Disposition") == (
        "attachment; filename=\"r_sum_ _v2_.pdf\"; "
        "filename*=UTF-8''r%C3%A9sum%C3%A9%20%22v2%22.pdf")
    assert res.getheader("Content-Type") == "application/pdf"
    # The same file by ~/… (HOME is tmp_path/user in tests: put the agent there).
    home_agent = make_agent(tmp_path / "user" / "b", 'name = "b"\n')
    registry.add(home_agent)
    (home_agent / "notes.txt").write_text("hi")
    code, body, _ = fetch(api, "/api/v1/files/download?path=~/b/notes.txt")
    assert code == 200 and body == b"hi"
    # Relative to the tlon home.
    made = cli.main(["new", "inside", "--no-dream", "--mission", "x"])
    assert made == 0
    code, body, _ = fetch(api, "/api/v1/files/download?path=agents/inside/agent.toml")
    assert code == 200 and b'name = "inside"' in body


@pytest.mark.parametrize("path, code, reason", [
    ("", 400, "bad_args"),
    ("/etc/passwd", 403, "outside"),
    ("{root}/../secret.txt", 403, "outside"),
    ("{root}/.git/config", 403, "outside"),
    ("{root}/missing.txt", 404, "missing"),
])
def test_download_refuses(tmp_path, api, path, code, reason):
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (tmp_path / "secret.txt").write_text("no")
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "config").write_text("x")
    from urllib.parse import quote
    got, data, _ = api(f"/api/v1/files/download?path={quote(path.format(root=root))}")
    assert got == code and data["reason"] == reason


def test_download_errors_name_the_path_as_asked(tmp_path, api):
    registry.add(make_agent(tmp_path / "user" / "a"))
    got, data, _ = api("/api/v1/files/download?path=~/a/missing.txt")
    assert got == 404 and data["error"] == "no file '~/a/missing.txt' in the agent's folder"


def put_head(port: int, length: int) -> bytes:
    return (f"PUT /api/v1/settings HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\n\r\n").encode()


def test_a_body_over_the_limit_still_gets_its_answer(api):
    # Several times: closing with the body unread lost the answer in most tries, not all.
    size = 8 * server.MAX_BODY
    for _ in range(10):
        with socket.create_connection(("127.0.0.1", api.port), timeout=10) as sock:
            sock.sendall(put_head(api.port, size) + b"x" * size)
            answer = sock.makefile("rb").read()
        assert answer.startswith(b"HTTP/1.0 400") and b"request body too large" in answer


@pytest.mark.parametrize("most_bytes, most_time, piece, pause", [
    (100_000, 60, b"x" * 65536, 0),  # a body that never ends
    (2 ** 40, 0.3, b"x", 0.02),  # one that trickles in
])
def test_a_refused_body_is_only_read_so_far(api, monkeypatch, most_bytes, most_time, piece, pause):
    monkeypatch.setattr(server, "DRAIN_BYTES", most_bytes)
    monkeypatch.setattr(server, "DRAIN_TIME", most_time)
    with socket.create_connection(("127.0.0.1", api.port), timeout=10) as sock:
        sock.sendall(put_head(api.port, 2 ** 40))
        assert sock.recv(12) == b"HTTP/1.0 400"  # answered before the body ends
        end = time.monotonic() + 10
        with pytest.raises(ConnectionError):  # the server hangs up
            while time.monotonic() < end:
                sock.sendall(piece)
                time.sleep(pause)


def test_a_negative_content_length_is_refused(api):
    with socket.create_connection(("127.0.0.1", api.port), timeout=10) as sock:
        sock.sendall(put_head(api.port, -1))
        assert sock.recv(12) == b"HTTP/1.0 400"  # not a read until the client hangs up
