import json
import time
from pathlib import Path

import pytest

from tests.test_chat import api, fake_rpc_tau  # noqa: F401 (the `api` fixture)
from tests.test_cli import make_agent
from tlon import AgentError, context, harnesses, home, manifest, paths, registry, runs, subagents

AGENT = (
    'name = "demo"\n'
    'description = "Demo agent"\n'
    'context = ["MISSION.md"]\n'
    '\n'
    '[models]\n'
    'tau = "openai-codex/gpt-test"\n'
)


def _wait(check, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        found = check()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("timed out")


# Settings


def test_settings_come_from_the_agent_then_the_default(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a", AGENT))
    # Unset: on, and Tau always loads the extension, whatever ~/.tau/settings.json says.
    on = {"TAU_SUBAGENTS": "1", "TAU_SUBAGENTS_MAX_DEPTH": "1",
          "TAU_ENABLED_EXTENSIONS": "subagents"}
    assert subagents.environ(agent, "tau", {"PATH": "/bin"}) == {"PATH": "/bin", **on}
    assert subagents.default_enabled() is True
    # Names already listed stay; subagents isn't added twice.
    assert subagents.environ(agent, "tau", {"TAU_ENABLED_EXTENSIONS": "x"})[
        "TAU_ENABLED_EXTENSIONS"] == "x,subagents"
    assert subagents.environ(agent, "tau", {"TAU_ENABLED_EXTENSIONS": "subagents"})[
        "TAU_ENABLED_EXTENSIONS"] == "subagents"

    subagents.set_default(False)
    assert "subagents = false" in paths.config_file().read_text()
    assert subagents.environ(agent, "tau", {}) == \
        {"TAU_SUBAGENTS": "0", "TAU_SUBAGENTS_MAX_DEPTH": "1",
         "TAU_ENABLED_EXTENSIONS": "subagents"}
    assert subagents.environ(agent, "pi", {}) == {}
    subagents.set_default(True)
    assert paths.config_file().read_text().count("subagents =") == 1

    own = manifest.load(make_agent(
        tmp_path / "b", AGENT + "\n[subagents]\nenabled = false\nmax_depth = 2\n"))
    assert subagents.environ(own, "tau", {}) == {
        "TAU_SUBAGENTS": "0", "TAU_SUBAGENTS_MAX_DEPTH": "2",
        "TAU_ENABLED_EXTENSIONS": "subagents"}


def test_the_default_keeps_config_toml_as_written():
    file = paths.config_file()
    file.write_bytes(b'top = 1\r\n\r\n[defaults]  # mine\r\nmodel = "x"\r\n\r\n[agents]\r\n')
    with pytest.raises(context.Conflict, match="uncommitted"):  # someone's writing it
        subagents.set_default(False)
    home.commit("test", file.name)
    subagents.set_default(False)
    assert not home.git("status", "--porcelain", cwd=paths.home()).stdout  # committed
    text = file.read_bytes().decode()
    assert text == 'top = 1\r\n\r\n[defaults]  # mine\r\nmodel = "x"\r\nsubagents = false\r\n' \
        '\r\n[agents]\r\n'
    file.write_text('top = 1\n\n[agents]\n')
    home.commit("test", file.name)
    subagents.set_default(True)
    assert file.read_text() == 'top = 1\n\n[defaults]\nsubagents = true\n\n[agents]\n'
    file.write_text('[defaults\n')
    home.commit("test", file.name)
    with pytest.raises(context.Invalid):
        subagents.set_default(True)


@pytest.mark.parametrize("table", ["enabled = 1", "max_depth = 3", "max_depth = true",
                                   "colour = \"red\""])
def test_bad_subagent_settings_are_refused(tmp_path, table):
    with pytest.raises(AgentError, match="subagents"):
        manifest.load(make_agent(tmp_path / "a", AGENT + f"\n[subagents]\n{table}\n"))


def test_app_settings_route(api):  # noqa: F811
    harness = {"suggestions": True, "scoped_models": [], "harness": "tau",
               "harnesses": ["tau", "pi", "claude"]}
    assert api("GET", "/api/v1/settings") == \
        (200, {"subagents": True, "subagents_depth": 1, **harness})
    assert api("PUT", "/api/v1/settings", {"subagents": False}) == \
        (200, {"subagents": False, "subagents_depth": 1, **harness})
    assert subagents.default_enabled() is False
    assert api("PUT", "/api/v1/settings", {"subagents": "no"})[0] == 400
    assert api("PUT", "/api/v1/settings", {"other": 1})[0] == 400


def test_agent_settings_edit_the_subagents_table(tmp_path, api):  # noqa: F811
    folder = make_agent(tmp_path / "a", AGENT)
    registry.add(folder)
    code, data = api("GET", "/api/v1/agents/demo/settings")
    assert code == 200, data
    assert (data["subagents"], data["subagents_depth"], data["subagents_default"]) == \
        (None, None, True)

    code, saved = api("PUT", "/api/v1/agents/demo/settings",
                      {"base": data["hash"], "subagents": False, "subagents_depth": 2})
    assert code == 200, saved
    assert saved["changes"] == ["subagents", "subagents_depth"]
    toml = (folder / "agent.toml").read_text()
    assert "[subagents]\nenabled = false\nmax_depth = 2\n" in toml
    assert manifest.load(folder).subagents == {"enabled": False, "max_depth": 2}

    code, saved = api("PUT", "/api/v1/agents/demo/settings",
                      {"base": saved["hash"], "subagents": None, "subagents_depth": None})
    assert code == 200, saved
    assert "[subagents]" not in (folder / "agent.toml").read_text()

    data = api("GET", "/api/v1/agents/demo/settings")[1]
    assert api("PUT", "/api/v1/agents/demo/settings",
               {"base": data["hash"], "subagents_depth": 3})[0] == 400


# Events


def test_rpc_events_map_subagent_records():
    summary = {"id": "s1", "title": "T", "task": "do", "depth": 2, "parentId": "p",
               "background": False, "status": "done", "result": "ok", "createdAt": 0.0,
               "endedAt": 1.0, "turns": 3, "toolCalls": 2,
               "usage": {"input": 10, "output": 5, "cacheRead": 100, "cacheWrite": 0,
                         "cost": 0.01}}
    [event] = harnesses.pi_rpc_events(
        {"type": "extension_event", "extension": "subagents", "event": "subagent_end",
         "data": summary})
    assert event["type"] == "subagent"
    found = event["subagent"]
    assert (found["id"], found["parent_id"], found["status"], found["tokens"],
            found["cost_usd"], found["tool_calls"]) == ("s1", "p", "done", 115, 0.01, 2)
    assert found["ended_at"].startswith("1970-01-01T00:00:01")
    assert harnesses.pi_rpc_events(
        {"type": "extension_event", "extension": "subagents", "event": "subagents_settings",
         "data": {"enabled": False, "maxDepth": 2}}) == \
        [{"type": "subagents_settings", "enabled": False, "max_depth": 2}]
    assert harnesses.pi_rpc_events({"type": "extension_event", "extension": "other",
                                    "event": "x", "data": {}}) == []


# Chats


def test_a_chat_lists_steers_and_stops_its_subagents(tmp_path, monkeypatch, api):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a", AGENT + "\n[subagents]\nmax_depth = 2\n"))
    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    assert code == 201, chat
    env = json.loads((tmp_path / "bin" / "tau.env").read_text())
    assert env == {"TAU_SUBAGENTS": "1", "TAU_SUBAGENTS_MAX_DEPTH": "2"}
    assert (chat["subagents_enabled"], chat["subagents"]) == (True, [])
    cid = chat["chat_id"]

    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "delegate"})
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    updates = [e["subagent"] for e in seen if e["type"] == "subagent"]
    assert [(u["id"], u["status"], u["turns"]) for u in updates] == \
        [("sub1", "running", 0), ("sub1", "running", 1)]
    [running] = api("GET", f"/api/v1/chats/{cid}")[1]["subagents"]
    assert (running["title"], running["tokens"], running["background"]) == \
        ("Read payments", 15, True)

    steer = f"/api/v1/chats/{cid}/subagents/sub1/steer"
    assert api("POST", steer, {"text": "also check webhooks"})[0] == 200
    assert api("POST", steer, {"text": " "})[0] == 400
    assert api("POST", f"/api/v1/chats/{cid}/subagents/nope/stop", {})[0] == 404

    # While one runs, the chat isn't idle, and a reload (which would end it) waits.
    assert api.chats.get(cid).working
    assert api("POST", f"/api/v1/chats/{cid}/commands/reload", {})[0] == 409

    # Stop answers at once; the end follows as an event.
    code, stopped = api("POST", f"/api/v1/chats/{cid}/subagents/sub1/stop", {})
    assert (code, stopped["status"]) == (200, "running")
    _wait(lambda: api("GET", f"/api/v1/chats/{cid}")[1]["subagents"] == [])
    assert api("POST", f"/api/v1/chats/{cid}/subagents/sub1/stop", {})[0] == 200
    assert api("POST", steer, {"text": "more"})[0] == 409

    seq = api("GET", f"/api/v1/chats/{cid}")[1]["last_seq"]
    code, toggled = api("POST", f"/api/v1/chats/{cid}/subagents", {"enabled": False})
    assert (code, toggled) == (200, {"enabled": False, "max_depth": 2})
    api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})
    said = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"], after=seq)
    assert [e["type"] for e in said].count("subagents_settings") == 1
    assert api("GET", f"/api/v1/chats/{cid}")[1]["subagents_enabled"] is False
    assert api("POST", f"/api/v1/chats/{cid}/subagents", {"enabled": "off"})[0] == 400

    # A reload starts Tau again with the chat's own choice.
    code, _ = api("POST", f"/api/v1/chats/{cid}/commands/reload", {})
    assert code == 200
    assert json.loads((tmp_path / "bin" / "tau.env").read_text())["TAU_SUBAGENTS"] == "0"


