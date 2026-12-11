"""Slash commands tlon runs for a chat: /session, /compact, /thinking, /export, /reload."""

import json
import os
import threading
import time
from datetime import datetime

from tests import test_chat
from tests.test_chat import fake_rpc_tau
from tests.test_cli import make_agent
from tests.test_server import message, tau_session
from tlon import chat as chat_module
from tlon import exports, fingerprints, registry, runs

api = test_chat.api  # the fixture: a client for a `tlon serve` with chats


def open_chat(tmp_path, monkeypatch, api, **body):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    code, chat = api("POST", "/api/v1/agents/demo/chats", body)
    assert code == 201, chat
    return chat, argv


def say(api, cid, text, after=0):
    """Send a message and read events until the agent is done; returns them. (No automatic
    title: its event would come at any point of the stream.)"""
    assert api("POST", f"/api/v1/chats/{cid}/messages",
               {"text": text, "auto_title": False})[0] == 200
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
    assert api("POST", f"/api/v1/chats/{cid}/abort", {}) == (200, {})
    for _ in range(100):
        code, data = command(api, cid, "compact")
        if code != 409:
            break
        time.sleep(0.05)
    assert code == 200, data  # once the reply has ended, it runs
    assert not os.path.exists(tmp_path / "user" / "Downloads")


def test_a_command_right_after_a_reply_waits_for_tau(tmp_path, monkeypatch, api):
    # The reply has ended (busy: false), but Tau says it's streaming a moment longer.
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    say(api, cid, "lag")
    assert command(api, cid, "compact")[0] == 200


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

    # Tau keeps it in the session: reopening the conversation starts at that level.
    api("DELETE", f"/api/v1/chats/{cid}")
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert code == 201 and chat["thinking"] == "high"
    assert not settings.exists()
    # Changed since in that session (say in Tau's own UI): tlon doesn't put the old one back.
    api("DELETE", f"/api/v1/chats/{chat['chat_id']}")
    (tmp_path / "bin" / "tau.thinking").write_text('{"fake-sess": "low"}')
    code, chat = api("POST", "/api/v1/agents/demo/chats", {"session_id": "fake-sess"})
    assert chat["thinking"] == "low"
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
    family = "\U0001F468\u200d\U0001F469\u200d\U0001F467"  # one emoji, joined
    assert name(f"{family} plans", "s") == f"{family} plans"
    assert name(family * 10, "s") == family * 6  # cut between emoji, never inside one
    assert name("\u202eexe.html", "s") == "exe.html"  # no invisible direction marks


def test_context_read_unknowns():
    seen = fingerprints.Seen((1, 2, 3, 4), "a")
    skill = fingerprints.Seen((1, 3, 3, 4), "b", "post")
    assert fingerprints.read(None, {"AGENTS.md": seen}) is None  # unknown at start
    # Unknown now (couldn't list them): each is unknown, in order.
    assert fingerprints.read({"AGENTS.md": seen, "skills/post": skill}, None) == [
        {"path": "AGENTS.md", "changed": None},
        {"path": "skills/post", "changed": None, "skill": "post"}]
    # A file it couldn't read is unknown; one added since isn't in what it read.
    unread = fingerprints.Seen(None, None)
    assert fingerprints.read({"AGENTS.md": unread}, {"AGENTS.md": seen, "NEW.md": seen}) \
        == [{"path": "AGENTS.md", "changed": None}]


