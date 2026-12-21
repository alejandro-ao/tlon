import http.client
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tlon import AgentError, apps, manifest, registry, server

TOKEN = "secret-token"

# A tiny app server: says hello, records what it was started with, then serves "ok" on $PORT,
# unless its mode makes it crash, never listen, ignore SIGTERM or start a child.
APP = r'''
import http.server, json, os, signal, subprocess, sys, time

mode = sys.argv[1]
print(f"hello from {os.environ['TLON_AGENT']}", flush=True)
info = {"cwd": os.getcwd(), "pid": os.getpid(), "PORT": os.environ.get("PORT"),
        "HOST": os.environ.get("HOST"), "token": os.environ.get("TLON_SERVE_TOKEN")}
if mode == "crash":
    print("boom", flush=True)
    sys.exit(3)
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "family":
    info["child"] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"]).pid
with open(f"{mode}.json", "w") as out:
    json.dump(info, out)
if mode == "never":
    time.sleep(600)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


http.server.HTTPServer((os.environ["HOST"], int(os.environ["PORT"])), Handler).serve_forever()
'''

MODES = ("serve", "crash", "never", "stubborn", "family")


def command(mode: str) -> str:
    return f"{shlex.quote(sys.executable)} app.py {mode}"


def agent_toml(extra: str = "") -> str:
    servers = "".join(f"[apps.{mode}]\nserver = {json.dumps(command(mode))}\n" for mode in MODES)
    return ('name = "demo"\n'
            '[apps.report]\ntitle = "Monthly report"\ndescription = "November"\n'
            'page = "outputs/report.html"\ndata = ["finance"]\n'
            f"{servers}{extra}")


@pytest.fixture
def agent(tmp_path) -> Path:
    root = tmp_path / "a"
    root.mkdir()
    (root / "app.py").write_text(APP)
    (root / "agent.toml").write_text(agent_toml())
    registry.add(root, push=False)
    return root


@pytest.fixture
def servers():
    running = apps.Servers()
    yield running
    running.stop_all()


@pytest.fixture
def call(servers):
    """A server on a free port with its own app servers; sends JSON, returns (status, data)."""
    srv = server.make_server(0, TOKEN, app_servers=servers)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def request(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        headers = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}"}
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, f"/api/v1{path}", body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, (json.loads(raw) if raw else None)

    yield request
    srv.shutdown()
    srv.server_close()


def fetch(port: int) -> str:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/")
    return conn.getresponse().read().decode()


