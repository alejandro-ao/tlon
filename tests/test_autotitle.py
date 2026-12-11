"""Automatic chat titles: a fake `tau` answers the `--print` title call (see `FAKE_RPC`), with
temporary HOME, TLON_HOME and TAU_HOME; nothing touches the real ~/.tlon or ~/.tau."""

import json
import subprocess
import threading

import pytest

from tests.test_chat import api, fake_rpc_tau  # noqa: F401 (the `api` fixture)
from tests.test_cli import make_agent
from tlon import autotitle, harnesses, paths, registry, runs, search


@pytest.fixture
def tau(tmp_path, monkeypatch, api):  # noqa: F811
    """A Tau agent `demo`, a fake tau and a temporary TAU_HOME; returns the fake's folder."""
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau-home"))
    fake_rpc_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))
    return tmp_path / "bin"


def calls(bin_dir) -> list[dict]:
    log = bin_dir / "tau.print"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def project():
    return autotitle.project_dir(autotitle.folder())


def new_chat(api) -> str:  # noqa: F811
    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    assert code == 201, chat
    return chat["chat_id"]


def say(api, cid, text, **extra):  # noqa: F811
    code, data = api("POST", f"/api/v1/chats/{cid}/messages", {"text": text, **extra})
    assert code == 200, data
    return data


def thread_of(api, session_id="fake-sess"):  # noqa: F811
    listed = api("GET", "/api/v1/agents/demo/threads")[1]
    return next(t for t in listed if t["session_id"] == session_id)


def test_first_message_names_the_chat(tau, api):  # noqa: F811
    cid = new_chat(api)
    assert thread_of(api)["title_source"] == "job"  # nothing said yet: "chat"
    say(api, cid, "How do I cache prompts?\nwith Tau")
    seen = api.events(cid, lambda e: e["type"] == "title")
    assert seen[-1]["title"] == "Fake chat title"
    autotitle.wait()

    # The call: the chat's model, its lowest thinking level, the message on stdin.
    [call] = calls(tau)
    args = call["args"]
    assert call["stdin"] == "How do I cache prompts?\nwith Tau"
    assert args[:3] == ["--print", "--mode", "json"]
    for flag, value in {"--provider": "openai", "--model": "gpt-test", "--thinking": "off",
                        "--cwd": str(autotitle.folder())}.items():
        assert args[args.index(flag) + 1] == value
    assert "--no-extensions" in args and "--no-approve" in args
    assert args[args.index("--session-id") + 1].startswith("tlon-title-")
    prompt = args[args.index("--system-prompt") + 1]
    assert "3 to 6 words" in open(prompt).read()

    # Lists, the thread, search and the export name use it; it's automatic.
    listed = thread_of(api)
    assert listed["title"] == "Fake chat title"
    assert (listed["title_is_custom"], listed["title_source"]) == (False, "model")
    one = api("GET", "/api/v1/threads/fake-sess?with_steps=0")[1]
    assert (one["title"], one["title_source"]) == ("Fake chat title", "model")
    assert search.search("fake")["title_matches"][0]["title"] == "Fake chat title"
    assert runs.history()[0]["model_title"] == "Fake chat title"

    # Only the first message: no second call.
    api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    say(api, cid, "and another thing")
    autotitle.wait()
    assert len(calls(tau)) == 1

    # A rename wins; resetting it goes back to the model's title.
    assert api("PATCH", "/api/v1/threads/fake-sess", {"title": "Mine"})[1]["title_source"] == \
        "custom"
    assert thread_of(api)["title"] == "Mine"
    reset = api("PATCH", "/api/v1/threads/fake-sess", {"title": ""})[1]
    assert (reset["title"], reset["title_source"]) == ("Fake chat title", "model")


