"""Agent settings (`/agents/<name>/settings`) and Tau's models (`/tau/models`), through the
API. A fake `tau` on PATH plays Tau's RPC; HOME, TAU_HOME and TLON_HOME are temporary."""

import hashlib
import http.client
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import create, paths, registry, server, taumodels

TOKEN = "secret-token"

# `tau --mode rpc`, faked like the real one: it makes a session (transcript, lock, index) in
# $TAU_HOME/sessions before answering, and may rotate credentials.json as a token refresh.
FAKE_TAU = r'''
import json, os, sys, time, uuid
home = os.environ["TAU_HOME"]
log = sys.argv[0] + ".log"
with open(log, "a") as out:
    out.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "home": home}) + "\n")
if os.environ.get("FAKE_TAU_FAIL"):
    sys.stderr.write("Traceback (most recent call last):\n  boom\n")
    sys.stderr.write(f"Error: no key in {home}/providers.json\n")
    sys.exit(1)
sid = uuid.uuid4().hex
folder = os.path.join(home, "sessions", "proj-abc123")
os.makedirs(folder, exist_ok=True)
open(os.path.join(folder, sid + ".jsonl"), "x").close()
open(os.path.join(folder, "." + sid + ".jsonl.lock"), "w").close()
with open(os.path.join(folder, "index.jsonl"), "a") as out:
    out.write(json.dumps({"id": sid}) + "\n")
if os.environ.get("FAKE_TAU_ROTATE"):
    tmp = os.path.join(home, ".credentials.json.tmp")
    open(tmp, "w").write('{"token": "rotated"}\n')
    os.replace(tmp, os.path.join(home, "credentials.json"))
time.sleep(float(os.environ.get("FAKE_TAU_DELAY") or 0))
def model(provider, id_, name=None):
    return {"provider": provider, "id": id_, "name": name or id_.upper(), "api": "x"}
models = [model("openai-codex", "gpt-6.2-sol", "GPT 6.2 Sol"), model("openai-codex", "gpt-6.1")]
models += [model("huggingface", f"org/model-{i}") for i in range(30)]
models.append(model("openai-codex", "gpt-6.1"))  # listed twice: shown once
for line in sys.stdin:
    cmd = json.loads(line)
    with open(log, "a") as out:
        out.write(json.dumps({"command": cmd["type"]}) + "\n")
    if cmd["type"] == "get_state":
        data = {"model": model("openai-codex", "gpt-6.2-sol", "GPT 6.2 Sol"), "sessionId": sid}
    elif cmd["type"] == "get_available_models":
        data = {"models": models}
    else:
        print(json.dumps({"type": "response", "id": cmd.get("id"), "success": False,
                          "error": "unexpected"}), flush=True)
        continue
    print(json.dumps({"type": "response", "id": cmd["id"], "command": cmd["type"],
                      "success": True, "data": data}), flush=True)
'''


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    tau_home = tmp_path / "user" / ".tau"
    (tau_home / "sessions").mkdir(parents=True)
    (tau_home / "providers.json").write_text('{"default": "openai-codex"}\n')
    (tau_home / "credentials.json").write_text('{"token": "old"}\n')
    monkeypatch.setenv("TAU_HOME", str(tau_home))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "tau"
    script.write_text(f"#!{sys.executable}\n{FAKE_TAU}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    taumodels.clear()
    yield {"tau_home": tau_home, "log": bin_dir / "tau.log"}
    taumodels.clear()


@pytest.fixture
def api(env):
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        headers = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        return res.status, json.loads(raw) if raw else None

    yield call
    srv.shutdown()
    srv.server_close()


TOML = """\
# content-bot's manifest
name = "demo"
description = "Demo agent"  # shown in the app
harness = "tau"
context = ["MISSION.md", "USER.md", "MEMORY.md"]
skills = ".agents/skills"

[models]
tau = "openai-codex/gpt-6.2-sol"  # the default

# Jobs
[jobs.dream]
schedule = "daily 07:00"
prompt = \"\"\"
Dream.
\"\"\"
retries = 2
"""


@pytest.fixture
def agent(env):
    """A home agent (in the tlon home's git repository) with comments and a job."""
    made, _ = create.create("demo", description="Demo agent")
    (made.path / "agent.toml").write_text(TOML)
    git(paths.home(), "add", "-A")
    git(paths.home(), "commit", "-q", "-m", "demo: manifest")
    return made.path


def settings(api, name="demo"):
    code, data = api("GET", f"/api/v1/agents/{name}/settings")
    assert code == 200, data
    return data


def put(api, body, name="demo"):
    return api("PUT", f"/api/v1/agents/{name}/settings", body)


def sessions(tau_home: Path) -> list[str]:
    return sorted(str(p.relative_to(tau_home)) for p in (tau_home / "sessions").rglob("*"))


# /tau/models


def test_models_grouped_cached_and_no_session_left(api, env, agent):
    providers = (env["tau_home"] / "providers.json").read_bytes()
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200, data
    assert data["default"] == {"provider": "openai-codex", "id": "gpt-6.2-sol"}
    assert data["cached"] is False
    assert [(p["name"], p["default"], len(p["models"])) for p in data["providers"]] == \
        [("openai-codex", True, 2), ("huggingface", False, 30)]
    assert data["providers"][0]["models"][0] == {"id": "gpt-6.2-sol", "name": "GPT 6.2 Sol"}
    log = [json.loads(line) for line in env["log"].read_text().splitlines()]
    start = log[0]
    assert start["argv"] == ["--cwd", str(agent.resolve()), "--mode", "rpc"]
    assert Path(start["cwd"]).resolve() == agent.resolve()
    assert start["home"] != str(env["tau_home"])  # a temporary TAU_HOME
    assert [e["command"] for e in log[1:]] == ["get_state", "get_available_models"]
    assert sessions(env["tau_home"]) == []  # no transcript, lock or index left behind
    assert not Path(start["home"]).exists()
    assert (env["tau_home"] / "providers.json").read_bytes() == providers
    assert (env["tau_home"] / "credentials.json").read_text() == '{"token": "old"}\n'

    code, again = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200 and again["cached"] is True
    assert {k: v for k, v in again.items() if k != "cached"} == \
        {k: v for k, v in data.items() if k != "cached"}
    assert len(env["log"].read_text().splitlines()) == 3  # Tau wasn't asked again
    code, fresh = api("GET", "/api/v1/tau/models?agent=demo&refresh=1")
    assert code == 200 and fresh["cached"] is False
    assert len(env["log"].read_text().splitlines()) == 6

    code, home = api("GET", "/api/v1/tau/models")  # no agent: Tau in the tlon home
    assert code == 200 and home["cached"] is False
    last = [json.loads(line) for line in env["log"].read_text().splitlines()][-3]
    assert Path(last["cwd"]).resolve() == paths.home().resolve()


def test_models_keep_what_tau_writes_outside_sessions(api, env, agent, monkeypatch):
    monkeypatch.setenv("FAKE_TAU_ROTATE", "1")
    code, _ = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200
    creds = env["tau_home"] / "credentials.json"
    assert creds.read_text() == '{"token": "rotated"}\n' and not creds.is_symlink()
    assert sessions(env["tau_home"]) == []
    assert not [p for p in env["tau_home"].iterdir() if p.name.startswith(".")]


def test_models_requests_at_once_share_one_tau(api, env, agent, monkeypatch):
    monkeypatch.setenv("FAKE_TAU_DELAY", "1")
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        api("GET", "/api/v1/tau/models?agent=demo&refresh=1"))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [code for code, _ in results] == [200, 200, 200]
    starts = [line for line in env["log"].read_text().splitlines() if '"argv"' in line]
    assert len(starts) == 1


