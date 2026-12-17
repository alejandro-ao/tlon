"""Action routes: run a job now, one-off runs, retry, resume, pause and edit jobs."""

import http.client
import json
import os
import plistlib
import subprocess
import sys
import threading
import time

import pytest

from tests.test_cli import fake_tau, make_agent
from tests.test_jobs import TOML, agent, committed_agent, git
from tlon import cli, context, jobs, launchd, registry, runs, server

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


def slow_tau(bin_dir, monkeypatch, seconds: float = 3) -> None:
    """A `tau` that works for a while, then succeeds."""
    bin_dir.mkdir()
    script = bin_dir / "tau"
    script.write_text(f"#!/bin/sh\nsleep {seconds}\nexit 0\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")


def parallel(*calls):
    """Run the calls at once; their results in order."""
    results = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def go(i, fn):
        barrier.wait()
        results[i] = fn()

    threads = [threading.Thread(target=go, args=(i, fn)) for i, fn in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_two_run_now_requests_at_once_start_one_run(tmp_path, monkeypatch, call):
    slow_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    results = parallel(lambda: call("POST", "/agents/demo/jobs/dream/run", {}),
                       lambda: call("POST", "/agents/demo/jobs/dream/run", {}))
    assert sorted(code for code, _ in results) == [202, 409]
    assert len([r for r in runs.history() if r.get("job") == "dream"]) == 1
    finished(next(d["run_id"] for code, d in results if code == 202))


def test_two_retries_at_once_start_one_run(tmp_path, monkeypatch, call):
    slow_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("failed-1", agent="demo", harness="tau", session_id="failed-1", mode="run",
               prompt="Write a post.")
    runs.end("failed-1", 1)
    results = parallel(lambda: call("POST", "/runs/failed-1/retry", {}),
                       lambda: call("POST", "/runs/failed-1/retry", {}))
    assert sorted(code for code, _ in results) == [202, 409]
    assert "already being retried" in next(d["error"] for code, d in results if code == 409)
    finished(next(d["run_id"] for code, d in results if code == 202))


def test_two_resumes_at_once_start_one_run(tmp_path, monkeypatch, call):
    slow_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("done-1", agent="demo", harness="tau", session_id="done-1", mode="run",
               prompt="Write a post.")
    runs.end("done-1", 0)
    results = parallel(lambda: call("POST", "/runs/done-1/resume", {"message": "more"}),
                       lambda: call("POST", "/runs/done-1/resume", {"message": "more"}))
    assert sorted(code for code, _ in results) == [202, 409]
    finished(next(d["run_id"] for code, d in results if code == 202))


def dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def test_a_run_whose_process_died_is_lost_not_running(tmp_path, monkeypatch, call, capsys):
    fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("gone-1", agent="demo", harness="tau", session_id="gone-1", mode="run",
               job="dream", prompt="Dream.", pid=dead_pid())
    assert runs.history()[-1]["pid"] != os.getpid()
    code, detail = call("GET", "/runs/gone-1")
    assert detail["status"] == "lost"
    assert call("GET", "/agents/demo")[1]["health"] != "running"
    assert cli.main(["runs"]) == 0 and "lost" in capsys.readouterr().out
    # Nothing is busy: run now, retry and resume all work.
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 202
    finished(data["run_id"])
    code, data = call("POST", "/runs/gone-1/resume", {"message": "carry on"})
    assert code == 202
    finished(data["run_id"])
    # Runs record the pid of the process that will record their end.
    assert runs.history()[-1]["pid"] not in (None, os.getpid())
    # A live one (this test's process) is still running.
    runs.start("live-1", agent="demo", harness="tau", session_id="live-1", mode="run",
               job="weekly", prompt="x")
    assert call("GET", "/runs/live-1")[1]["status"] == "running"


def test_a_reused_pid_is_not_the_run(tmp_path, monkeypatch, call):
    """After a crash or a restart another process may have the run's pid: its start time
    tells them apart, so the conversation and the job aren't blocked for 12 hours."""
    fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("live-1", agent="demo", harness="tau", session_id="live-1", mode="resume",
               prompt="x")  # this process: alive, with its own start time
    assert runs.history()[-1]["pid_start"] == runs.process_start(os.getpid())
    assert call("GET", "/runs/live-1")[1]["status"] == "running"
    # The same pid, but a process that started at another time: the run's process is gone.
    runs.start("old-1", agent="demo", harness="tau", session_id="old-1", mode="resume",
               job="dream", prompt="x", pid=os.getpid(), pid_start="Mon Jan  1 00:00:00 2001")
    assert call("GET", "/runs/old-1")[1]["status"] == "lost"
    with pytest.raises(server.HTTPError):  # but live-1 still blocks its own session
        server.open_chat(server.Chats(), "demo", {"session_id": "live-1"})
    code, data = call("POST", "/runs/old-1/resume", {"message": "carry on"})
    assert code == 202
    finished(data["run_id"])
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 202
    finished(data["run_id"])
    # Recorded before tlon kept start times: any process with the pid counts, as before.
    runs.start("older-1", agent="demo", harness="tau", session_id="older-1", mode="run",
               prompt="x", pid=os.getpid())
    assert call("GET", "/runs/older-1")[1]["status"] == "running"


def test_a_pid_that_isnt_ours_is_checked_by_its_start_time():
    """`kill(pid, 0)` says EPERM for another user's process (pid 1, launchd): it exists, so
    only its start time can say it isn't the run's."""
    with pytest.raises(PermissionError):
        os.kill(1, 0)
    started = runs.process_start(1)
    assert started
    assert runs.alive(1) is True
    assert runs.alive(1, started) is True
    assert runs.alive(1, "Mon Jan  1 00:00:00 2001") is False
    assert runs.alive(dead_pid(), started) is False


def test_a_run_that_doesnt_record_in_time_is_stopped(tmp_path, monkeypatch):
    agent(tmp_path)
    pid_file = tmp_path / "pid"
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake))
    with pytest.raises(server.AgentError, match="didn't start within .*stopped") as caught:
        server.start_run("demo", ["run", "demo", "--job", "dream"], timeout=1)
    assert "see ~/.tlon/logs/demo/" in str(caught.value) and str(tmp_path) not in str(
        caught.value)
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError("the run's process is still alive")