def test_title_calls_leave_no_session_and_no_git_changes(tau, api):  # noqa: F811
    say(api, new_chat(api), "hello")
    autotitle.wait()
    assert calls(tau)
    folder = project()
    assert folder.is_dir()  # Tau's project for the titles folder, and nothing else in it
    assert [p.name for p in folder.iterdir()] == ["index.jsonl"]
    assert folder.joinpath("index.jsonl").read_text() == ""
    # No agent's history shows it: the only Tau project is the titles folder's.
    assert [p.name for p in (harnesses.tau_home() / "sessions").iterdir()] == [folder.name]
    status = subprocess.run(["git", "status", "--porcelain"], cwd=paths.home(),
                            capture_output=True, text=True)
    assert status.stdout == ""


def test_cleaning_touches_only_title_sessions_of_the_titles_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "tau-home"))
    folder = autotitle.folder()
    folder.mkdir(parents=True)
    mine = autotitle.project_dir(folder)
    mine.mkdir(parents=True)
    other = harnesses.tau_home() / "sessions" / "home-agents-demo-abc123"
    other.mkdir()
    cwd = str(folder.resolve())
    records = [{"id": "tlon-title-1", "cwd": cwd}, {"id": "keep-me", "cwd": cwd},
               {"id": "tlon-title-2", "cwd": "/elsewhere"}]
    (mine / "index.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    for name in ("tlon-title-1.jsonl", ".tlon-title-1.jsonl.lock", "keep-me.jsonl",
                 "tlon-title-9.jsonl"):  # 9: a killed call's, never indexed
        (mine / name).write_text("x")
    (other / "tlon-title-1.jsonl").write_text("x")
    (other / "index.jsonl").write_text(json.dumps({"id": "tlon-title-1", "cwd": cwd}) + "\n")

    assert autotitle.clean_sessions(folder) == ["tlon-title-1"]
    assert sorted(p.name for p in mine.iterdir()) == ["index.jsonl", "keep-me.jsonl"]
    kept = [json.loads(x)["id"] for x in (mine / "index.jsonl").read_text().splitlines()]
    assert kept == ["keep-me", "tlon-title-2"]
    assert (other / "tlon-title-1.jsonl").exists()  # another project: untouched
    assert "tlon-title-1" in (other / "index.jsonl").read_text()


def test_project_dir_matches_taus_naming(tmp_path, monkeypatch):
    monkeypatch.setenv("TAU_HOME", str(tmp_path / "t"))
    monkeypatch.setenv("HOME", str(tmp_path))
    def digest(path):
        return autotitle.sha256(str(path.resolve()).encode()).hexdigest()[:6]

    short = tmp_path / "My Notes"
    assert autotitle.project_dir(short).name == f"home-my-notes-{digest(short)}"
    deep = tmp_path / ("a" * 40) / ("B" * 40) / ".cache" / "titles"  # over 72: its end
    assert autotitle.project_dir(deep).name == f"{'b' * 40}-cache-titles-{digest(deep)}"


def test_a_custom_title_wins(tau, api, monkeypatch):  # noqa: F811
    cid = new_chat(api)
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "Named first"})
    say(api, cid, "hello")
    autotitle.wait()
    assert calls(tau) == []

    # Renamed while the call runs: the rename stays, and no title event comes.
    api("PATCH", "/api/v1/threads/fake-sess", {"title": ""})
    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    cid2 = chat["chat_id"]
    monkeypatch.setenv("FAKE_TAU_TITLE_DELAY", "1")
    started = threading.Event()
    real = autotitle.generate

    def slow(*args):
        started.set()
        return real(*args)

    monkeypatch.setattr(autotitle, "generate", slow)
    say(api, cid2, "a new one")  # (the fake's chats all say session `fake-sess`)
    assert started.wait(5)
    api("PATCH", "/api/v1/threads/fake-sess", {"title": "Renamed meanwhile"})
    autotitle.wait()
    assert len(calls(tau)) == 1
    assert thread_of(api)["title"] == "Renamed meanwhile"
    assert not any(r.get("model_title") for r in runs.history())
    assert not [e for e in api.chats.get(cid2).events if e["type"] == "title"]


