"""Action routes: run a job now, one-off runs, retry, resume, pause and edit jobs."""

import http.client
import json
import threading
import time

import pytest

from tests.test_cli import fake_tau
from tests.test_jobs import agent
from tlon import cli, jobs, launchd, registry, runs, server

TOKEN = "secret-token"


class FakeChat:
    def __init__(self, session_id):
        self.session_id = session_id


class FakeChats:
    def __init__(self):
        self.open: list[FakeChat] = []

    def all(self):
        return self.open

    def close_all(self):
        pass


@pytest.fixture
def chats():
    return FakeChats()


@pytest.fixture
def call(tmp_path, monkeypatch, chats):
    """A server on a free port; returns a helper that sends JSON and returns (status, data)."""
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    srv = server.make_server(0, TOKEN, chats=chats)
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


def finished(run_id: str, timeout: float = 20) -> dict:
    """Wait for a background run to record its end."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = next((r for r in runs.history() if r["run_id"] == run_id), None)
        if run and "exit_code" in run:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} didn't end")


def test_run_a_job_now(tmp_path, monkeypatch, call):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 202
    assert data["kind"] == "dream" and data["job"] == "dream" and data["agent"] == "demo"
    assert data["session_id"] == data["run_id"]
    run = finished(data["run_id"])
    assert run["exit_code"] == 0 and run["prompt"].startswith("Dream: tidy up.")
    assert "Dream: tidy up." in argv.read_text().splitlines()
    err = tmp_path / "home" / "logs" / "demo" / f"{data['run_id']}.err.log"
    assert "started; log:" in err.read_text()

    # Paused jobs still run when you ask.
    jobs.set_paused(registry.get("demo"), ["dream"], True)
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 202 and finished(data["run_id"])["exit_code"] == 0


def test_run_now_refuses_a_running_job(tmp_path, call):
    agent(tmp_path)
    runs.start("busy-1", agent="demo", harness="tau", session_id="busy-1", mode="run",
               job="dream", prompt="Dream.")
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 409 and "already running" in data["error"]
    assert call("POST", "/agents/demo/jobs/ghost/run", {})[0] == 404
    assert call("POST", "/agents/ghost/jobs/dream/run", {})[0] == 404


def test_one_off_run(tmp_path, monkeypatch, call):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    prompt = "Write a post\nabout --flags and -p"
    code, data = call("POST", "/agents/demo/runs", {"prompt": prompt})
    assert code == 202 and data["mode"] == "run" and data["job"] is None
    run = finished(data["run_id"])
    assert run["prompt"] == prompt
    assert argv.read_text().endswith(prompt + "\n")
    assert call("POST", "/agents/demo/runs", {"prompt": " "})[0] == 400
    assert call("POST", "/agents/demo/runs", {})[0] == 400


def test_a_run_that_cant_start_is_an_error(tmp_path, monkeypatch, call):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # no tau
    agent(tmp_path)
    code, data = call("POST", "/agents/demo/runs", {"prompt": "x"})
    # The run records its start before the harness is found, so it starts, then fails.
    assert code == 202
    assert finished(data["run_id"])["exit_code"] == 127


def test_start_run_reports_why_it_didnt_start(tmp_path):
    agent(tmp_path)
    with pytest.raises(server.AgentError, match="didn't start: no run matches 'nope'"):
        server.start_run("demo", ["resume", "nope", "-p", "-"], "x")


def test_retry_a_failed_job_run(tmp_path, monkeypatch, call):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("failed-1", agent="demo", harness="tau", session_id="failed-1", mode="run",
               job="dream", prompt="Dream.")
    runs.end("failed-1", 1)
    code, data = call("POST", "/runs/failed-1/retry", {})
    assert code == 202 and data["retry_of"] == "failed-1" and data["job"] == "dream"
    run = finished(data["run_id"])
    assert run["exit_code"] == 0 and run["session_id"] == data["run_id"]
    assert "Dream: tidy up." in argv.read_text().splitlines()  # the job as defined now

    code, detail = call("GET", f"/runs/{data['run_id']}")
    assert detail["retry_of"] == "failed-1"


def test_retry_errors(tmp_path, call):
    agent(tmp_path)
    runs.start("busy-1", agent="demo", harness="tau", session_id="busy-1", mode="run",
               prompt="x")
    assert call("POST", "/runs/busy-1/retry", {})[0] == 409
    runs.start("chat-1", agent="demo", harness="tau", session_id="s", mode="chat")
    runs.end("chat-1", 0)
    code, data = call("POST", "/runs/chat-1/retry", {})
    assert code == 400 and "tlon resume" in data["error"]
    assert call("POST", "/runs/zzzz/retry", {})[0] == 404


def test_resume_a_run_with_a_message(tmp_path, monkeypatch, call, chats):
    argv = fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("failed-1", agent="demo", harness="tau", session_id="failed-1", mode="run",
               job="dream", prompt="Dream.")
    runs.end("failed-1", 1)

    chats.open.append(FakeChat("failed-1"))
    code, data = call("POST", "/runs/failed-1/resume", {"message": "carry on"})
    assert code == 409 and "open in a chat" in data["error"]
    chats.open.clear()

    code, data = call("POST", "/runs/failed-1/resume",
                      {"message": "The rate limit has reset, carry on."})
    assert code == 202 and data["mode"] == "resume" and data["resumed_from"] == "failed-1"
    assert data["session_id"] == "failed-1"
    assert finished(data["run_id"])["exit_code"] == 0
    sent = argv.read_text().splitlines()
    assert sent[sent.index("--session") + 1] == "failed-1"
    assert sent[-1] == "The rate limit has reset, carry on."

    # The thread shows both runs.
    code, threads = call("GET", "/agents/demo/threads")
    assert threads[0]["session_id"] == "failed-1" and threads[0]["runs"] == 2

    assert call("POST", "/runs/failed-1/resume", {})[0] == 400
    runs.start("nosess", agent="demo", harness="tau", session_id=None, mode="chat")
    runs.end("nosess", 0)
    assert call("POST", "/runs/nosess/resume", {"message": "x"})[0] == 400
    runs.start("busy-1", agent="demo", harness="tau", session_id="failed-1", mode="resume")
    code, data = call("POST", "/runs/failed-1/resume", {"message": "x"})
    assert code == 409 and "busy" in data["error"]


def test_pause_and_resume_routes(tmp_path, isolated, call):
    agent(tmp_path)
    code, data = call("POST", "/agents/demo/jobs/dream/pause", {})
    assert code == 200 and data["name"] == "dream" and data["paused"] is True
    assert jobs.is_paused("demo", "dream")
    code, status = call("GET", "/agents/demo")
    assert {j["name"]: j["paused"] for j in status["jobs"]} == {"dream": True, "weekly": False}
    assert status["paused"] is False

    code, data = call("POST", "/agents/demo/pause", {})
    assert code == 200 and data["paused"] is True
    assert [j["paused"] for j in data["jobs"]] == [True, True]
    assert call("GET", "/status")[1]["agents"][0]["paused"] is True

    code, data = call("POST", "/agents/demo/jobs/weekly/resume", {})
    assert data["paused"] is False
    code, data = call("POST", "/agents/demo/resume", {})
    assert [j["paused"] for j in data["jobs"]] == [False, False]
    assert jobs.paused() == {}
    assert isolated == []  # launchd untouched

    assert call("POST", "/agents/demo/jobs/ghost/pause", {})[0] == 404
    registry.remove("demo")
    folder = tmp_path / "b"
    folder.mkdir()
    (folder / "agent.toml").write_text('name = "nojobs"\n')
    registry.add(folder)
    assert call("POST", "/agents/nojobs/pause", {})[0] == 400


def test_edit_job_route(tmp_path, isolated, call):
    agent(tmp_path)
    assert call("POST", "/agents/demo/jobs/dream/pause", {})[0] == 200
    assert cli.main(["schedule"]) == 0
    isolated.clear()

    code, data = call("PATCH", "/agents/demo/jobs/dream",
                      {"schedule": "weekdays 08:30", "prompt": "Dream less.", "retries": 2})
    assert code == 200
    assert data["changed"] and data["reinstalled"] and data["committed"] is False
    job = data["job"]
    assert (job["schedule"], job["prompt"], job["retries"], job["paused"], job["state"]) == (
        "weekdays 08:30", "Dream less.", 2, True, "scheduled")
    assert any(c[0] == "bootstrap" for c in isolated)
    assert registry.get("demo").jobs["dream"]["prompt"] == "Dream less."
    toml = (tmp_path / "a" / "agent.toml").read_text()
    assert "# Nightly cleanup" in toml and toml.count("[jobs.") == 2
    assert launchd.plist_path("demo", "dream").exists()

    code, data = call("PATCH", "/agents/demo/jobs/dream", {"schedule": "nightly"})
    assert code == 400 and "invalid schedule" in data["error"]
    assert call("PATCH", "/agents/demo/jobs/dream", {"retries": 9})[0] == 400
    assert call("PATCH", "/agents/demo/jobs/ghost", {"retries": 1})[0] == 404
    assert call("PATCH", "/agents/demo", {})[0] == 404
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 2})
    assert code == 200 and data["changed"] is False


def test_patch_is_allowed_by_cors(tmp_path):
    srv = server.make_server(0, TOKEN, chats=FakeChats())
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("OPTIONS", "/api/v1/agents/demo/jobs/dream",
                     headers={"Host": f"127.0.0.1:{port}"})
        res = conn.getresponse()
        assert res.status == 204 and "PATCH" in res.getheader("Access-Control-Allow-Methods")
    finally:
        srv.shutdown()
        srv.server_close()