def test_paused_skip_lines_are_bookkeeping():
    detail = {"agent": "demo", "transcript": [], "exit_code": 1,
              "stderr": "demo: dream is paused, so this scheduled run was skipped; "
                        "`tlon unpause demo dream` resumes it"}
    assert server._error_line(detail) == "exit 1"


OLD_PLIST = {"Label": "com.alejandro.tlon.demo.dream",
             "ProgramArguments": ["/x/tlon", "run", "demo", "--job", "dream", "-p", "Dream."]}


def test_pausing_a_job_installed_before_pausing_warns(tmp_path, isolated, call, capsys):
    agent(tmp_path)
    plist = launchd.plist_path("demo", "dream")
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(OLD_PLIST))

    code, data = call("POST", "/agents/demo/jobs/dream/pause", {})
    assert code == 200 and data["paused"] is True
    assert "installed before pausing existed" in data["warning"]
    assert "tlon schedule" in data["warning"]
    code, data = call("POST", "/agents/demo/pause", {})
    assert data["paused"] is True and data["warning"].startswith("dream was installed")
    assert "warning" not in call("POST", "/agents/demo/resume", {})[1]
    assert cli.main(["pause", "demo", "dream"]) == 0
    assert "warning: dream was installed before pausing existed" in capsys.readouterr().err
    assert isolated == []  # launchd untouched

    assert cli.main(["schedule"]) == 0  # now it passes --scheduled
    assert "warning" not in call("POST", "/agents/demo/jobs/dream/pause", {})[1]
    assert jobs.pause_warning(registry.get("demo"), ["dream", "weekly"]) is None


def test_edits_at_once_are_all_kept(tmp_path):
    demo = agent(tmp_path)
    results = parallel(
        lambda: jobs.edit(demo, "dream", {"schedule": "weekdays 08:30"}),
        lambda: jobs.edit(demo, "dream", {"prompt": "Dream less."}),
        lambda: jobs.edit(demo, "dream", {"retries": 3}),
        lambda: jobs.edit(demo, "weekly", {"retries": 2}),
    )
    assert all(r["changed"] for r in results)
    jobs_now = registry.get("demo").jobs
    assert (jobs_now["dream"]["schedule"], jobs_now["dream"]["prompt"],
            jobs_now["dream"]["retries"], jobs_now["weekly"]["retries"]) == (
        "weekdays 08:30", "Dream less.", 3, 2)
    assert not list((tmp_path / "a").glob(".agent.toml.*"))


# Errors name no absolute paths


def broken(tmp_path):
    """The demo agent with an agent.toml that doesn't load (its context file is gone)."""
    demo = agent(tmp_path)
    (demo.path / "MISSION.md").unlink()
    return demo


def no_paths(data: dict, tmp_path) -> str:
    error = data["error"]
    assert str(tmp_path) not in error and os.path.realpath(tmp_path) not in error, error
    return error