def test_auto_title_false(tau, api):  # noqa: F811
    cid = new_chat(api)
    assert api("POST", f"/api/v1/chats/{cid}/messages",
               {"text": "hi", "auto_title": "no"})[0] == 400
    say(api, cid, "hello there", auto_title=False)
    autotitle.wait()
    assert calls(tau) == []
    listed = thread_of(api)
    # As before: its first message would name it (the fake saves no session, so: its mode).
    assert (listed["title"], listed["title_source"]) == ("chat", "job")
    api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    say(api, cid, "and now?")
    autotitle.wait()
    assert calls(tau) == []


def test_a_conversation_with_turns_gets_no_title(tau, api):  # noqa: F811
    runs.start("old", agent="demo", harness="tau", session_id="sess-1", mode="chat")
    runs.end("old", 0)
    saved = harnesses.tau_home() / "sessions" / "home-a-123456"
    saved.mkdir(parents=True)
    (saved / "sess-1.jsonl").write_text(json.dumps(
        {"id": "e1", "parent_id": None, "type": "message", "timestamp": 1,
         "message": {"role": "user", "content": "earlier"}}) + "\n")
    cid = api("POST", "/api/v1/agents/demo/chats", {"session_id": "sess-1"})[1]["chat_id"]
    say(api, cid, "more")
    autotitle.wait()
    assert calls(tau) == []


@pytest.mark.parametrize("problem, expected", [
    ({"FAKE_TAU_TITLE_FAIL": "1"}, "tau exited with 1: Error: provider said no"),
    ({"FAKE_TAU_TITLE": "   \n"}, "the model gave no title"),
    ({"FAKE_TAU_TITLE_DELAY": "5"}, "tau didn't answer in 0.5s"),
])
def test_failures_are_silent(tau, api, monkeypatch, problem, expected):  # noqa: F811
    for key, value in problem.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(autotitle, "TIMEOUT", 0.5)
    cid = new_chat(api)
    say(api, cid, "what's up")
    autotitle.wait()
    listed = thread_of(api)
    assert (listed["title"], listed["title_source"]) == ("chat", "job")  # as before
    log = (paths.logs_dir() / "titles.log").read_text()
    assert "fake-sess: couldn't name the chat: " + expected in log
    assert not [e for e in api.chats.get(cid).events if e["type"] == "title"]
    # Even a call killed at the timeout leaves no session behind.
    assert not list(project().glob("*tlon-title-*"))
    assert "tlon-title" not in (project() / "index.jsonl").read_text()


def test_one_title_call_at_a_time(tau, api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_TAU_TITLE_DELAY", "0.4")
    chats = [new_chat(api) for _ in range(3)]
    for cid in chats:
        say(api, cid, f"chat {cid}")
    autotitle.wait()
    assert len(calls(tau)) == 3
    assert not (tau / "tau.overlap").exists()


def test_lowest_thinking_level_and_models_without_one(tau, api, monkeypatch):  # noqa: F811
    cid = new_chat(api)
    assert api("POST", f"/api/v1/chats/{cid}/model", {"provider": "hf", "model": "qwen-test"}
               )[0] == 200
    say(api, cid, "hi")
    autotitle.wait()
    args = calls(tau)[0]["args"]
    assert "--thinking" not in args  # the model has no levels
    assert args[args.index("--provider") + 1] == "hf"

    class Chat:
        def __init__(self, levels):
            self.levels = levels

        def request(self, kind):
            return {"levels": self.levels}

    assert autotitle._lowest(Chat(["low", "minimal", "high"])) == "minimal"
    assert autotitle._lowest(Chat(["off", "low"])) == "off"
    assert autotitle._lowest(Chat([])) is None


@pytest.mark.parametrize("raw, title", [
    ("Prompt caching with Tau", "Prompt caching with Tau"),
    ('"Prompt caching with Tau."\nSecond line', "Prompt caching with Tau"),
    ("\n\n  Title: **Caché de prompts**  ", "Caché de prompts"),
    ("“Wait...”", "Wait..."),
    ("Un titre en français。", "Un titre en français"),
    ("word " * 40, ("word " * 16).strip()),
    ("", ""),
])
def test_tidy(raw, title):
    assert autotitle.tidy(raw) == title
    assert len(autotitle.tidy(raw)) <= 80
