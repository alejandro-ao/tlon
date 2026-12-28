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
import tomllib
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import (
    AgentError,
    create,
    harnesses,
    look,
    manifest,
    paths,
    registry,
    server,
    taumodels,
)

TOKEN = "secret-token"

# `tau --mode rpc`, faked like the real one: it makes a session (transcript, lock, index) in
# $TAU_HOME/sessions before answering. FAKE_TAU_WRITE makes it write to Tau's own files as
# well (a token refresh, a settings migration, trust, extension state). `tau providers`
# prints FAKE_TAU_TABLE.
FAKE_TAU = r'''
import json, os, sys, time, uuid
home = os.environ["TAU_HOME"]
log = sys.argv[0] + ".log"
with open(log, "a") as out:
    out.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "home": home,
                          "offline": os.environ.get("TAU_OFFLINE")}) + "\n")
if sys.argv[1:] == ["providers"]:
    if os.environ.get("FAKE_TAU_TABLE") is None:
        sys.exit(1)
    print(os.environ["FAKE_TAU_TABLE"])
    sys.exit(0)
with open(sys.argv[0] + ".times", "a") as out:
    out.write(f"start {time.time()}\n")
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
if os.environ.get("FAKE_TAU_WRITE"):
    tmp = os.path.join(home, ".credentials.json.tmp")
    open(tmp, "w").write('{"token": "rotated"}\n')
    os.replace(tmp, os.path.join(home, "credentials.json"))
    open(os.path.join(home, "providers.json"), "w").write("migrated\n")
    with open(os.path.join(home, "trust.json"), "a") as out:
        out.write("more\n")
    open(os.path.join(home, "new.json"), "w").write("{}")
    os.makedirs(os.path.join(home, "state", "extensions"), exist_ok=True)
    open(os.path.join(home, "state", "extensions", "x.json.lock"), "w").close()
    open(os.path.join(home, "logs", "agent-calls.jsonl"), "a").write("x\n")
time.sleep(float(os.environ.get("FAKE_TAU_DELAY") or 0))
with open(sys.argv[0] + ".times", "a") as out:
    out.write(f"end {time.time()}\n")
def model(provider, id_, name=None):
    return {"provider": provider, "id": id_, "name": name or id_.upper(), "api": "x"}
models = [{**model("openai-codex", "gpt-6.2-sol", "GPT 6.2 Sol"),
           "thinkingLevels": ["off", "low", "medium", "high"], "thinkingDefault": "medium"},
          {**model("openai-codex", "gpt-6.1"), "thinkingLevels": [], "thinkingDefault": None}]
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
    tau_home = tmp_path / "user" / ".tau"
    (tau_home / "sessions").mkdir(parents=True)
    (tau_home / "providers.json").write_text('{"default": "openai-codex"}\n')
    (tau_home / "credentials.json").write_text('{"token": "old"}\n')
    (tau_home / "trust.json").write_text("{}\n")
    (tau_home / "logs").mkdir()
    (tau_home / "extensions" / "mine").mkdir(parents=True)
    (tau_home / "extensions" / "mine" / "index.py").write_text("# an extension\n")
    monkeypatch.setenv("TAU_HOME", str(tau_home))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "tau"
    script.write_text(f"#!{sys.executable}\n{FAKE_TAU}")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    taumodels.clear()
    yield {"tau_home": tau_home, "log": bin_dir / "tau.log", "times": bin_dir / "tau.times"}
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
    assert data["providers"][0]["models"][:2] == [
        {"id": "gpt-6.2-sol", "name": "GPT 6.2 Sol",
         "thinking_levels": ["off", "low", "medium", "high"], "thinking_default": "medium"},
        {"id": "gpt-6.1", "name": "GPT-6.1", "thinking_levels": [], "thinking_default": None}]
    assert data["providers"][1]["models"][0] == {"id": "org/model-0", "name": "ORG/MODEL-0"}
    assert data["scoped"] == {"models": []}
    log = [json.loads(line) for line in env["log"].read_text().splitlines()]
    start = log[0]
    assert start["argv"] == ["--cwd", str(agent.resolve()), "--mode", "rpc"]
    assert Path(start["cwd"]).resolve() == agent.resolve()
    assert start["home"] != str(env["tau_home"])  # a temporary TAU_HOME
    assert start["offline"] == "1"  # no discovery, so no sign-in refresh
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


def tree(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() else None)
            for p in sorted(folder.rglob("*"))}


def test_models_never_write_the_real_tau_home(api, env, agent, monkeypatch):
    monkeypatch.setenv("FAKE_TAU_WRITE", "1")
    before = tree(env["tau_home"])
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200, data
    assert tree(env["tau_home"]) == before  # every file byte for byte, and no new entry
    scratch = Path(json.loads(env["log"].read_text().splitlines()[0])["home"])
    assert not scratch.exists()  # its copies (credentials too) are gone
    assert (env["tau_home"] / "extensions" / "mine" / "index.py").exists()  # links only


def test_models_remove_old_scratch_folders(api, env, agent, tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    keep = tmp_path / "outside" / "file.txt"
    keep.parent.mkdir()
    keep.write_text("not ours")
    old = tmp_path / "tmp" / "tlon-tau-old"
    (old / "tau").mkdir(parents=True)
    (old / "tau" / "credentials.json").write_text("{}")
    (old / "tau" / "extensions").symlink_to(keep.parent)
    fresh = tmp_path / "tmp" / "tlon-tau-fresh"
    fresh.mkdir()
    os.utime(old, (1, 1))
    assert api("GET", "/api/v1/tau/models?agent=demo")[0] == 200
    assert not old.exists() and fresh.exists()
    assert keep.read_text() == "not ours"


def test_models_ask_one_tau_at_a_time(api, env, agent, tmp_path, monkeypatch):
    registry.add(make_agent(tmp_path / "other", 'name = "other"\n'))
    monkeypatch.setenv("FAKE_TAU_DELAY", "0.5")
    results = []
    threads = [threading.Thread(target=lambda n=n: results.append(
        api("GET", f"/api/v1/tau/models?agent={n}"))) for n in ("demo", "other")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [code for code, _ in results] == [200, 200]
    marks = [line.split() for line in env["times"].read_text().splitlines()]
    assert [kind for kind, _ in marks] == ["start", "end", "start", "end"]  # not interleaved


TABLE = "\n".join([
    " \tanthropic\tanthropic\tclaude-x\tclaude-x,claude-y\tANTHROPIC_API_KEY\tmissing\turl\t60s",
    "*\topenai-codex\topenai-codex\tgpt-6.2-sol\tgpt-6.1,gpt-6.2-sol\tKEY\tstored:openai-codex"
    "\turl\t60s",
    " \tgroq\topenai-compatible\tq/a\tq/a,q/b\tGROQ_API_KEY\tenv:GROQ_API_KEY\turl\t60s",
])


def test_models_fall_back_to_tau_providers(api, env, agent, monkeypatch):
    monkeypatch.setenv("FAKE_TAU_FAIL", "1")
    monkeypatch.setenv("FAKE_TAU_TABLE", TABLE)
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200, data
    assert data == {
        "providers": [{"name": "openai-codex", "default": True,
                       "models": [{"id": "gpt-6.2-sol", "name": "gpt-6.2-sol"},
                                  {"id": "gpt-6.1", "name": "gpt-6.1"}]},
                      {"name": "groq", "default": False,
                       "models": [{"id": "q/a", "name": "q/a"}, {"id": "q/b", "name": "q/b"}]}],
        "default": {"provider": "openai-codex", "id": "gpt-6.2-sol"},
        "partial": True, "note": data["note"], "cached": False,
        "scoped": {"models": []}}
    assert "signed in" in data["note"]
    assert sessions(env["tau_home"]) == []
    starts = [json.loads(line) for line in env["log"].read_text().splitlines()]
    assert starts[-1]["argv"] == ["providers"] and starts[-1]["offline"] == "1"


def test_models_when_tau_s_default_provider_isn_t_signed_in(api, env, agent, monkeypatch):
    monkeypatch.setenv("FAKE_TAU_FAIL", "1")
    monkeypatch.setenv("FAKE_TAU_TABLE", TABLE.replace("stored:openai-codex", "missing"))
    code, data = api("GET", "/api/v1/tau/models?agent=demo")
    assert code == 200, data
    assert data["default"] is None and data["partial"] is True
    assert [p["name"] for p in data["providers"]] == ["groq"]
    monkeypatch.setenv("FAKE_TAU_TABLE", TABLE.replace("stored:openai-codex", "missing")
                       .replace("env:GROQ_API_KEY", "missing"))
    code, data = api("GET", "/api/v1/tau/models?agent=demo&refresh=1")
    assert (code, data["reason"]) == (502, "tau_failed")  # nothing signed in: the RPC's error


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
        "title": "demo",
        "description": "Demo agent", "model": "openai-codex/gpt-6.2-sol",
        "thinking": None,
        "context": ["MISSION.md", "USER.md", "MEMORY.md"],
        "context_files": [{"path": "MISSION.md", "link": False, "shared": False},
                          {"path": "USER.md", "link": True, "shared": True},
                          {"path": "MEMORY.md", "link": False, "shared": False}],
        "skills": {"path": ".agents/skills", "count": 1},
        "workspace_prompt": True, "workspace_prompt_text": data["workspace_prompt_text"],
        "subagents": None, "subagents_depth": None, "subagents_default": True, "look": None,
        "private": False,
        "ideas": True,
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


def test_scoped_models_are_one_list_for_every_agent(api, env, agent):
    # None yet.
    assert api("GET", "/api/v1/settings")[1]["scoped_models"] == []
    # config.toml's [defaults], committed.
    code, data = api("PUT", "/api/v1/settings",
                     {"scoped_models": ["openai-codex/gpt-6.2-sol", "huggingface/org/model-1",
                                        "openai-codex/gpt-6.2-sol"]})
    assert code == 200, data
    both = ["openai-codex/gpt-6.2-sol", "huggingface/org/model-1"]
    assert data["scoped_models"] == both  # listed once
    assert 'scoped_models = ["openai-codex/gpt-6.2-sol", "huggingface/org/model-1"]' in \
        paths.config_file().read_text()
    assert git(paths.home(), "log", "-1", "--format=%s") == "config: 2 scoped models"
    code, models = api("GET", "/api/v1/tau/models?agent=demo")
    assert models["scoped"] == {"models": both}
    code, models = api("GET", "/api/v1/tau/models")  # no agent: the same list
    assert models["scoped"] == {"models": both}

    # An agent can't have its own any more: settings refuse the field, loading says where to go.
    assert put(api, {"base": settings(api)["hash"], "scoped_models": both})[0] == 400
    (agent / "agent.toml").write_text('scoped_models = ["a/b"]\n' + TOML)
    with pytest.raises(AgentError, match="config.toml"):
        manifest.load(agent)
    (agent / "agent.toml").write_text(TOML)

    for bad in (["gpt-6.1"], ["a/b c"], "a/b", [1]):
        assert api("PUT", "/api/v1/settings", {"scoped_models": bad})[0] == 400, bad


def test_thinking_level_setting(api, env, agent):
    code, data = put(api, {"base": settings(api)["hash"], "thinking": "high"})
    assert code == 200 and data["changes"] == ["thinking"], data
    text = (agent / "agent.toml").read_text()
    assert 'context = ["MISSION.md", "USER.md", "MEMORY.md"]\nthinking = "high"\n' in text
    assert settings(api)["thinking"] == "high"
    loaded = manifest.load(agent)
    assert loaded.thinking == "high"
    cmd = harnesses.get("tau").chat(loaded, "s", [])
    assert cmd[cmd.index("--thinking") + 1] == "high"

    code, data = put(api, {"base": settings(api)["hash"], "thinking": None})
    assert code == 200 and data["changes"] == ["thinking"]
    assert (agent / "agent.toml").read_text() == TOML
    assert "--thinking" not in harnesses.get("tau").chat(manifest.load(agent), "s", [])

    for bad in ("loud", 3, ""):
        assert put(api, {"base": settings(api)["hash"], "thinking": bad})[0] == 400, bad
    (agent / "agent.toml").write_text('thinking = "loud"\n' + TOML)
    with pytest.raises(AgentError, match="thinking"):
        manifest.load(agent)
    (agent / "agent.toml").write_text(TOML)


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
        ({"context": ["MISSION.md", "GONE.md"]}, "context", "GONE.md doesn't exist",
         "GONE.md"),
        ({"context": ["../../USER.md"]}, "context",
         "../../USER.md is outside the agent's folder; link it into the folder instead",
         "../../USER.md"),
        ({"context": ["MISSION.md", "./MISSION.md"]}, "context", "./MISSION.md is listed twice",
         "./MISSION.md"),
        ({"model": ""}, "model", "the model can't be empty; pick one, or Tau's default", None),
        ({"model": "a b"}, "model", "a model is `provider/id`, without spaces", None),
    ]
    for fields, field, message, path in cases:
        for dry_run in (True, False):
            code, data = put(api, {"base": base, "dry_run": dry_run, **fields})
            expected = {"error": message, "reason": "invalid", "field": field}
            assert (code, data) == (400, {**expected, **({"path": path} if path else {})})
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
    code, data = put(api, {"base": settings(api, "pia")["hash"], "model": "a/b"}, "pia")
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


def test_save_without_an_upstream_skips_the_push(api, env, agent):
    code, data = put(api, {"base": settings(api)["hash"], "description": "x", "push": True})
    assert code == 200 and data["pushed"] is False and data["push_error"] is None


def test_push_failure_is_scrubbed(api, env, agent, tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(paths.home(), "remote", "add", "origin", str(remote))
    git(paths.home(), "push", "-q", "-u", "origin", "HEAD")
    git(paths.home(), "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    code, data = put(api, {"base": settings(api)["hash"], "description": "x", "push": True})
    assert code == 200 and data["committed"] is True and data["pushed"] is False
    assert data["push_error"] and str(tmp_path) not in data["push_error"]
    assert data["sha"] == git(paths.home(), "rev-parse", "HEAD")  # the commit is safe


def test_multi_line_values(api, env, agent):
    multi = TOML.replace('context = ["MISSION.md", "USER.md", "MEMORY.md"]',
                         'context = [\n  "MISSION.md",\n  "USER.md",\n] # the files')
    (agent / "agent.toml").write_text(multi)
    git(paths.home(), "commit", "-qam", "multi")
    code, data = put(api, {"base": settings(api)["hash"], "context": ["USER.md"]})
    assert code == 200, data
    assert 'context = ["USER.md"] # the files\n' in (agent / "agent.toml").read_text()

    inner = TOML.replace('context = ["MISSION.md", "USER.md", "MEMORY.md"]',
                         'context = [\n  "MISSION.md",  # first\n  "USER.md",\n]')
    (agent / "agent.toml").write_text(inner)
    git(paths.home(), "commit", "-qam", "inner")
    code, data = put(api, {"base": settings(api)["hash"], "context": ["USER.md"]})
    assert (code, data["reason"], data["field"]) == (400, "invalid", "context")
    assert "edit agent.toml by hand" in data["error"]
    assert (agent / "agent.toml").read_text() == inner
    code, data = put(api, {"base": settings(api)["hash"], "description": "fine"})
    assert code == 200, data  # other fields still save


@pytest.mark.parametrize("models", ['models = { tau = "p/m" }\n', 'models.tau = "p/m"\n'])
def test_inline_models_are_refused(api, env, tmp_path, models):
    folder = make_agent(tmp_path / "ext", 'name = "demo"\n' + models)
    registry.add(folder)
    before = (folder / "agent.toml").read_bytes()
    code, data = put(api, {"base": settings(api)["hash"], "model": "p/n"})
    assert (code, data["reason"], data["field"]) == (400, "invalid", "model")
    assert (folder / "agent.toml").read_bytes() == before


def test_crlf_endings_are_kept(api, env, tmp_path):
    folder = make_agent(tmp_path / "ext", 'name = "demo"\r\ndescription = "x"\r\n\r\n'
                                          '[jobs.a]\r\nschedule = "daily 07:00"\r\n'
                                          'prompt = "p"\r\n')
    registry.add(folder)
    code, data = put(api, {"base": settings(api)["hash"], "description": "y", "model": "p/m"})
    assert code == 200, data
    assert (folder / "agent.toml").read_bytes() == (
        b'name = "demo"\r\ndescription = "y"\r\n\r\n[models]\r\ntau = "p/m"\r\n\r\n'
        b'[jobs.a]\r\nschedule = "daily 07:00"\r\nprompt = "p"\r\n')


def test_symlinked_agent_toml_is_refused(api, env, tmp_path):
    folder = make_agent(tmp_path / "ext")
    real = tmp_path / "dotfiles.toml"
    (folder / "agent.toml").rename(real)
    (folder / "agent.toml").symlink_to(real)
    registry.add(folder)
    data = settings(api)
    assert data["editable"] is False and "symlink" in data["error"]
    code, data = put(api, {"base": data["hash"], "description": "y"})
    assert (code, data["reason"]) == (409, "symlink")
    assert (folder / "agent.toml").is_symlink() and "Demo agent" in real.read_text()


def test_untracked_agent_toml_is_written_not_committed(api, env, tmp_path):
    repo = tmp_path / "repo"
    folder = make_agent(repo / "demo")
    git(repo, "init", "-q")
    git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    registry.add(folder)
    code, data = put(api, {"base": settings(api)["hash"], "description": "y"})
    assert code == 200, data
    assert (data["sha"], data["committed"]) == (None, False)
    assert 'description = "y"' in (folder / "agent.toml").read_text()
    assert git(repo, "log", "--format=%s") == "init"


def test_missing_agent_toml(api, env, tmp_path):
    folder = make_agent(tmp_path / "ext")
    registry.add(folder)  # registered by path, so it stays known without its agent.toml
    (folder / "agent.toml").unlink()
    data = settings(api)
    assert data["editable"] is False and data["hash"] is None
    assert data["error"] == "no agent.toml in demo"
    code, data = put(api, {"base": "x", "description": "y"})
    assert (code, data["reason"], data["field"]) == (400, "invalid", None)


def test_links_and_paths_outside_by_their_real_place(api, env, agent, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "notes.md").write_text("n")
    (agent / "linked").symlink_to(outside)
    (agent / "own").mkdir()
    (agent / "own" / "a.md").write_text("a")
    base = settings(api)["hash"]
    code, data = put(api, {"base": base, "context": ["MISSION.md", "linked/notes.md"]})
    assert (code, data["field"], data["path"]) == (400, "context", "linked/notes.md")
    assert "outside the agent's folder" in data["error"]
    code, data = put(api, {"base": base, "context": ["USER.md", "own/a.md", "MISSION.md"]})
    assert code == 200, data  # USER.md: a link in the folder, like `tlon new` makes
    git(paths.home(), "add", "-A")
    git(paths.home(), "commit", "-qm", "links")
    (agent / "agent.toml").write_text((agent / "agent.toml").read_text().replace(
        '"MISSION.md"]', '"MISSION.md", "linked/notes.md"]'))
    git(paths.home(), "commit", "-qam", "by hand")
    data = settings(api)
    assert data["context_files"] == [
        {"path": "USER.md", "link": True, "shared": True},
        {"path": "own/a.md", "link": False, "shared": False},
        {"path": "MISSION.md", "link": False, "shared": False},
        {"path": "linked/notes.md", "link": True, "shared": True}]
    code, data = put(api, {"base": data["hash"],  # already listed: it may stay
                           "context": ["linked/notes.md", "MISSION.md"]})
    assert code == 200, data


def test_dry_runs_are_not_remembered_as_bases(api, env, agent):
    from tlon import settings as module

    base = settings(api)["hash"]
    code, dry = put(api, {"base": base, "description": "z", "dry_run": True})
    assert code == 200
    assert module._hash(dry["toml"].encode()) not in module._SEEN


def test_context_file_save_without_an_upstream_skips_the_push(api, env, agent):
    code, data = api("GET", "/api/v1/agents/demo/files?path=MISSION.md")
    assert code == 200
    code, data = api("PUT", "/api/v1/agents/demo/files?path=MISSION.md",
                     {"text": "new", "base": data["hash"], "message": "m", "push": True})
    assert code == 200 and data["commit"] and data["push_error"] is None


def test_job_edits_keep_crlf_endings():
    from tlon import jobs

    text = 'name = "a"\r\n\r\n[jobs.x]\r\nschedule = "daily 07:00"\r\nprompt = "p"\r\n'
    assert jobs.rewrite(text, "x", {"retries": 2}) == text + "retries = 2\r\n"


def test_tau_s_boxed_errors_read_as_one_line():
    from tlon.chat import _tidy

    err = ("Usage: tau [OPTIONS]\nTry 'tau --help' for help.\n"
           "╭─ Error ──────────────╮\n"
           "│ Invalid value: Missing provider API key. Set OPENAI_API_KEY or run /login │\n"
           "│ openai.                │\n"
           "╰──────────────────────╯\n")
    assert _tidy(err) == ("Invalid value: Missing provider API key. Set OPENAI_API_KEY or "
                          "run /login openai.")


def test_title(api, env, agent, tmp_path):
    """The name apps show: any one line, saved as `title` after `name`; the id and folder stay."""
    assert settings(api)["title"] == "demo"
    code, data = put(api, {"base": settings(api)["hash"], "title": "  Content Bot ✨ "})
    assert code == 200 and data["changes"] == ["title"], data
    text = (agent / "agent.toml").read_text()
    assert text.splitlines()[1:3] == ['name = "demo"', 'title = "Content Bot ✨"']
    assert git(paths.home(), "log", "-1", "--format=%s") == "demo: settings: title"
    assert settings(api)["title"] == "Content Bot ✨"
    assert api("GET", "/api/v1/agents/demo")[1]["title"] == "Content Bot ✨"
    assert [a["title"] for a in api("GET", "/api/v1/status")[1]["agents"]] == ["Content Bot ✨"]
    assert agent.name == "demo" and (paths.agents_dir() / "demo").is_dir()
    # PATCH does the same as PUT; the name itself, or blank, removes the line.
    code, data = api("PATCH", "/api/v1/agents/demo/settings",
                     {"base": settings(api)["hash"], "title": "demo"})
    assert code == 200 and data["changes"] == ["title"]
    assert "title" not in (agent / "agent.toml").read_text()
    code, data = put(api, {"base": settings(api)["hash"], "title": "a\nb"})
    assert (code, data["reason"], data["field"]) == (400, "invalid", "title")
    code, data = put(api, {"base": settings(api)["hash"], "title": 3})
    assert (code, data["reason"]) == (400, "bad_args")


def test_title_for_any_harness(api, env, tmp_path):
    pi = make_agent(tmp_path / "pi-agent", 'name = "pia"\nharness = "pi"\n')
    registry.add(pi)
    code, data = put(api, {"base": settings(api, "pia")["hash"], "title": "Pi helper"}, "pia")
    assert code == 200, data
    assert settings(api, "pia")["title"] == "Pi helper"


LOOK = {"color": "teal", "shape": "gem", "top": "beanie", "extra": "none"}
# What an app from before `shape` sends.
OLD_LOOK = {"color": "pink", "top": "bunny ears", "eyes": "wink", "mouth": "cat",
            "hands": "wave", "extra": "book"}


def test_look_is_added_changed_and_removed(api, env, agent):
    file = agent / "agent.toml"
    before = file.read_text()
    assert settings(api)["look"] is None
    base = settings(api)["hash"]
    code, data = put(api, {"base": base, "look": LOOK, "dry_run": True})
    assert code == 200 and data["changes"] == ["look"] and '+[look]\n+color = "teal"\n' \
        in data["diff"]
    assert file.read_text() == before
    code, data = put(api, {"base": base, "look": LOOK})
    assert code == 200 and data["changes"] == ["look"] and data["committed"], data
    assert git(paths.home(), "log", "-1", "--format=%s") == "demo: settings: look"
    assert settings(api)["look"] == LOOK
    shown = api("GET", "/api/v1/agents/demo")[1]
    assert (shown["look"], shown["look_saved"]) == (LOOK, True)
    # The same look: nothing to save.
    code, data = put(api, {"base": settings(api)["hash"], "look": LOOK})
    assert code == 200 and data["changes"] == [] and not data["committed"]
    # null, or no parts, takes the table out: the file is as it was.
    code, data = put(api, {"base": settings(api)["hash"], "look": None})
    assert code == 200 and data["changes"] == ["look"]
    assert file.read_text() == before
    assert api("GET", "/api/v1/agents/demo")[1]["look_saved"] is False
    assert put(api, {"base": settings(api)["hash"], "look": {}})[1]["changes"] == []


def test_look_keeps_comments_and_what_a_newer_app_wrote(api, env, tmp_path):
    folder = make_agent(tmp_path / "x", """\
name = "ext"
# how it looks
[look]
# picked together
color = "teal"  # my favourite
extra = "jet pack 2"

# every morning
[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream"
""")
    registry.add(folder)
    assert settings(api, "ext")["look"] == {"color": "teal", "extra": "jet pack 2"}
    code, data = put(api, {"base": settings(api, "ext")["hash"],
                           "look": {"color": "pink", "top": "cap"}}, "ext")
    assert code == 200, data
    assert (folder / "agent.toml").read_text() == """\
name = "ext"
# how it looks
[look]
# picked together
color = "pink"  # my favourite
top = "cap"

# every morning
[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream"
"""
    # A comment inside stays, and so does its (empty) table, which counts as no look.
    code, data = put(api, {"base": settings(api, "ext")["hash"], "look": None}, "ext")
    assert code == 200, data
    assert "[look]\n# picked together\n\n# every" in (folder / "agent.toml").read_text()
    assert settings(api, "ext")["look"] is None


def test_a_look_from_an_older_app_keeps_the_saved_shape(api, env, agent):
    file = agent / "agent.toml"

    def save(value):
        code, data = put(api, {"base": settings(api)["hash"], "look": value})
        assert code == 200, data
        return data["changes"]

    assert save(OLD_LOOK) == ["look"]  # no shape saved: none written
    assert settings(api)["look"] == tomllib.loads(file.read_text())["look"] == OLD_LOOK
    shown = api("GET", "/api/v1/agents/demo")[1]["look"]
    assert shown == {**OLD_LOOK, "shape": look.generate("demo")["shape"]}
    save(LOOK)
    assert save(OLD_LOOK) == ["look"]
    assert manifest.load(agent).look == {**OLD_LOOK, "shape": "gem"}
    assert save(OLD_LOOK) == []  # nothing new, though it was sent without the shape
    assert save(None) == ["look"] and settings(api)["look"] is None  # the shape goes too


def test_a_look_from_a_newer_app_replaces_the_old_parts(api, env, tmp_path):
    folder = make_agent(tmp_path / "x", """\
name = "ext"  # mine

[look]
# picked together
color = "red"  # my favourite
top = "bow"
eyes = "wink"  # winks
mouth = "cat"
hands = "wave"
extra = "none"

# every morning
[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream"
""")
    registry.add(folder)
    assert settings(api, "ext")["look"]["top"] == "bow"  # as saved
    code, data = put(api, {"base": settings(api, "ext")["hash"], "look": LOOK}, "ext")
    assert code == 200, data
    assert (folder / "agent.toml").read_text() == """\
name = "ext"  # mine

[look]
# picked together
color = "teal"  # my favourite
top = "beanie"
extra = "none"
shape = "gem"

# every morning
[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream"
"""


def test_look_for_any_harness_and_refusals(api, env, tmp_path):
    pi = make_agent(tmp_path / "pi-agent", 'name = "pia"\nharness = "pi"\n')
    registry.add(pi)
    base = settings(api, "pia")["hash"]
    for value, reason in (("teal", "bad_args"), ({"hat": "cap"}, "invalid"),
                          ({"top": "CAP"}, "invalid"), ({"top": None}, "invalid")):
        code, data = put(api, {"base": base, "look": value}, "pia")
        assert (code, data["reason"]) == (400, reason), data
        assert reason == "bad_args" or data["field"] == "look"
    code, data = put(api, {"base": base, "look": LOOK}, "pia")
    assert code == 200, data
    assert manifest.load(pi).look == LOOK
    inline = make_agent(tmp_path / "in", 'name = "inl"\nlook = { color = "teal" }\n')
    registry.add(inline)
    code, data = put(api, {"base": settings(api, "inl")["hash"], "look": LOOK}, "inl")
    assert (code, data["field"]) == (400, "look") and "by hand" in data["error"]


def test_look_conflicts(api, env, agent):
    file, base = agent / "agent.toml", settings(api)["hash"]
    assert put(api, {"base": base, "description": "Changed"})[0] == 200
    code, data = put(api, {"base": base, "look": LOOK})
    assert (code, data["reason"], data["overlap"]) == (409, "changed", False)
    assert put(api, {"base": settings(api)["hash"], "look": LOOK})[0] == 200
    code, data = put(api, {"base": base, "look": {**LOOK, "shape": "egg"}})
    assert (code, data["reason"], data["overlap"]) == (409, "changed", True)
    assert manifest.load(agent, text=file.read_text()).look == LOOK