def test_models_errors(api, env, agent, monkeypatch, tmp_path):
    assert api("GET", "/api/v1/tau/models?agent=nope") == \
        (404, {"error": "unknown agent 'nope'", "reason": "unknown_agent"})
    pi = make_agent(tmp_path / "pi-agent", 'name = "pia"\nharness = "pi"\n')
    registry.add(pi)
    code, data = api("GET", "/api/v1/tau/models?agent=pia")
    assert code == 400 and data["reason"] == "not_tau"

    monkeypatch.setenv("FAKE_TAU_FAIL", "1")
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 502 and data["reason"] == "tau_failed"
    assert data["error"].startswith("tau stopped before it answered: Error: no key in")
    assert "~/.tau/providers.json" in data["stderr"]
    assert str(tmp_path) not in json.dumps(data)
    assert sessions(env["tau_home"]) == []

    monkeypatch.delenv("FAKE_TAU_FAIL")
    monkeypatch.setenv("FAKE_TAU_DELAY", "5")
    monkeypatch.setattr(taumodels, "TIMEOUT", 0.5)
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert (code, data["reason"]) == (502, "tau_failed")
    assert data["error"] == "tau didn't answer in 0.5s"
    assert sessions(env["tau_home"]) == []

    monkeypatch.setenv("PATH", "/nonexistent")
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert (code, data["error"]) == (502, "tau not found on PATH")


