"""Slash commands tlon runs for a chat: /session, /compact, /thinking, /export, /reload."""

import json
import os
import threading
import time

from tests import test_chat
from tests.test_chat import fake_rpc_tau
from tests.test_cli import make_agent
from tests.test_server import message, tau_session
from tlon import chat as chat_module
from tlon import exports, registry, runs

api = test_chat.api  # the fixture: a client for a `tlon serve` with chats


def open_chat(tmp_path, monkeypatch, api, **body):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    code, chat = api("POST", "/api/v1/agents/demo/chats", body)
    assert code == 201, chat
    return chat, argv


def say(api, cid, text, after=0):
    """Send a message and read events until the agent is done; returns them."""
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": text})[0] == 200
    return api.events(cid, lambda e: e["type"] == "busy" and not e["busy"], after=after)


def command(api, cid, name, body=None):
    return api("POST", f"/api/v1/chats/{cid}/commands/{name}", body or {})


def test_chat_lists_its_commands(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    assert chat["commands"] == ["session", "compact", "thinking", "export", "reload"]
    assert chat["thinking"] == "medium" and chat["context_changed"] == []
    cid = chat["chat_id"]
    code, data = command(api, cid, "fork")
    assert code == 400 and data["reason"] == "unknown_command" and "/session" in data["error"]
    assert command(api, "nope", "session")[0] == 404
    code, data = command(api, cid, "session", {"verbose": True})
    assert code == 400 and data["reason"] == "bad_args"
    code, data = command(api, cid, "compact", {"instructions": 3})
    assert code == 400 and data["reason"] == "bad_args"


def test_session(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    say(api, cid, "hi")
    code, data = command(api, cid, "session")
    assert code == 200, data
    assert data == {
        "context": {"tokens": 118000, "window": 272000, "percent": 43.4},
        "tokens": {"input": 41000, "output": 9200, "cache_read": 412000, "cache_write": 38000,
                   "total": 500200},
        "cost": 0.41,
        "messages": {"user": 1, "assistant": 1, "tool_calls": 3, "total": 5},
        "model": {"provider": "openai", "id": "gpt-test", "name": "GPT Test"},
        "thinking": "medium",
        "session_id": "fake-sess", "session_file": "/sessions/fake-sess.jsonl"}
    # Any time, also while the agent replies.
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[0] == 200
    api.events(cid, lambda e: e["type"] == "activity")
    assert command(api, cid, "session")[0] == 200


def test_idle_only_commands_wait_for_the_reply(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "slow"})[0] == 200
    api.events(cid, lambda e: e["type"] == "activity")
    for name, body in (("compact", {}), ("thinking", {"level": "high"}), ("export", {}),
                       ("reload", {})):
        code, data = command(api, cid, name, body)
        assert (code, data["reason"]) == (409, "busy"), (name, data)
    # Listing thinking levels doesn't need it idle.
    assert command(api, cid, "thinking")[0] == 200
    api("POST", f"/api/v1/chats/{cid}/abort", {})
    for _ in range(100):
        if command(api, cid, "compact")[0] != 409:
            break
        time.sleep(0.05)
    assert not os.path.exists(tmp_path / "user" / "Downloads")


def test_compact(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    # Tau's own failure passes through (502, as for other harness errors).
    code, data = command(api, cid, "compact")
    assert code == 502 and data["error"] == "Nothing to compact (no messages yet)"
    seen = say(api, cid, "hi")
    assert command(api, cid, "compact", {"instructions": " the decisions "}) == (
        200, {"summary": "Summary keeping the decisions", "tokens_before": 118000,
              "tokens_after": 14000})
    assert command(api, cid, "compact") == (
        200, {"summary": "Summary", "tokens_before": 118000, "tokens_after": 14000})
    # It emits nothing on the event stream.
    assert api("GET", f"/api/v1/chats/{cid}")[1]["last_seq"] == seen[-1]["seq"]


def test_compact_has_a_long_timeout(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    say(api, cid, "hi")
    monkeypatch.setattr(chat_module, "COMPACT_TIMEOUT", 0.2)
    code, data = command(api, cid, "compact", {"instructions": "slow"})
    assert code == 502 and "didn't answer `compact` in 0.2s" in data["error"]
    monkeypatch.setattr(chat_module, "COMPACT_TIMEOUT", 5)
    assert command(api, cid, "compact", {"instructions": "slow"})[0] == 200


def test_thinking_stays_in_its_conversation(tmp_path, monkeypatch, api):
    chat, argv = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    settings = tmp_path / "user" / ".tau" / "providers.json"
    assert command(api, cid, "thinking") == (
        200, {"current": "medium", "levels": ["off", "low", "medium", "high"]})
    code, data = command(api, cid, "thinking", {"level": "extreme"})
    assert code == 400 and data["reason"] == "bad_args" and "off, low, medium, high" in \
        data["error"]
    assert command(api, cid, "thinking", {"level": "high"}) == (200, {"current": "high"})
    assert not settings.exists()  # Tau's default is put back
    assert api("GET", f"/api/v1/chats/{cid}")[1]["thinking"] == "high"
    assert command(api, cid, "session")[1]["thinking"] == "high"
    assert runs.history()[-1]["thinking_choice"] == "high"

    # Reopening the conversation starts it at that level again.
    api("DELETE", f"/api/v1/chats/{cid}")
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert code == 201 and chat["thinking"] == "high"
    assert not settings.exists()
    # A new conversation doesn't.
    api("DELETE", f"/api/v1/chats/{chat['chat_id']}")
    assert api("POST", "/api/v1/agents/demo/chats", {})[1]["thinking"] == "medium"


def test_a_model_without_that_level(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    assert command(api, cid, "thinking", {"level": "low"})[0] == 200
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        [0] == 200
    assert api("GET", f"/api/v1/chats/{cid}")[1]["thinking"] == "off"
    code, data = command(api, cid, "thinking", {"level": "low"})
    assert code == 400 and data["error"] == "this model has no thinking levels"
    # Reopened, the level it can't have is left out rather than failing the start.
    api("DELETE", f"/api/v1/chats/{cid}")
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert code == 201 and chat["thinking"] == "off"


def test_export(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    code, data = command(api, cid, "export")
    assert code == 409 and data["reason"] == "no_downloads"
    downloads = tmp_path / "user" / "Downloads"
    assert not downloads.exists()  # tlon doesn't create it
    downloads.mkdir(parents=True)
    # Before the first message, the title is the session id.
    assert command(api, cid, "export") == (200, {"path": str(downloads / "fake-sess.html")})
    tau_session(tmp_path, "fake-sess", [
        {"id": "s0", "type": "session_info"},
        message("m1", "s0", "user", "../.hidden: what/is \x07 this?\nmore", 1796410877.7)])
    first = downloads / "hidden what is this.html"
    assert command(api, cid, "export") == (200, {"path": str(first)})
    assert first.read_text() == "<html>fake-sess</html>"
    # Never overwrites.
    assert command(api, cid, "export")[1]["path"] == str(downloads / "hidden what is this 2.html")
    assert first.read_text() == "<html>fake-sess</html>"
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "x" * 200})
    path = command(api, cid, "export")[1]["path"]
    assert os.path.dirname(path) == str(downloads) and path.endswith(".html")
    assert len(os.path.basename(path).encode()) <= exports.NAME_BYTES + len(".html")
    assert sorted(p.name for p in tmp_path.joinpath("user").iterdir()) == [".tau", "Downloads"]
    assert not list(tmp_path.joinpath("user", ".tau").rglob("*.html"))


def test_file_names():
    name = exports.file_name
    assert name("Post plan: Q4/Q1", "s") == "Post plan Q4 Q1"
    assert name("...", "sess-1") == "sess-1"
    assert name("  \n ", "") == "conversation"
    assert name("é" * 100, "s") == "é" * 60  # cut by bytes, never mid-character
    assert name(".env", "s") == "env"


def test_reload(tmp_path, monkeypatch, api):
    chat, argv = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    agent = tmp_path / "a"
    (agent / "AGENTS.md").write_text("one")
    skills = agent / "skills"
    (skills / "post").mkdir(parents=True)
    (skills / "post" / "SKILL.md").write_text("post")
    (agent / "agent.toml").write_text((agent / "agent.toml").read_text().replace(
        'context = ["MISSION.md"]', 'context = ["MISSION.md"]\nskills = "skills"'))
    # The process started before AGENTS.md existed. (The skills come with agent.toml's
    # change, which the chat reads at its next start.)
    assert api("GET", f"/api/v1/chats/{cid}")[1]["context_changed"] == ["AGENTS.md"]
    seen = say(api, cid, "hi")
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}) \
        [0] == 200
    pids = (tmp_path / "bin" / "tau.pids").read_text().split()

    code, data = command(api, cid, "reload")
    assert code == 200, data
    assert data["context_files"] == [
        {"path": "AGENTS.md", "changed": True}, {"path": "MISSION.md", "changed": False},
        {"path": "skills/post", "changed": True, "skill": "post"}]
    assert isinstance(data["seconds"], float)
    new_pids = (tmp_path / "bin" / "tau.pids").read_text().split()
    assert len(new_pids) == len(pids) + 1
    args = json.loads(argv.read_text())
    assert args[args.index("--session") + 1] == "fake-sess"
    assert args[args.index("--model") + 1] == "qwen-test"  # the model picked in it

    # Same chat: its id, its events (seq goes on), its run.
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert info["chat_id"] == cid and not info["closed"]
    assert info["model"]["id"] == "qwen-test" and info["context_changed"] == []
    later = say(api, cid, "again", after=seen[-1]["seq"])
    assert later[0]["seq"] == seen[-1]["seq"] + 1
    assert [e["type"] for e in later] == ["busy", "step", "partial", "step", "busy"]
    assert command(api, cid, "session")[1]["messages"]["user"] == 1  # a new process counts anew
    assert sum(r["run_id"] == cid for r in runs.history()) == 1

    # A change shows on the chat until the next reload.
    (agent / "skills" / "post" / "notes.md").write_text("more")
    assert api("GET", f"/api/v1/chats/{cid}")[1]["context_changed"] == ["skills/post"]
    (agent / "AGENTS.md").unlink()
    data = command(api, cid, "reload")[1]
    assert data["context_files"] == [
        {"path": "MISSION.md", "changed": False},
        {"path": "skills/post", "changed": True, "skill": "post"},
        {"path": "AGENTS.md", "changed": True, "removed": True}]

    api("DELETE", f"/api/v1/chats/{cid}")
    ended = runs.history()[-1]
    assert ended["exit_code"] == 0 and ended["usage"]["tokens"] == 200  # both processes'
    log = runs.log_path("demo", cid).read_text()
    assert log.count('"agent_start"') == 2
    assert all(not _alive(int(p)) for p in (tmp_path / "bin" / "tau.pids").read_text().split())


def test_reload_keeps_the_thinking_level(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    assert command(api, cid, "thinking", {"level": "high"})[0] == 200
    assert command(api, cid, "reload")[0] == 200
    assert command(api, cid, "session")[1]["thinking"] == "high"
    assert not (tmp_path / "user" / ".tau" / "providers.json").exists()


def test_reload_while_other_requests_come(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    live = api.chats.get(cid)
    old = live.proc
    results = {}

    def run(key, method, path, body):
        results[key] = api(method, path, body)

    threads = [threading.Thread(target=run, args=("reload", "POST",
                                                  f"/api/v1/chats/{cid}/commands/reload", {}))]
    threads += [threading.Thread(target=run, args=(f"session{i}", "POST",
                                                   f"/api/v1/chats/{cid}/commands/session", {}))
                for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(code == 200 for code, _ in results.values()), results
    assert old.returncode is not None  # stopped and reaped
    assert live.proc is not old and live.proc.poll() is None
    # Two reloads at once: the second is refused rather than queued.
    live._holder = "reload"
    code, data = command(api, cid, "reload")
    live._holder = None
    assert (code, data["reason"]) == (409, "busy")
    # Events after the reload arrive once each, in order.
    seen = say(api, cid, "hi")
    seqs = [e["seq"] for e in seen]
    assert seqs == sorted(set(seqs))
    assert [e for e in live.events if e["type"] == "closed"] == []


def test_a_reload_that_fails_ends_the_chat(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    (tmp_path / "bin" / "tau").write_text("#!/bin/sh\necho 'no auth' >&2\nexit 2\n")
    code, data = command(api, cid, "reload")
    assert code == 502 and "no auth" in data["error"]
    live = api.chats.get(cid)
    assert live.closed and [e["type"] for e in live.events][-1:] == ["closed"]
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "x"})[0] == 404
    assert runs.history()[-1]["exit_code"] == 2


def test_a_broken_agent_toml_keeps_the_process(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    old = api.chats.get(cid).proc
    (tmp_path / "a" / "agent.toml").write_text("name = ")
    code, data = command(api, cid, "reload")
    assert code == 502 and "agent.toml" in data["error"]
    assert api.chats.get(cid).proc is old and old.poll() is None
    say(api, cid, "hi")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