def test_context_changed_empty_now(monkeypatch):
    # An empty snapshot is a real one (every file went away), not "take a new one".
    seen = fingerprints.Seen((1, 2, 3, 4), "a")
    monkeypatch.setattr(fingerprints, "snapshot", lambda agent: {"AGENTS.md": seen})
    assert fingerprints.changed(None, {"AGENTS.md": seen}, {}) == ["AGENTS.md"]
    assert fingerprints.changed(None, {"AGENTS.md": seen}) == []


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
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert info["context_changed"] == ["AGENTS.md"]
    # It read MISSION.md at start; AGENTS.md came later, so it isn't in what it read.
    assert info["context_read"] == [{"path": "MISSION.md", "changed": False}]
    started = datetime.fromisoformat(info["started_at"])
    assert started.tzinfo is not None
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
    assert info["context_read"] == [
        {"path": "AGENTS.md", "changed": False}, {"path": "MISSION.md", "changed": False},
        {"path": "skills/post", "changed": False, "skill": "post"}]
    assert datetime.fromisoformat(info["started_at"]) >= started  # the new process's
    later = say(api, cid, "again", after=seen[-1]["seq"])
    assert later[0]["seq"] == seen[-1]["seq"] + 1
    assert [e["type"] for e in later] == ["busy", "step", "partial", "step", "busy"]
    assert command(api, cid, "session")[1]["messages"]["user"] == 1  # a new process counts anew
    assert sum(r["run_id"] == cid for r in runs.history()) == 1

    # Only what Tau reads into the context counts: a skill's SKILL.md, not the rest of its
    # folder (scripts, .git, __pycache__ come and go).
    (agent / "skills" / "post" / "notes.md").write_text("more")
    (agent / "skills" / "post" / ".git").mkdir()
    (agent / "skills" / "post" / ".git" / "FETCH_HEAD").write_text("x")
    assert api("GET", f"/api/v1/chats/{cid}")[1]["context_changed"] == []
    # A change shows on the chat until the next reload.
    (agent / "skills" / "post" / "SKILL.md").write_text("post, better")
    assert api("GET", f"/api/v1/chats/{cid}")[1]["context_changed"] == ["skills/post"]
    (agent / "AGENTS.md").unlink()
    # In the order it read them; one gone since is marked removed, in its place.
    assert api("GET", f"/api/v1/chats/{cid}")[1]["context_read"] == [
        {"path": "AGENTS.md", "changed": True, "removed": True},
        {"path": "MISSION.md", "changed": False},
        {"path": "skills/post", "changed": True, "skill": "post"}]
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
    assert (code, data["reason"], data["command"]) == (409, "busy", "reload")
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
    code, data = api("POST", f"/api/v1/chats/{cid}/messages", {"text": "x"})
    assert (code, data["reason"]) == (404, "ended")
    assert "reason" not in api("POST", "/api/v1/chats/nope/messages", {"text": "x"})[1]
    assert runs.history()[-1]["exit_code"] == 2


def test_a_broken_agent_toml_keeps_the_process(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    old = api.chats.get(cid).proc
    (tmp_path / "a" / "agent.toml").write_text("name = ")
    code, data = command(api, cid, "reload")
    assert code == 502 and "agent.toml" in data["error"] and str(tmp_path) not in data["error"]
    assert api.chats.get(cid).proc is old and old.poll() is None
    say(api, cid, "hi")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_stop_during_compact_restarts_the_process(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    say(api, cid, "hi")
    live = api.chats.get(cid)
    old = live.proc
    result = {}
    compacting = threading.Thread(target=lambda: result.update(
        compact=command(api, cid, "compact", {"instructions": "hang"})))
    compacting.start()
    for _ in range(100):
        if api("GET", f"/api/v1/chats/{cid}")[1]["running"] == "compact":
            break
        time.sleep(0.02)
    # Tau answers nothing while it compacts: other requests are refused at once.
    started = time.monotonic()
    code, data = command(api, cid, "session")
    assert (code, data["reason"], data["command"]) == (409, "busy", "compact")
    code, data = api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})
    assert (code, data["reason"], data["command"]) == (409, "busy", "compact")
    assert time.monotonic() - started < 2
    # Stop kills it and starts it again on the same session.
    assert api("POST", f"/api/v1/chats/{cid}/abort", {}) == (200, {"stopped": "compact"})
    compacting.join(10)
    code, data = result["compact"]
    assert (code, data["reason"]) == (409, "aborted")
    assert old.returncode is not None and live.proc is not old
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert info["running"] is None and not info["closed"] and info["chat_id"] == cid
    assert not [e for e in live.events if e["type"] == "closed"]
    assert command(api, cid, "session")[0] == 200
    say(api, cid, "again", after=info["last_seq"])


def test_close_during_reload(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    for delay in (0, 0.005, 0.01, 0.02, 0.05, 0.1):
        live = api.chats.open("demo")
        done = {}

        def reload(live=live, done=done):
            try:
                done["result"] = live.reload()
            except Exception as exc:  # noqa: BLE001  (any outcome, as long as it's clean)
                done["error"] = exc

        thread = threading.Thread(target=reload)
        thread.start()
        time.sleep(delay)
        api.chats.close(live.id)
        thread.join(30)
        assert not thread.is_alive()
        assert live.closed and live.proc.poll() is not None
        for _ in range(100):  # the reader sends `closed` just after the process ends
            if any(e["type"] == "closed" for e in live.events):
                break
            time.sleep(0.02)
        assert [e["type"] for e in live.events].count("closed") == 1, delay
        assert [r for r in runs.history() if r["run_id"] == live.id][-1]["exit_code"] is not None
    time.sleep(0.2)
    pids = (tmp_path / "bin" / "tau.pids").read_text().split()
    assert not [p for p in pids if _alive(int(p))]


def test_a_respawn_that_cant_start_ends_the_chat(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    (tmp_path / "bin" / "tau").chmod(0o644)  # not executable: starting it fails
    code, data = command(api, cid, "reload")
    assert code == 502 and data["error"] == "couldn't start tau: Permission denied"
    live = api.chats.get(cid)
    assert live.closed and [e["type"] for e in live.events].count("closed") == 1
    assert runs.history()[-1]["exit_code"] is not None
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "x"})[1]["reason"] == "ended"