def test_a_run_that_cant_start_names_no_paths(tmp_path, monkeypatch):
    broken(tmp_path)
    with pytest.raises(server.AgentError, match="didn't start") as caught:
        server.start_run("demo", ["run", "demo", "-p", "-"], "x")
    assert "demo/agent.toml" in no_paths({"error": str(caught.value)}, tmp_path)

    # Commands and URLs in the CLI's words stay as they are; only folders are shortened.
    fake = tmp_path / "says"
    fake.write_text(f"#!/bin/sh\necho 'tlon: run /login first, see https://x.test/a/b "
                    f"or {tmp_path}/a/notes' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake))
    with pytest.raises(server.AgentError) as caught:
        server.start_run("demo", ["run", "demo", "-p", "-"], "x")
    assert str(caught.value) == ("the run didn't start: run /login first, see "
                                 "https://x.test/a/b or demo/notes")


def test_scrub_replaces_only_whole_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/Users/al")
    message = "/Users/al/x, /Users/alice/y, '/Users/al' and /Users/al: done; /Users/al"
    assert server.scrub(message, others=False) == \
        "~/x, /Users/alice/y, '~' and ~: done; ~"
    assert server.scrub("/Users/alice/y") == "…"


def test_raw_errors_shorten_the_home_folder(tmp_path, call):
    agent(tmp_path)
    home = os.environ["HOME"]
    code, data = call("GET", f"/agents/demo/raw?path={home}/x.txt")
    assert code == 403 and data["reason"] == "outside"
    assert home not in data["error"] and "'~/x.txt'" in data["error"]


def test_agent_errors_name_no_paths(tmp_path, call):
    broken(tmp_path)
    runs.start("failed-1", agent="demo", harness="tau", session_id="failed-1", mode="run",
               prompt="x")
    runs.end("failed-1", 1)
    for method, path, body in [
        ("GET", "/agents/demo/files?path=MISSION.md", None),
        ("POST", "/agents/demo/chats", {}),
        ("POST", "/agents/demo/chats", {"session_id": "failed-1"}),
        ("GET", "/agents/demo/context", None),
        ("PATCH", "/agents/demo/jobs/dream", {"retries": 2}),
        ("POST", "/runs/failed-1/retry", {}),
        ("POST", "/runs/failed-1/resume", {"message": "more"}),
        ("POST", "/agents/demo/jobs/dream/run", {}),
    ]:
        code, data = call(method, path, body)
        assert code in (400, 404), (path, code, data)
        assert "demo/agent.toml" in no_paths(data, tmp_path), (path, data)


def test_git_refusals_name_no_paths(tmp_path, call):
    demo = committed_agent(tmp_path)
    (demo.path / ".git" / "rebase-merge").mkdir()
    base = context._hash((demo.path / "MISSION.md").read_bytes())
    code, data = call("PUT", "/agents/demo/files?path=MISSION.md",
                      {"text": "new\n", "message": "m", "base": base})
    assert code == 409 and data["reason"] == "repo_busy"
    assert "in progress in demo" in no_paths(data, tmp_path)
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 2})
    assert code == 409 and data["reason"] == "repo_busy"
    assert "in progress in demo" in no_paths(data, tmp_path)
    sha = git(demo.path, "rev-parse", "HEAD").stdout.strip()
    code, data = call("POST", f"/agents/demo/commits/{sha}/revert", {})
    assert code == 400 and "first commit" in no_paths(data, tmp_path)


def test_message_attachments_outside_name_no_paths(tmp_path):
    demo = agent(tmp_path)
    (demo.path / "out").symlink_to(tmp_path)
    (tmp_path / "secret.txt").write_text("x")
    with pytest.raises(server.BadRequest) as caught:
        server._message_files(demo.path, ["out/secret.txt"])
    assert "./out/secret.txt isn't in" in no_paths({"error": str(caught.value)}, tmp_path)


# Job edits commit like the app's other edits


def test_edit_job_route_commits_as_yours_and_pushes_by_default(tmp_path, call):
    demo = committed_agent(tmp_path)
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(demo.path, "remote", "add", "origin", str(remote))
    git(demo.path, "push", "-q", "-u", "origin", "HEAD")

    # No `push` (what apps from before it send): pushed, as job edits always were.
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 2})
    assert code == 200 and data["committed"] and data["pushed"] is True
    assert data["push_error"] is None
    assert git(demo.path, "log", "-1", "--format=%s%n%b").stdout.split("\n")[:2] == [
        "demo: edit dream job (retries)", "Edited-in: tlon-app"]
    code, commits = call("GET", "/agents/demo/commits")
    assert commits["commits"][0]["by"] == "you"
    assert git(remote, "rev-parse", "HEAD").stdout == git(demo.path, "rev-parse", "HEAD").stdout

    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 3, "push": False})
    assert code == 200 and data["committed"] and data["pushed"] is False
    assert data["push_error"] is None
    assert git(remote, "rev-parse", "HEAD").stdout != git(demo.path, "rev-parse", "HEAD").stdout

    # Someone else pushed first: no pull, just `push_error`; the commit goes with a later push.
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    (other / "NOTE.md").write_text("hi")
    git(other, "add", "NOTE.md")
    git(other, "commit", "-q", "-m", "other: note")
    git(other, "push", "-q")
    head = git(demo.path, "rev-parse", "HEAD").stdout
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 2})
    assert code == 200 and data["committed"] and data["pushed"] is False
    assert data["push_error"] and git(demo.path, "rev-parse", "HEAD~1").stdout == head
    git(demo.path, "pull", "-q", "--rebase")
    git(demo.path, "push", "-q")

    git(demo.path, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 4, "push": True})
    assert code == 200 and data["committed"] and data["pushed"] is False
    assert data["push_error"] and str(tmp_path) not in data["push_error"]
    assert call("PATCH", "/agents/demo/jobs/dream", {"retries": 1, "push": "yes"})[0] == 400
    assert call("PATCH", "/agents/demo/jobs/dream", {"retries": 1, "push": None})[0] == 400
    assert registry.get("demo").jobs["dream"]["retries"] == 4


