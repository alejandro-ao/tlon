"""Automatic chat titles: the name Tau gives a session after its first message (`sessionName`
in `get_state`), as a chat hears it, else as Tau's session index keeps it. A fake `tau` plays
Tau's RPC (see `FAKE_RPC`), with temporary HOME, TLON_HOME and TAU_HOME."""

import json

import pytest

from tests.test_chat import api, fake_rpc_tau  # noqa: F401 (the `api` fixture)
from tests.test_cli import make_agent
from tlon import chat, harnesses, registry, runs, search


@pytest.fixture
def tau(tmp_path, monkeypatch, api):  # noqa: F811
    """A Tau agent `demo`, a fake tau and a temporary TAU_HOME; returns the fake's argv file."""
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau-home"))
    monkeypatch.setattr(chat, "NAME_EVERY", 0.1)
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    return argv


def new_chat(api, **body) -> str:  # noqa: F811
    code, opened = api("POST", "/api/v1/agents/demo/chats", body)
    assert code == 201, opened
    return opened["chat_id"]


def say(api, cid, text, **extra):  # noqa: F811
    code, data = api("POST", f"/api/v1/chats/{cid}/messages", {"text": text, **extra})
    assert code == 200, data
    return data


def thread_of(api, session_id="fake-sess"):  # noqa: F811
    listed = api("GET", "/api/v1/agents/demo/threads")[1]
    return next(t for t in listed if t["session_id"] == session_id)


def titled(api, cid) -> list[str]:  # noqa: F811
    return [e["title"] for e in api.chats.get(cid).events if e["type"] == "title"]


def save_session(session_id, text="earlier", title=None):
    """A Tau session file with one message of yours, and its index entry (Tau's name)."""
    folder = harnesses.tau_home() / "sessions" / "home-a-123456"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.jsonl").write_text(json.dumps(
        {"id": "e1", "parent_id": None, "type": "message", "timestamp": 1,
         "message": {"role": "user", "content": text}}) + "\n")
    with (folder / "index.jsonl").open("a") as index:
        index.write(json.dumps({"id": session_id, "title": title, "cwd": "/x"}) + "\n")


def test_first_message_takes_taus_name(tau, api):  # noqa: F811
    cid = new_chat(api)
    assert api("GET", "/api/v1/agents/demo/threads")[1] == []  # nothing said yet: not listed
    say(api, cid, "How do I cache prompts?")
    assert thread_of(api)["session_id"] == "fake-sess"  # listed once it holds a message
    seen = api.events(cid, lambda e: e["type"] == "title")
    assert seen[-1]["title"] == "Fake chat title"
    kinds = [e["type"] for e in seen]
    assert kinds.index("title") > kinds.index("busy")

    # Lists, the thread, search and the run history have it; it's automatic.
    listed = thread_of(api)
    assert (listed["title"], listed["title_is_custom"], listed["title_source"]) == \
        ("Fake chat title", False, "model")
    one = api("GET", "/api/v1/threads/fake-sess?with_steps=0")[1]
    assert (one["title"], one["title_source"]) == ("Fake chat title", "model")
    assert search.search("fake")["title_matches"][0]["title"] == "Fake chat title"
    assert runs.history()[0]["model_title"] == "Fake chat title"

    # Only once: a later message sends no second event.
    api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    say(api, cid, "and another thing")
    chat.wait_for_names()
    assert titled(api, cid) == ["Fake chat title"]

    # A rename wins; resetting it goes back to Tau's name.
    assert api("PATCH", "/api/v1/threads/fake-sess", {"title": "Mine"})[1]["title_source"] == \
        "custom"
    assert thread_of(api)["title"] == "Mine"
    reset = api("PATCH", "/api/v1/threads/fake-sess", {"title": ""})[1]
    assert (reset["title"], reset["title_source"]) == ("Fake chat title", "model")