def test_a_prompt_says_to_steer_if_the_agent_is_working(tmp_path, monkeypatch, api):  # noqa: F811
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a", AGENT))
    cid = api("POST", "/api/v1/agents/demo/chats", {})[1]["chat_id"]
    chat = api.chats.get(cid)
    sent = []
    original = chat._send
    monkeypatch.setattr(chat, "_send", lambda cmd: (sent.append(cmd), original(cmd))[1])
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})[1] == {"sent": "prompt"}
    prompt = next(c for c in sent if c["type"] == "prompt")
    assert prompt["streamingBehavior"] == "steer"


# Conversations


def _tau_session(tau_home: Path, session_id: str) -> Path:
    folder = tau_home / "sessions" / "proj"
    folder.mkdir(parents=True)
    file = folder / f"{session_id}.jsonl"
    file.write_text(json.dumps({"type": "session", "id": session_id}) + "\n")
    subs = folder / f"{session_id}.subagents"
    subs.mkdir()
    for n, (sub_id, status, parent) in enumerate(
            [("aaa111", "done", None), ("bbb222", "running", "aaa111")]):
        (subs / f"{sub_id}.json").write_text(json.dumps(
            {"id": sub_id, "title": f"Sub {n}", "task": "Look", "depth": 1 + n,
             "parentId": parent, "status": status, "result": "found it" if n == 0 else None,
             "createdAt": 1765620000.0 + n, "usage": {"input": 1, "output": 1}}))
    (subs / "aaa111.jsonl").write_text("\n".join(json.dumps(e) for e in [
        {"type": "message", "id": "m1", "parent_id": None, "timestamp": 1765620000.0,
         "message": {"role": "user", "content": "Look"}},
        {"type": "message", "id": "m2", "parent_id": "m1", "timestamp": 1765620001.0,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "found it"}],
                     "stopReason": "stop"}},
    ]) + "\n")
    return file