# GET /agents/<name>/settings


def test_read_settings(api, env, agent):
    data = settings(api)
    toml = (agent / "agent.toml").read_text()
    assert data == {
        "hash": data["hash"], "name": "demo", "harness": "tau", "editable": True,
        "description": "Demo agent", "model": "openai-codex/gpt-6.2-sol",
        "context": ["MISSION.md", "USER.md", "MEMORY.md"],
        "context_files": [{"path": "MISSION.md", "link": False, "shared": False},
                          {"path": "USER.md", "link": True, "shared": True},
                          {"path": "MEMORY.md", "link": False, "shared": False}],
        "skills": {"path": ".agents/skills", "count": 1},
        "workspace_prompt": True, "workspace_prompt_text": data["workspace_prompt_text"],
        "folder": data["folder"], "in_home": True,
        "git": True, "toml": toml}
    assert data["hash"] == hashlib.sha256(toml.encode()).hexdigest()
    assert "outputs/" in data["workspace_prompt_text"]
    assert data["folder"] == str(agent.resolve())  # TLON_HOME isn't under HOME here


def test_read_settings_shows_home_folder_and_problems(api, env, agent, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert settings(api)["folder"] == "~/home/agents/demo"
    (agent / "agent.toml").write_text(TOML.replace('"MEMORY.md"]', '"GONE.md"]'))
    data = settings(api)
    assert data["editable"] is False
    assert data["error"] == "demo/agent.toml: context files not found: demo/GONE.md"
    pi = make_agent(tmp_path / "pi-agent", 'name = "pia"\nharness = "pi"\n')
    registry.add(pi)
    data = settings(api, "pia")
    assert data["editable"] is False and data["harness"] == "pi" and "error" not in data
    assert data["git"] is False and data["in_home"] is False and data["model"] is None
    assert api("GET", "/api/v1/agents/nope/settings")[1]["reason"] == "unknown_agent"


# PUT /agents/<name>/settings


def test_save_keeps_comments_jobs_and_order(api, env, agent):
    base = settings(api)["hash"]
    (paths.home() / "loose.txt").write_text("someone else's work")
    code, data = put(api, {"base": base, "description": "Posts things",
                           "model": "huggingface/org/model-3",
                           "context": ["MEMORY.md", "MISSION.md"], "workspace_prompt": False})
    assert code == 200, data
    assert data["changes"] == ["description", "model", "context", "workspace_prompt"]
    text = (agent / "agent.toml").read_text()
    assert text == TOML.replace('"Demo agent"', '"Posts things"').replace(
        '["MISSION.md", "USER.md", "MEMORY.md"]',
        '["MEMORY.md", "MISSION.md"]').replace(
        'skills = ".agents/skills"\n', 'skills = ".agents/skills"\nworkspace_prompt = false\n'
    ).replace('"openai-codex/gpt-6.2-sol"', '"huggingface/org/model-3"')
    assert data["hash"] == settings(api)["hash"]
    assert data["sha"] == git(paths.home(), "rev-parse", "HEAD")
    assert data["short"] == git(paths.home(), "rev-parse", "--short", "HEAD")
    assert data["pushed"] is False and data["push_error"] is None
    assert git(paths.home(), "log", "-1", "--format=%s") == \
        "demo: settings: description, model, context, workspace_prompt"
    assert git(paths.home(), "log", "-1", "--format=%b").strip() == "Edited-in: tlon-app"
    assert git(paths.home(), "show", "--name-only", "--format=", "HEAD") == \
        "agents/demo/agent.toml"
    assert "?? loose.txt" in git(paths.home(), "status", "--porcelain")
    assert git(paths.home(), "status", "--porcelain", "--", "agents/demo") == ""


def test_save_each_field_and_defaults(api, env, agent):
    def save(**fields):
        code, data = put(api, {"base": settings(api)["hash"], **fields})
        assert code == 200, data
        return data, (agent / "agent.toml").read_text()

    data, text = save(workspace_prompt=False)
    assert data["changes"] == ["workspace_prompt"] and "workspace_prompt = false\n" in text
    data, text = save(workspace_prompt=True)  # back to the default: the line goes
    assert text == TOML
    data, text = save(model=None)  # Tau's default: [models] tau goes, and its empty table
    assert "[models]" not in text and "tau =" not in text
    assert "\n\n\n" not in text and "# Jobs\n[jobs.dream]" in text
    data, text = save(model="openai-codex/gpt-6.1")  # a new table, before the jobs
    assert '[models]\ntau = "openai-codex/gpt-6.1"\n\n# Jobs\n[jobs.dream]' in text
    data, text = save(description='Says "hi"')
    assert 'description = "Says \\"hi\\""  # shown in the app\n' in text
    assert settings(api)["description"] == 'Says "hi"'
    data, _ = save(description='Says "hi"')  # the same: nothing to commit
    assert data["changes"] == [] and data["sha"] is None
    assert git(paths.home(), "log", "-1", "--format=%s") == "demo: settings: description"


def test_save_adds_missing_keys_in_their_place(api, env, tmp_path):
    folder = make_agent(tmp_path / "ext", 'name = "demo"\n\n[jobs.a]\nschedule = "daily 07:00"'
                                          '\nprompt = "x"\n')
    registry.add(folder)
    code, data = put(api, {"base": settings(api)["hash"], "description": "D",
                           "context": ["MISSION.md"], "model": "p/m",
                           "workspace_prompt": False})
    assert code == 200, data
    assert (folder / "agent.toml").read_text() == (
        'name = "demo"\ndescription = "D"\ncontext = ["MISSION.md"]\n'
        'workspace_prompt = false\n\n[models]\ntau = "p/m"\n\n'
        '[jobs.a]\nschedule = "daily 07:00"\nprompt = "x"\n')
    assert data["sha"] is None and data["short"] is None  # outside git: written, no commit
    code, data = put(api, {"base": data["hash"], "model": None})
    assert code == 200
    assert "[models]" not in (folder / "agent.toml").read_text()


def test_validation_writes_nothing(api, env, agent):
    base = settings(api)["hash"]
    before = (agent / "agent.toml").read_bytes()
    head = git(paths.home(), "rev-parse", "HEAD")
    cases = [
        ({"context": ["MISSION.md", "GONE.md"]}, "context", "GONE.md doesn't exist"),
        ({"context": ["../../USER.md"]}, "context",
         "../../USER.md is outside the agent's folder; link it into the folder instead"),
        ({"context": ["MISSION.md", "./MISSION.md"]}, "context", "./MISSION.md is listed twice"),
        ({"model": ""}, "model", "the model can't be empty; pick one, or Tau's default"),
        ({"model": "a b"}, "model", "a model is `provider/id`, without spaces"),
    ]
    for fields, field, message in cases:
        for dry_run in (True, False):
            code, data = put(api, {"base": base, "dry_run": dry_run, **fields})
            assert (code, data) == (400, {"error": message, "reason": "invalid",
                                          "field": field}), fields
    for body in ({"base": base, "model": 3}, {"base": base, "context": "MISSION.md"},
                 {"base": base, "workspace_prompt": "no"}, {"base": base, "name": "x"},
                 {"description": "x"}, {"base": base, "push": "yes"}):
        code, data = put(api, body)
        assert code == 400 and data["reason"] == "bad_args", body
    assert (agent / "agent.toml").read_bytes() == before
    assert git(paths.home(), "rev-parse", "HEAD") == head


def test_loading_error_names_the_field(api, env, agent):
    # A context entry that is a folder passes the path checks only by being listed already.
    (agent / "agent.toml").write_text(TOML.replace('"MEMORY.md"]', '"MEMORY.md", "~/x.md"]'))
    git(paths.home(), "commit", "-qam", "x")
    Path(os.environ["HOME"], "x.md").parent.mkdir(parents=True, exist_ok=True)
    Path(os.environ["HOME"], "x.md").write_text("x")
    base = settings(api)["hash"]
    Path(os.environ["HOME"], "x.md").unlink()
    code, data = put(api, {"base": base, "context": ["~/x.md", "MISSION.md"]})
    assert (code, data["field"], data["error"]) == (400, "context", "~/x.md doesn't exist")
    code, data = put(api, {"base": base, "description": "y"})  # broken elsewhere
    assert code == 400 and data["field"] is None
    assert "context files not found" in data["error"]


def test_dry_run(api, env, agent):
    base = settings(api)["hash"]
    code, data = put(api, {"base": base, "model": "openai-codex/gpt-6.1", "dry_run": True})
    assert code == 200, data
    assert set(data) == {"toml", "diff", "changes"} and data["changes"] == ["model"]
    assert data["diff"].startswith("--- a/agent.toml\n+++ b/agent.toml\n@@")
    assert '-tau = "openai-codex/gpt-6.2-sol"  # the default\n' in data["diff"]
    assert '+tau = "openai-codex/gpt-6.1"  # the default\n' in data["diff"]
    assert 'tau = "openai-codex/gpt-6.1"' in data["toml"]
    assert (agent / "agent.toml").read_text() == TOML
    code, data = put(api, {"base": base, "model": "openai-codex/gpt-6.2-sol", "dry_run": True})
    assert data == {"toml": TOML, "diff": "", "changes": []}


def test_conflict_and_overlap(api, env, agent):
    base = settings(api)["hash"]
    (agent / "agent.toml").write_text(TOML.replace("Demo agent", "Theirs"))
    git(paths.home(), "commit", "-qam", "demo: new description")
    now = settings(api)["hash"]
    code, data = put(api, {"base": base, "description": "Mine"})
    assert code == 409
    assert data["reason"] == "changed" and data["hash"] == now and data["overlap"] is True
    assert data["theirs"]["subject"] == "demo: new description"
    assert data["theirs"]["by"] == "agent"
    assert data["theirs"]["short"] == git(paths.home(), "rev-parse", "--short", "HEAD")
    assert data["theirs"]["when"]
    code, data = put(api, {"base": base, "model": "p/m"})
    assert code == 409 and data["overlap"] is False
    code, data = put(api, {"base": now, "model": "p/m"})  # saved on top of theirs
    assert code == 200, data
    assert "Theirs" in (agent / "agent.toml").read_text()


def test_conflict_rebuilds_the_base_from_git(api, env, agent):
    from tlon import settings as module

    base = settings(api)["hash"]
    module._SEEN.clear()
    (agent / "agent.toml").write_text(TOML.replace("Demo agent", "Theirs"))
    code, data = put(api, {"base": base, "description": "Mine"})
    assert code == 409 and data["overlap"] is True
    assert data["theirs"] is None  # their change isn't committed
    code, data = put(api, {"base": base, "context": ["MISSION.md"]})
    assert code == 409 and data["overlap"] is False
    code, data = put(api, {"base": "0" * 64, "context": ["MISSION.md"]})
    assert code == 409 and data["overlap"] is True  # an unknown base: can't tell


def test_save_refusals(api, env, agent, tmp_path):
    pi = make_agent(tmp_path / "pi-agent", 'name = "pia"\nharness = "pi"\n')
    registry.add(pi)
    code, data = put(api, {"base": settings(api, "pia")["hash"], "description": "x"}, "pia")
    assert (code, data["reason"]) == (400, "not_tau")
    code, data = put(api, {"base": "x"}, "nope")
    assert (code, data["reason"]) == (404, "unknown_agent")
    (agent / "MEMORY.md").write_text("changed by the agent")
    git(paths.home(), "add", "agents/demo/MEMORY.md")
    with (agent / "agent.toml").open("a") as out:
        out.write("# a note\n")
    code, data = put(api, {"base": settings(api)["hash"], "description": "x"})
    assert (code, data["reason"]) == (409, "uncommitted")
    assert "M  agents/demo/MEMORY.md" in git(paths.home(), "status", "--porcelain")


def test_save_pushes(api, env, agent, tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(paths.home(), "remote", "add", "origin", str(remote))
    git(paths.home(), "push", "-q", "-u", "origin", "HEAD")
    code, data = put(api, {"base": settings(api)["hash"], "description": "x", "push": True})
    assert code == 200 and data["pushed"] is True and data["push_error"] is None
    assert git(remote, "rev-parse", "HEAD") == data["sha"]