def test_a_name_that_comes_late_is_waited_for(tau, api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_TAU_NAME_DELAY", "0.6")
    cid = new_chat(api)
    say(api, cid, "hi")
    assert api.events(cid, lambda e: e["type"] == "title")[-1]["title"] == "Fake chat title"


def test_no_name_ever(tau, api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_TAU_NAME", "none")
    monkeypatch.setattr(chat, "NAME_WAIT", 0.5)
    cid = new_chat(api)
    say(api, cid, "hi")
    chat.wait_for_names()
    assert titled(api, cid) == []
    assert thread_of(api)["title_source"] == "job"  # as before (the fake saves no session)
    assert not any(r.get("model_title") for r in runs.history())


def test_a_custom_title_wins(tau, api):  # noqa: F811
    # Named before the first message: tlon doesn't wait for Tau's name.
    cid = new_chat(api)
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "Named first"})
    say(api, cid, "hello")
    chat.wait_for_names()
    assert titled(api, cid) == [] and thread_of(api)["title"] == "Named first"
    assert not any(r.get("model_title") for r in runs.history())


def test_a_rename_before_the_name_arrives_wins(tau, api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_TAU_NAME_DELAY", "0.8")
    cid = new_chat(api)
    say(api, cid, "hello")
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "Renamed meanwhile"})
    chat.wait_for_names()
    assert titled(api, cid) == []
    listed = thread_of(api)
    assert (listed["title"], listed["title_source"]) == ("Renamed meanwhile", "custom")
    assert not any(r.get("model_title") for r in runs.history())


def test_auto_title_false(tau, api):  # noqa: F811
    cid = new_chat(api)
    assert api("POST", f"/api/v1/chats/{cid}/messages",
               {"text": "hi", "auto_title": "no"})[0] == 400
    say(api, cid, "hello there", auto_title=False)
    api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    chat.wait_for_names()
    assert titled(api, cid) == []
    assert runs.history()[0]["auto_title"] is False
    # Tau names its own session anyway: tlon still doesn't use that name.
    save_session("fake-sess", "hello there", title="Fake chat title")
    listed = thread_of(api)
    assert (listed["title"], listed["title_source"]) == ("hello there", "message")


def test_a_resumed_conversation_with_turns_is_not_renamed(tau, api):  # noqa: F811
    runs.start("old", agent="demo", harness="tau", session_id="sess-1", mode="chat")
    runs.end("old", 0)
    save_session("sess-1", "earlier", title="Earlier work")
    # Older conversations show the name in Tau's index.
    listed = thread_of(api, "sess-1")
    assert (listed["title"], listed["title_source"]) == ("Earlier work", "model")
    cid = new_chat(api, session_id="sess-1")
    say(api, cid, "more")
    chat.wait_for_names()
    assert titled(api, cid) == []


def test_a_resumed_session_whose_file_is_gone_counts_as_having_turns(tau, api):  # noqa: F811
    runs.start("old", agent="demo", harness="tau", session_id="sess-2", mode="chat")
    runs.end("old", 0)
    cid = new_chat(api, session_id="sess-2")
    say(api, cid, "more")
    chat.wait_for_names()
    assert titled(api, cid) == []


def test_a_resumed_session_with_no_turns_is_named(tau, api):  # noqa: F811
    folder = harnesses.tau_home() / "sessions" / "home-a-123456"
    folder.mkdir(parents=True)
    (folder / "sess-3.jsonl").write_text("")  # opened once, nothing said
    runs.start("old", agent="demo", harness="tau", session_id="sess-3", mode="chat")
    runs.end("old", 0)
    cid = new_chat(api, session_id="sess-3")
    say(api, cid, "first words")
    assert api.events(cid, lambda e: e["type"] == "title")[-1]["title"] == "Fake chat title"


def test_tau_index_names(tmp_path, monkeypatch):
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau"))
    folder = harnesses.tau_home() / "sessions" / "p-1"
    folder.mkdir(parents=True)
    (folder / "s1.jsonl").write_text("")
    (folder / "index.jsonl").write_text(
        json.dumps({"id": "s1", "title": "Prompt caching"}) + "\n"
        + "not json\n" + json.dumps({"id": "s2", "title": None}) + "\n")
    tau = harnesses.Tau()
    assert tau.session_name("s1") == "Prompt caching"
    assert tau.session_name("s2") is None and tau.session_name("nope") is None
    assert harnesses.Pi().session_name("s1") is None