def test_threads_list_and_show_subagents(tmp_path, monkeypatch, api):  # noqa: F811
    tau_home = tmp_path / "tau-home"
    monkeypatch.setenv("TAU_HOME", str(tau_home))
    registry.add(make_agent(tmp_path / "a", AGENT))
    _tau_session(tau_home, "sess-1")
    runs.start("r1", agent="demo", harness="tau", session_id="sess-1", mode="chat")
    runs.end("r1", 0)

    code, thread = api("GET", "/api/v1/threads/sess-1")
    assert code == 200, thread
    assert [(s["id"], s["status"], s["parent_id"]) for s in thread["subagents"]] == \
        [("aaa111", "done", None), ("bbb222", "running", "aaa111")]
    assert api("GET", "/api/v1/threads/sess-1/subagents")[1]["subagents"] == thread["subagents"]

    code, sub = api("GET", "/api/v1/threads/sess-1/subagents/aaa111")
    assert code == 200, sub
    assert sub["result"] == "found it"
    [turn] = sub["conversation"]
    assert turn["reply"]["text"] == "found it"
    assert api("GET", "/api/v1/threads/sess-1/subagents/zzz")[0] == 404
    assert api("GET", "/api/v1/threads/sess-1/subagents/..%2Fx")[0] == 404

    code, run = api("GET", "/api/v1/runs/r1")
    assert code == 200, run
    assert [s["id"] for s in run["subagents"]] == []  # all made before the run began