def gone(pid: int, timeout: float = 10) -> bool:
    """Whether no process has this pid any more (waiting up to `timeout`)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# Declaring apps


def load(tmp_path, apps_toml: str) -> manifest.Agent:
    root = tmp_path / "parse"
    root.mkdir(exist_ok=True)
    (root / "agent.toml").write_text(f'name = "demo"\n{apps_toml}')
    return manifest.load(root)


def test_declared_apps_load(tmp_path):
    agent = load(tmp_path, '[apps.dashboard]\nserver = "uv run dashboard/server.py"\n'
                           '[apps.report]\npage = "outputs/2026-11.html"\ndata = ["finance"]\n')
    assert agent.apps == {
        "dashboard": {"title": "dashboard", "description": "",
                      "server": "uv run dashboard/server.py", "data": []},
        "report": {"title": "report", "description": "", "page": "outputs/2026-11.html",
                   "data": ["finance"]},
    }
    assert load(tmp_path, "").apps == {}


@pytest.mark.parametrize("apps_toml, message", [
    ('apps = "x"\n', "`apps` must be a table"),
    ('[apps.Dash]\nserver = "x"\n', "invalid app"),
    ('[apps.dash]\nserver = "x"\nport = 8000\n', "unknown keys: port"),
    ('[apps.dash]\ntitle = "x"\n', "set either `page`"),
    ('[apps.dash]\nserver = "x"\npage = "x.html"\n', "set either `page`"),
    ('[apps.dash]\nserver = "  "\n', "`server` must be a non-empty string"),
    ('[apps.dash]\nserver = 3\n', "`server` must be a non-empty string"),
    ('[apps.dash]\nserver = "uv \'run"\n', "`server` isn't a command"),
    ('[apps.dash]\npage = "../other/x.html"\n', "`page` must be a file in the agent's folder"),
    ('[apps.dash]\npage = "/etc/hosts"\n', "`page` must be a file in the agent's folder"),
    ('[apps.dash]\npage = ".git/x.html"\n', "`page` must be a file in the agent's folder"),
    ('[apps.dash]\npage = "x.html"\ndata = "finance"\n', "`data` must be a list"),
    ('[apps.dash]\npage = "x.html"\ntitle = 3\n', "`title` must be a string"),
    ('[apps.dash]\npage = "x.html"\ndescription = 3\n', "`description` must be a string"),
])
def test_bad_apps_dont_load(tmp_path, apps_toml, message):
    with pytest.raises(AgentError, match="apps") as info:
        load(tmp_path, apps_toml)
    assert message in str(info.value)


def test_a_page_through_a_link_out_is_refused(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "report.html").write_text("<p>secret</p>")
    root = tmp_path / "parse"
    root.mkdir()
    (root / "outputs").symlink_to(outside)
    with pytest.raises(AgentError, match="`page` must be a file in the agent's folder"):
        load(tmp_path, '[apps.report]\npage = "outputs/report.html"\n')


def test_a_page_outside_is_a_400(tmp_path, agent, call):
    (agent / "agent.toml").write_text(agent_toml('[apps.out]\npage = "../x.html"\n'))
    code, data = call("GET", "/agents/demo/apps")
    assert code == 400 and "page" in data["error"] and str(tmp_path) not in data["error"]


# The API


def test_list_apps(tmp_path, agent, call):
    code, data = call("GET", "/agents/demo/apps")
    assert code == 200
    assert [a["id"] for a in data["apps"]] == ["report", *MODES]
    report, serve = data["apps"][:2]
    assert report == {"id": "report", "title": "Monthly report", "description": "November",
                      "kind": "page", "data": ["finance"], "page": "outputs/report.html",
                      "exists": False}
    assert serve == {"id": "serve", "title": "serve", "description": "", "kind": "server",
                     "data": [], "command": command("serve"), "status": "stopped", "port": None,
                     "started_at": None, "last_used": None, "exit_code": None}

    (agent / "outputs").mkdir()
    (agent / "outputs" / "report.html").write_text("<h1>November</h1>")
    code, report = call("GET", "/agents/demo/apps/report")
    assert code == 200 and report["exists"] is True and report["mtime"].endswith("+00:00")

    assert call("GET", "/agents/demo/apps/nope") == (
        404, {"error": "demo has no app 'nope'", "reason": "unknown_app"})
    assert call("GET", "/agents/nobody/apps")[0] == 404


def test_a_page_has_nothing_to_start(agent, call):
    for action in ("start", "stop", "touch"):
        code, data = call("POST", f"/agents/demo/apps/report/{action}")
        assert code == 400 and data["reason"] == "not_server"
    assert call("GET", "/agents/demo/apps/report/log")[1]["reason"] == "not_server"
    assert call("POST", "/agents/demo/apps/nope/start")[1]["reason"] == "unknown_app"


def test_start_touch_and_stop(agent, call, monkeypatch):
    monkeypatch.setenv("TLON_SERVE_TOKEN", "never-passed-on")
    code, data = call("POST", "/agents/demo/apps/serve/start")
    assert code == 200 and data["status"] == "running" and data["exit_code"] is None
    port = data["port"]
    assert fetch(port) == "ok"
    info = json.loads((agent / "serve.json").read_text())
    assert info == {"cwd": str(agent.resolve()), "pid": info["pid"], "PORT": str(port),
                    "HOST": "127.0.0.1", "token": None}

    # Starting it again only touches it.
    again = call("POST", "/agents/demo/apps/serve/start")[1]
    assert again["port"] == port and again["started_at"] == data["started_at"]
    assert call("POST", "/agents/demo/apps/serve/touch")[1]["status"] == "running"
    listed = call("GET", "/agents/demo/apps")[1]["apps"]
    assert next(a for a in listed if a["id"] == "serve")["status"] == "running"
    log = call("GET", "/agents/demo/apps/serve/log?lines=200")[1]
    assert log["status"] == "running" and "hello from demo" in log["lines"]
    assert log["lines"][0].startswith("tlon: starting ")
    assert call("GET", "/agents/demo/apps/serve/log?lines=0")[0] == 400

    code, data = call("POST", "/agents/demo/apps/serve/stop")
    assert code == 200 and data["status"] == "stopped" and data["port"] is None
    assert data["exit_code"] == -signal.SIGTERM and data["started_at"]
    assert gone(info["pid"])
    with pytest.raises(OSError):
        fetch(port)
    assert call("GET", "/agents/demo/apps/serve/log")[1]["lines"][-1] == "tlon: stopped"
    assert call("POST", "/agents/demo/apps/serve/touch")[1]["status"] == "stopped"

    # And it starts again, on a port of its own.
    assert call("POST", "/agents/demo/apps/serve/start")[1]["status"] == "running"


def test_a_crash_before_listening_fails(agent, call):
    code, data = call("POST", "/agents/demo/apps/crash/start")
    assert code == 200 and data["status"] == "failed" and data["exit_code"] == 3
    assert data["port"] is None
    assert data["last_lines"][-3:] == ["hello from demo", "boom",
                                      "tlon: exited with 3 before it was ready"]
    listed = call("GET", "/agents/demo/apps")[1]["apps"]
    assert next(a for a in listed if a["id"] == "crash")["status"] == "failed"


def test_a_missing_command_fails(agent, call):
    (agent / "agent.toml").write_text(agent_toml('[apps.ghost]\nserver = "no-such-tlon-app"\n'))
    data = call("POST", "/agents/demo/apps/ghost/start")[1]
    assert data["status"] == "failed" and data["exit_code"] == 127
    assert data["last_lines"][-1].startswith("tlon: couldn't start no-such-tlon-app")


def test_a_server_that_never_listens_is_stopped(agent, call, monkeypatch):
    monkeypatch.setattr(apps, "READY_TIMEOUT_S", 1)
    started = time.monotonic()
    data = call("POST", "/agents/demo/apps/never/start")[1]
    assert time.monotonic() - started < 10
    assert data["status"] == "failed" and data["exit_code"] == -signal.SIGTERM
    assert "not listening on port" in data["last_lines"][-1]
    assert gone(json.loads((agent / "never.json").read_text())["pid"])


def test_a_stubborn_server_is_killed(agent, servers, monkeypatch):
    monkeypatch.setattr(apps, "STOP_GRACE_S", 0.5)
    app = registry.get("demo")
    assert servers.start(app, "stubborn")["status"] == "running"
    data = servers.stop(app, "stubborn")
    assert data["status"] == "stopped" and data["exit_code"] == -signal.SIGKILL


def test_two_starts_at_once_start_one(agent, servers):
    app = registry.get("demo")
    found = []
    threads = [threading.Thread(target=lambda: found.append(servers.start(app, "serve")))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {d["status"] for d in found} == {"running"} and len({d["port"] for d in found}) == 1


def test_idle_servers_stop(agent, servers, monkeypatch):
    app = registry.get("demo")
    servers.start(app, "serve")
    now = time.time()
    monkeypatch.setattr(apps, "_clock", lambda: now + 300)
    servers.reap()
    servers.touch(app, "serve")  # the app shows it: 10 more minutes
    monkeypatch.setattr(apps, "_clock", lambda: now + 300 + apps.IDLE_STOP_S - 1)
    servers.reap()
    assert servers.item(app, "serve")["status"] == "running"
    monkeypatch.setattr(apps, "_clock", lambda: now + 300 + apps.IDLE_STOP_S)
    servers.reap()
    assert servers.item(app, "serve")["status"] == "stopped"
    assert "tlon: unused for 10 minutes: stopping it" in servers.log(app, "serve")["lines"]


def test_stop_all_stops_children_and_later_starts(agent, servers):
    app = registry.get("demo")
    servers.start(app, "serve")
    servers.start(app, "family")
    family = json.loads((agent / "family.json").read_text())
    servers.stop_all()
    assert gone(family["pid"]) and gone(family["child"])
    assert servers.item(app, "serve")["status"] == "stopped"
    with pytest.raises(apps.Refused) as info:
        servers.start(app, "serve")
    assert info.value.code == 503


def test_tlon_serve_stops_its_apps_when_it_exits(tmp_path, agent):
    proc = subprocess.Popen([sys.executable, "-m", "tlon.cli", "serve", "--port", "0"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "TLON_SERVE_TOKEN": TOKEN})
    try:
        url = json.loads(proc.stdout.readline())["url"]
        port = int(url.split(":")[2].split("/")[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        conn.request("POST", "/api/v1/agents/demo/apps/family/start", body=b"{}",
                     headers={"Authorization": f"Bearer {TOKEN}",
                              "Content-Type": "application/json"})
        data = json.loads(conn.getresponse().read())
        assert data["status"] == "running" and fetch(data["port"]) == "ok"
        family = json.loads((agent / "family.json").read_text())
        assert family["token"] is None
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
    assert proc.returncode == 0
    assert gone(family["pid"]) and gone(family["child"])