def test_edit_job_warning_names_no_paths(tmp_path, monkeypatch, call):
    demo = agent(tmp_path)

    def fail(agent, job):
        raise server.AgentError(f"launchctl couldn't load {demo.path}/x.plist: {tmp_path}/y")

    monkeypatch.setattr(jobs.scheduler.launchd, "reinstall", fail)
    code, data = call("PATCH", "/agents/demo/jobs/dream", {"retries": 2})
    assert code == 200 and data["changed"]
    assert data["warning"].startswith("launchctl couldn't load demo/x.plist")
    assert str(tmp_path) not in data["warning"]


# Starts don't wait on each other


def slow_start(tmp_path, monkeypatch, name: str, seconds: float) -> None:
    """`tlon` processes about agent `name` take `seconds` before they start (and record it)."""
    fake = tmp_path / "slow-python"
    fake.write_text(f'#!/bin/sh\ncase " $* " in *" {name} "*) sleep {seconds};; esac\n'
                    f'exec "{sys.executable}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake))


def test_starts_for_different_agents_dont_wait_for_each_other(tmp_path, monkeypatch, call):
    fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    registry.add(make_agent(tmp_path / "b", TOML.replace('name = "demo"', 'name = "other"')))
    slow_start(tmp_path, monkeypatch, "demo", 4)
    done = {}

    def start(name):
        code, data = call("POST", f"/agents/{name}/jobs/dream/run", {})
        done[name] = (time.monotonic(), code, data)

    slow = threading.Thread(target=start, args=("demo",))
    slow.start()
    time.sleep(0.5)  # demo's run is starting: the server waits for it to record its start
    began = time.monotonic()
    start("other")
    assert done["other"][1] == 202 and time.monotonic() - began < 3
    # Meanwhile the same job still can't start twice, nor be retried or resumed into.
    code, data = call("POST", "/agents/demo/jobs/dream/run", {})
    assert code == 409 and "already running" in data["error"]
    assert "demo" not in done
    slow.join()
    assert done["demo"][1] == 202 and done["other"][0] < done["demo"][0]
    for name in ("demo", "other"):
        assert finished(done[name][2]["run_id"])["exit_code"] == 0
    assert len([r for r in runs.history() if r.get("agent") == "demo"]) == 1


def test_a_resume_being_started_holds_its_session(tmp_path, monkeypatch, call):
    fake_tau(tmp_path / "bin", monkeypatch)
    agent(tmp_path)
    runs.start("done-1", agent="demo", harness="tau", session_id="done-1", mode="run",
               prompt="Write a post.")
    runs.end("done-1", 0)
    slow_start(tmp_path, monkeypatch, "done-1", 3)  # `tlon resume done-1 -p -`
    first = {}
    slow = threading.Thread(target=lambda: first.update(
        r=call("POST", "/runs/done-1/resume", {"message": "more"})))
    slow.start()
    time.sleep(0.5)
    code, data = call("POST", "/runs/done-1/resume", {"message": "more"})
    assert code == 409 and "busy with run" in data["error"]
    with pytest.raises(server.HTTPError) as caught:  # a chat can't open it either
        server.open_chat(server.Chats(), "demo", {"session_id": "done-1"})
    assert caught.value.code == 409 and caught.value.extra["reason"] == "running"
    slow.join()
    assert first["r"][0] == 202
    finished(first["r"][1]["run_id"])


def test_a_chat_being_opened_holds_its_session(tmp_path, monkeypatch, call):
    agent(tmp_path)
    runs.start("done-1", agent="demo", harness="tau", session_id="done-1", mode="run",
               prompt="Write a post.")
    runs.end("done-1", 0)
    monkeypatch.setitem(server._OPENING, "done-1", 1)
    code, data = call("POST", "/runs/done-1/resume", {"message": "more"})
    assert code == 409 and "open in a chat" in data["error"]
