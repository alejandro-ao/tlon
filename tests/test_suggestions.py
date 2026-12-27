"""Suggested next messages: Tau asked with `suggest_prompt`, Claude Code's own
`prompt_suggestion` events, and the one switch for both."""
# ruff: noqa: F811 (the `api` fixture is imported, then taken as an argument)

import json
import time

import pytest

from tests.test_chat import api, fake_rpc_tau  # noqa: F401  (the fixture)
from tests.test_claude_chat import CLAUDE_AGENT, fake_claude
from tests.test_cli import make_agent
from tlon import chat as chat_module
from tlon import harnesses, home, paths, registry, runs, suggestions

USAGE = {"input": 10, "output": 5, "cacheRead": 100, "cacheWrite": 0, "totalTokens": 115,
         "cost": {"input": 0.001, "output": 0.001, "total": 0.002}}


def wait_for(check, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if found := check():
            return found
        time.sleep(0.02)
    raise AssertionError("timed out")


class Open:
    """An open chat, followed by an app unless `follow` is false."""

    def __init__(self, api, agent, follow=True, **body):
        self.api = api
        code, self.info = api("POST", f"/api/v1/agents/{agent}/chats", body)
        assert code == 201, self.info
        self.path = f"/api/v1/chats/{self.info['chat_id']}"
        self.chat = api.chats.get(self.info["chat_id"])
        self.stream = self.chat.stream(heartbeat=0.01)
        if follow:
            next(self.stream)

    def say(self, text):
        """Send a message and wait for the turn to end."""
        after = self.chat._seq
        assert self.api("POST", f"{self.path}/messages",
                        {"text": text, "auto_title": False})[0] == 200
        wait_for(lambda: [e for e in self.chat.events if e["seq"] > after
                          and e["type"] == "busy" and not e["busy"]])

    def events(self):
        return [e["text"] for e in self.chat.events if e["type"] == "suggestion"]

    def suggested(self):
        return self.api("GET", self.path)[1]["suggestion"]

    def none(self, wait=0.4):
        time.sleep(wait)
        return self.chat.suggestion is None and self.events()[-1:] != ["Run the tests"]


class Tau:
    def __init__(self, folder):
        self.script = folder / "tau"

    def tell(self, name, value):
        self.script.with_suffix(f".{name}").write_text(json.dumps(value))

    def asks(self):
        file = self.script.with_suffix(".asked")
        return len(file.read_text().splitlines()) if file.exists() else 0


@pytest.fixture
def tau(tmp_path, monkeypatch):
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    fake = Tau(tmp_path / "bin")
    fake.tell("suggest", {"suggestion": " Run the tests\n", "usage": USAGE})
    return fake


class Claude:
    def __init__(self, folder):
        self.script = folder / "claude"

    def tell(self, name, value):
        self.script.with_suffix(f".{name}").write_text(json.dumps(value))

    def lines(self, name):
        file = self.script.with_suffix(f".{name}")
        return file.read_text().splitlines() if file.exists() else []

    def pauses(self):
        return [r["paused"] for r in map(json.loads, self.lines("requests"))
                if r["subtype"] == "set_prompt_suggestions_paused"]


@pytest.fixture
def claude(tmp_path, monkeypatch):
    fake_claude(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    fake = Claude(tmp_path / "bin")
    fake.tell("suggest", {"suggestion": "Run the tests"})
    return fake


# The setting, and what counts as a suggestion


def test_the_setting(api):
    assert api("GET", "/api/v1/settings")[1]["suggestions"] is True
    code, data = api("PUT", "/api/v1/settings", {"suggestions": False})
    assert code == 200 and data["suggestions"] is False and data["subagents"] is True
    assert "\nsuggestions = false\n" in paths.config_file().read_text()
    assert suggestions.enabled() is False
    assert api("PUT", "/api/v1/settings", {"suggestions": True})[1]["suggestions"] is True
    assert api("PUT", "/api/v1/settings", {"suggestions": "no"})[0] == 400
    assert not home.git("status", "--porcelain", cwd=paths.home()).stdout  # committed


@pytest.mark.parametrize("text, found", [
    ("  Run the tests \n", "Run the tests"), ("x" * 200, "x" * 200), ("x" * 201, None),
    ("one\ntwo", None), (" \n", None), ("", None), (None, None), ({"a": 1}, None)])
def test_a_suggestion_is_one_short_line(text, found):
    assert suggestions.plain(text) == found


# Tau


def test_tau_suggests_after_a_reply(tau, api):
    chat = Open(api, "demo")
    assert chat.info["suggestion"] is None and chat.info["capabilities"]["suggestions"] is True
    assert tau.asks() == 0  # finding out whether this Tau can made no model call
    chat.say("hi")
    wait_for(lambda: chat.suggested() == "Run the tests")
    assert api("GET", "/api/v1/chats")[1][0]["suggestion"] == "Run the tests"
    kinds = [e["type"] for e in chat.chat.events]
    assert kinds[-2:] == ["busy", "suggestion"] and chat.events() == ["Run the tests"]
    # The next message: gone before the turn starts, then another.
    chat.say("hi")
    wait_for(lambda: chat.events() == ["Run the tests", None, "Run the tests"])
    kinds = [e["type"] for e in chat.chat.events]
    assert kinds[kinds.index("suggestion") + 1:][:2] == ["suggestion", "busy"]


def test_tau_cost_is_in_the_session_and_the_run(tau, api):
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(chat.suggested)
    data = api("POST", f"{chat.path}/commands/session", {})[1]
    assert data["tokens"] == {"input": 41010, "output": 9205, "cache_read": 412100,
                              "cache_write": 38000, "total": 500315}
    assert data["cost"] == 0.412
    assert api("DELETE", chat.path)[0] == 200
    ended = runs.history()[-1]
    assert ended["usage"] == {"model": "gpt-test", "tokens": 215, "cost_usd": 0.003}
    # Tau's statistics never have it: opened again, the conversation still counts it.
    chat = Open(api, "demo", session_id=chat.info["session_id"])
    assert api("POST", f"{chat.path}/commands/session", {})[1]["cost"] == 0.412


def test_an_older_tau_is_asked_once(tau, api):
    tau.script.with_suffix(".suggest").unlink()
    chat = Open(api, "demo")
    assert chat.info["capabilities"]["suggestions"] is False
    asked = []
    chat.chat.driver._suggest = asked.append
    chat.say("hi")
    assert chat.none() and not asked


def test_a_continued_conversation_learns_it_from_the_first_ask(tau, api):
    first = Open(api, "demo", follow=False)
    first.say("hi")
    api("DELETE", first.path)
    tau.script.with_suffix(".suggest").unlink()
    chat = Open(api, "demo", session_id=first.info["session_id"])
    assert chat.info["capabilities"]["suggestions"] is True  # asking could call the model
    chat.say("hi")
    wait_for(lambda: not api("GET", chat.path)[1]["capabilities"]["suggestions"])
    assert chat.events() == []


def test_tau_is_asked_only_while_an_app_follows(tau, api):
    chat = Open(api, "demo", follow=False)
    chat.say("hi")
    assert chat.none() and tau.asks() == 0
    next(chat.stream)
    chat.say("hi")
    wait_for(chat.suggested)
    chat.stream.close()
    chat.say("hi")
    assert chat.none() and tau.asks() == 1


def test_an_app_that_leaves_no_longer_follows(tau, api):
    chat = Open(api, "demo", follow=False)
    chat.say("hi")
    api.events(chat.info["chat_id"], lambda e: e["type"] == "busy")  # reads, then hangs up

    def gone():
        chat.chat._emit({"type": "activity", "text": "x"})  # noticed at the next event
        return chat.chat._followers == 0
    wait_for(gone)


def test_no_suggestion_after_an_error_or_a_stop(tau, api):
    chat = Open(api, "demo")
    chat.say("tool")  # (ends in a model error, with a message still queued)
    assert chat.none() and tau.asks() == 0
    chat.chat._queued = False
    after = chat.chat._seq
    api("POST", f"{chat.path}/messages", {"text": "slow"})
    wait_for(lambda: chat.chat.busy)
    assert api("POST", f"{chat.path}/abort", {})[0] == 200
    wait_for(lambda: [e for e in chat.chat.events if e["seq"] > after
                      and e["type"] == "busy" and not e["busy"]])
    assert chat.none() and tau.asks() == 0
    chat.say("hi")  # a good turn again
    wait_for(chat.suggested)


def test_no_suggestion_with_messages_queued_or_subagents_running(tau, api):
    chat = Open(api, "demo")
    chat.chat._event({"type": "queue", "steering": [], "follow_up": ["and then"]})
    chat.say("hi")
    assert chat.none() and tau.asks() == 0
    chat.chat._event({"type": "queue", "steering": [], "follow_up": []})
    chat.say("delegate")  # its subagent works on
    assert chat.chat.running_subagents() and chat.none() and tau.asks() == 0
    api("POST", f"{chat.path}/subagents/sub1/stop", {})
    wait_for(lambda: not chat.chat.running_subagents())
    chat.say("hi")
    wait_for(chat.suggested)


@pytest.mark.parametrize("percent, asks", [(85, 1), (85.1, 0)])
def test_no_suggestion_when_the_context_is_nearly_full(tau, api, percent, asks):
    tau.tell("percent", percent)
    chat = Open(api, "demo")
    chat.say("hi")
    time.sleep(0.4)
    assert tau.asks() == asks and len(chat.events()) == asks


def test_tau_still_streaming_for_a_moment_is_waited_for(tau, api):
    chat = Open(api, "demo")
    chat.say("lag")
    wait_for(chat.suggested)


@pytest.mark.parametrize("answer", [{"suggestion": None, "usage": None},
                                    {"suggestion": "x" * 201, "usage": USAGE}, {}])
def test_nothing_to_suggest(tau, api, answer):
    tau.tell("suggest", answer)
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(lambda: tau.asks() == 1)
    assert chat.none() and chat.events() == []


def test_a_late_answer_is_dropped_and_holds_nothing_up(tau, api):
    tau.tell("suggest", {"suggestion": "Too late", "usage": USAGE, "delay": 1.5})
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(lambda: tau.asks() == 1)
    assert api("POST", f"{chat.path}/commands/export", {})[0] in (200, 409)  # needs it alone
    chat.say("slow and steady")
    spent = chat.chat.driver.suggested
    assert spent["total"] == 0  # neither waited for the suggestion
    tau.tell("suggest", {"suggestion": "In time", "usage": USAGE})
    chat.say("hi")
    wait_for(lambda: chat.suggested() == "In time")
    wait_for(lambda: spent["total"] == 115 * tau.asks())  # the late ones came: they cost too
    assert "Too late" not in chat.events() and chat.suggested() == "In time"


def test_a_restart_drops_the_answer(tau, api):
    tau.tell("suggest", {"suggestion": "Too late", "usage": USAGE, "delay": 1})
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(lambda: tau.asks() == 1)
    assert api("POST", f"{chat.path}/commands/reload", {})[0] == 200
    assert chat.none() and chat.events() == []


@pytest.mark.parametrize("path, body", [
    ("model", {"provider": "hf", "model": "qwen-test"}),
    ("commands/compact", {}), ("commands/reload", {}), ("commands/thinking", {"level": "low"})])
def test_what_ends_a_suggestion(tau, api, path, body):
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(chat.suggested)
    assert api("POST", f"{chat.path}/commands/session", {})[0] == 200
    assert chat.suggested()  # looking changes nothing
    assert api("POST", f"{chat.path}/{path}", body)[0] == 200
    assert chat.suggested() is None and chat.events() == ["Run the tests", None]
    assert api("POST", f"{chat.path}/{path}", body)[0] == 200
    assert chat.events() == ["Run the tests", None]  # there was none: no event


def test_the_switch_reaches_open_tau_chats(tau, api):
    chat = Open(api, "demo")
    chat.say("hi")
    wait_for(chat.suggested)
    api("PUT", "/api/v1/settings", {"suggestions": False})
    assert chat.suggested() is None and chat.events()[-1] is None
    chat.say("hi")
    assert chat.none() and tau.asks() == 1
    api("PUT", "/api/v1/settings", {"suggestions": True})
    chat.say("hi")
    wait_for(chat.suggested)


# Claude Code


def test_claude_suggests_by_itself(claude, api):
    chat = Open(api, "claudy", follow=False)  # (it makes them whether or not an app follows)
    assert chat.info["capabilities"]["suggestions"] is True
    assert "--prompt-suggestions" in json.loads(claude.lines("argv")[-1])
    chat.say("hi")
    wait_for(lambda: chat.suggested() == "Run the tests")
    chat.say("hi")
    wait_for(lambda: chat.events() == ["Run the tests", None, "Run the tests"])
    # Its running cost has the first one already: nothing is added.
    assert api("POST", f"{chat.path}/commands/session", {})[1]["cost"] == 0.022
    api("DELETE", chat.path)
    assert runs.history()[-1]["usage"]["cost_usd"] == 0.022


def test_an_older_claude_starts_without_the_flag(claude, api, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_OLD", "1")
    for _ in range(2):
        chat = Open(api, "claudy")
        assert chat.info["capabilities"]["suggestions"] is False
    assert not [a for a in claude.lines("argv") if "--prompt-suggestions" in a]
    assert claude.lines("helped") == ["help"]  # asked once
    chat.say("hi")
    assert chat.none() and chat.events() == []
    monkeypatch.delenv("FAKE_CLAUDE_OLD")  # updated
    claude.script.write_text(claude.script.read_text() + "\n")
    assert Open(api, "claudy").info["capabilities"]["suggestions"] is True
    assert claude.lines("helped") == ["help", "help"]


def test_only_claudes_chats_get_the_flag(claude, tmp_path):
    agent, adapter = registry.get("claudy"), harnesses.get("claude")
    assert "--prompt-suggestions" in adapter.rpc(agent, None)
    for cmd in (adapter.run(agent, "s", "x", []), adapter.resume(agent, "s", "x", []),
                adapter.chat(agent, "s", [])):
        assert "--prompt-suggestions" not in cmd
    suggestions.set_enabled(False)
    assert "--prompt-suggestions" not in adapter.rpc(agent, None)


@pytest.mark.parametrize("event", [{"suggestion": None}, {"suggestion": {"text": "x"}},
                                   {"text": "x"}, {"suggestion": "one\ntwo"}])
def test_unknown_claude_shapes_are_ignored(claude, api, event):
    claude.tell("suggest", event)
    chat = Open(api, "claudy")
    chat.say("hi")
    assert chat.none() and chat.events() == []


def test_no_claude_suggestion_when_it_would_not_fit(claude, api):
    chat = Open(api, "claudy")
    chat.say("fail")
    assert chat.none()
    chat.say("delegate")  # a subagent works on in the background
    assert chat.none()
    chat.say("delegated")
    wait_for(chat.suggested)
    assert api("POST", f"{chat.path}/commands/compact", {})[0] == 200
    assert chat.none()  # the one Claude Code sends after /compact neither
    claude.tell("used", 172000)  # of 200,000
    chat.say("hi")
    assert chat.none()
    claude.tell("used", 100000)
    api("POST", f"{chat.path}/messages", {"text": "slow"})
    assert api("POST", f"{chat.path}/abort", {})[0] == 200
    wait_for(lambda: not chat.chat.busy)
    assert chat.none()


def test_the_switch_reaches_open_claude_chats(claude, api):
    chat = Open(api, "claudy")
    chat.say("hi")
    wait_for(chat.suggested)
    api("PUT", "/api/v1/settings", {"suggestions": False})
    assert chat.suggested() is None and chat.events()[-1] is None
    wait_for(lambda: claude.pauses() == [True])
    chat.say("hi")  # paused or not, Claude Code 2.1.351 still sends one
    assert chat.none()
    api("PUT", "/api/v1/settings", {"suggestions": True})
    wait_for(lambda: claude.pauses() == [True, False])
    chat.say("hi")
    wait_for(chat.suggested)


def test_a_claude_chat_opened_with_the_switch_off_is_never_paused(claude, api):
    suggestions.set_enabled(False)
    chat = Open(api, "claudy")
    assert "--prompt-suggestions" not in json.loads(claude.lines("argv")[-1])
    api("PUT", "/api/v1/settings", {"suggestions": True})
    time.sleep(0.2)
    assert claude.pauses() == [] and chat.info["capabilities"]["suggestions"] is True


def test_names_still_come(tau, api, monkeypatch):
    """Waiting for a session's name and for a suggestion go on side by side."""
    monkeypatch.setattr(chat_module, "NAME_EVERY", 0.05)
    chat = Open(api, "demo")
    api("POST", f"{chat.path}/messages", {"text": "hi"})
    wait_for(lambda: {"title", "suggestion"} <= {e["type"] for e in chat.chat.events})