def test_odd_files_in_skills_dont_block_or_fail(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    agent = make_agent(tmp_path / "a")
    (agent / "agent.toml").write_text((agent / "agent.toml").read_text().replace(
        'context = ["MISSION.md"]', 'context = ["MISSION.md"]\nskills = "skills"'))
    skills = agent / "skills"
    for name in ("ok", "locked", "pipe", "loop"):
        (skills / name).mkdir(parents=True)
    (skills / "ok" / "SKILL.md").write_text("ok")
    (skills / "ok" / "fifo").mkdir()
    os.mkfifo(skills / "ok" / "fifo" / "x")
    (skills / "locked" / "SKILL.md").write_text("secret")
    (skills / "locked" / "SKILL.md").chmod(0)
    os.mkfifo(skills / "pipe" / "SKILL.md")
    (skills / "loop" / "SKILL.md").symlink_to(skills / "loop" / "SKILL.md")
    registry.add(agent)
    try:
        code, chat = api("POST", "/api/v1/agents/demo/chats", {})
        assert code == 201 and chat["context_changed"] == []
        data = command(api, chat["chat_id"], "reload")[1]
        assert data["context_files"] == [
            {"path": "MISSION.md", "changed": False},
            {"path": "skills/locked", "changed": None, "skill": "locked"},
            {"path": "skills/ok", "changed": False, "skill": "ok"}]
        # A folder it can't list: unknown, not an error.
        skills.chmod(0)
        code, chat = api("POST", "/api/v1/agents/demo/chats", {})
        assert code == 201
        skills.chmod(0o755)
        (skills / "ok" / "SKILL.md").write_text("ok 2")
        assert command(api, chat["chat_id"], "reload")[0] == 200
    finally:
        skills.chmod(0o755)
        (skills / "locked" / "SKILL.md").chmod(0o644)


def test_export_errors(tmp_path, monkeypatch, api):
    chat, _ = open_chat(tmp_path, monkeypatch, api)
    cid = chat["chat_id"]
    downloads = tmp_path / "user" / "Downloads"
    downloads.mkdir(parents=True)
    downloads.chmod(0o555)
    try:
        assert command(api, cid, "export") == (
            409, {"error": "tlon can't write to your Downloads folder", "reason": "no_access"})
    finally:
        downloads.chmod(0o755)
    # A link left where the file would go is never followed.
    (downloads / "fake-sess.html").symlink_to(tmp_path / "elsewhere.html")
    assert command(api, cid, "export")[1] == {"path": str(downloads / "fake-sess 2.html")}
    assert not (tmp_path / "elsewhere.html").exists()
    # Tau writing somewhere else is an error, and the reserved file goes.
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "elsewhere"})
    code, data = command(api, cid, "export")
    assert code == 502 and data["error"] == "tau saved the export somewhere else"
    assert not (downloads / "elsewhere.html").exists()
    # Too slow: the file stays, as Tau may still write it.
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "slow one"})
    monkeypatch.setattr(chat_module, "EXPORT_TIMEOUT", 0.2)
    code, data = command(api, cid, "export")
    assert code == 502 and data["error"] == (
        "tau is still exporting; ~/Downloads/slow one.html may still finish")
    for _ in range(100):
        if (downloads / "slow one.html").stat().st_size:
            break
        time.sleep(0.05)
    assert (downloads / "slow one.html").read_text() == "<html>fake-sess</html>"


def test_harness_errors_are_one_line_without_folders(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    stderr = (f"Traceback (most recent call last):\n  File \"{tmp_path}/x.py\", line 1\n"
              f"    boom()\nValueError: no config in {tmp_path}/.tau/providers.json\n")
    assert chat_module._tidy(stderr) == "ValueError: no config in ~/.tau/providers.json"
    assert chat_module._tidy("") == ""


def test_two_opens_of_one_session_share_one_process(tmp_path, monkeypatch, api):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    runs.start("old", agent="demo", harness="tau", session_id="sess-1", mode="chat")
    runs.end("old", 0)
    monkeypatch.setenv("FAKE_TAU_START_DELAY", "0.3")
    opened = []

    def open_it():
        opened.append(api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"}))

    threads = [threading.Thread(target=open_it) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [code for code, _ in opened] == [201] * 3
    assert len({chat["chat_id"] for _, chat in opened}) == 1
    assert len((tmp_path / "bin" / "tau.pids").read_text().split()) == 1
    # New conversations don't wait for each other.
    started = time.monotonic()
    threads = [threading.Thread(target=lambda: api("POST", "/api/v1/agents/demo/chats", {}))
               for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - started < 0.9
