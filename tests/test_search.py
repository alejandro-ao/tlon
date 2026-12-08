"""Search: the index of tlon's conversations, queries, ranking, renaming, and the routes."""

import http.client
import json
import os
import sqlite3
import threading

import pytest

from tests.test_cli import make_agent
from tests.test_threads import assistant, call, chain, result, user
from tlon import cli, registry, runs, search, server

TOKEN = "secret-token"
DAY = 86400


@pytest.fixture
def home(tmp_path, monkeypatch):
    """HOME (where harnesses keep sessions) in the temp dir, and an agent `demo`."""
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("TAU_HOME", raising=False)
    registry.add(make_agent(tmp_path / "a"))
    return tmp_path / "user"


@pytest.fixture
def api(home):
    """A server; returns `request(method, path, body=None, token=TOKEN)` → (status, json)."""
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def request(method, path, body=None, token=TOKEN):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        headers = {"Host": f"127.0.0.1:{port}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        return res.status, (json.loads(raw) if raw else None)

    yield request
    srv.shutdown()
    srv.server_close()


def write(file, entries):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("\n".join(json.dumps(e) for e in entries))
    return file


def tau_file(home, session_id):
    return home / ".tau" / "sessions" / "agents-demo" / f"{session_id}.jsonl"


def record(session_id, mode="chat", job=None, prompt=None, code=0, agent="demo",
           harness="tau", run_id=None):
    run_id = run_id or f"run-{session_id}"
    fields = {k: v for k, v in {"job": job, "prompt": prompt}.items() if v}
    runs.start(run_id, agent=agent, harness=harness, session_id=session_id, mode=mode, **fields)
    runs.end(run_id, code)
    return run_id


def tau(home, session_id, *items, shift=0, **run):
    """A Tau session recorded by a tlon run; items are (seconds, message) from 2026-12-04."""
    entries = chain(*((ts + shift, m) for ts, m in items))
    write(tau_file(home, session_id), entries)
    return record(session_id, **run)


CHAT = (
    (0, user("what can we post about today?")),
    (5, assistant(call("c1", "bash", command="ls drafts", description="Listing drafts"))),
    (6, result("c1", "bash", "caching.md\nminimax.md", {"exit_code": 0})),
    (7, assistant(call("c2", "read", path="drafts/caching.md"))),
    (8, result("c2", "read", "Prompt caching secret sauce")),
    (9, assistant(call("c3", "write", path="drafts/new.md", content="fresh caching words"))),
    (10, result("c3", "write", "Wrote drafts/new.md with zebra content")),
    (11, assistant({"type": "text", "text": "Two good options: caching or MiniMax."},
                   stop="stop")),
    (60, user("go with caching, but make it shorter")),
    (61, assistant({"type": "text", "text": "Checking the draft first."},
                   call("c4", "bash", command="wc -w drafts/caching.md",
                        description="Counting words"))),
    (62, result("c4", "bash", "812 drafts/caching.md shorter", {"exit_code": 0})),
    (70, assistant({"type": "text", "text": "Done. I made it shorter: 4 posts instead of 7."},
                   stop="stop")),
)


def ids(found):
    return [(r["session_id"], r["piece"]) for r in found["results"]]


def test_indexes_tau_pi_and_claude_sessions_by_turn(home):
    tau(home, "s-tau", *CHAT)
    pi_file = home / ".pi" / "agent" / "sessions" / "agents-demo" / "2026-12-06_s-pi.jsonl"
    write(pi_file, [
        {"type": "session", "id": "p0", "timestamp": "2026-12-06T10:00:00Z"},
        {"type": "message", "id": "p1", "parentId": "p0", "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "pi question"}]}},
        {"type": "message", "id": "p2", "parentId": "p1", "timestamp": "2026-12-06T10:00:02Z",
         "message": assistant({"type": "text", "text": "pi answer"}, stop="stop")},
    ])
    record("s-pi", harness="pi", mode="run", prompt="pi question")
    claude_file = home / ".claude" / "projects" / "agents-demo" / "s-claude.jsonl"
    write(claude_file, [
        {"type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-12-06T10:00:00Z",
         "message": {"role": "user", "content": "claude question"}},
        {"type": "assistant", "uuid": "a1", "parentUuid": "u1",
         "timestamp": "2026-12-06T10:00:05Z",
         "message": {"id": "m1", "role": "assistant", "stop_reason": "end_turn",
                     "content": [{"type": "text", "text": "claude answer"}]}},
    ])
    record("s-claude", harness="claude", mode="run", job="dream", prompt="Dream.")

    found = search.search("answer")
    assert sorted(ids(found)) == [("s-claude", "reply"), ("s-pi", "reply")]
    assert found["engine"] == "fts5" and found["total_conversations"] == 2
    claude = next(r for r in found["results"] if r["session_id"] == "s-claude")
    assert (claude["kind"], claude["job"], claude["title"], claude["agent"]) == (
        "run", "dream", "Dream.", "demo")
    assert claude["run_id"] == "run-s-claude" and claude["turn"] == 0

    # Turns are indexes into the thread's `turns`, and item ids find the piece in it.
    found = search.search("shorter")
    assert {(r["piece"], r["turn"]) for r in found["results"]} == {("user", 1), ("reply", 1)}
    assert found["tool_output_matches"] == 1
    turns = server.thread("s-tau")["turns"]
    for hit in found["results"]:
        turn = turns[hit["turn"]]
        assert hit["item_id"] in (turn["user"]["id"], turn["reply"]["id"])
    (tool,) = search.search("counting")["results"]
    assert (tool["piece"], tool["call_id"], tool["tool_title"]) == ("tool", "c4",
                                                                    "Counting words")
    assert any(w.get("call_id") == "c4" for w in turns[tool["turn"]]["work"])
    (note,) = search.search("checking the draft")["results"]
    assert note["piece"] == "note"
    (title,) = search.search("today")["title_matches"]
    assert title["title"] == "what can we post about today?" and title["kind"] == "chat"


def test_only_sessions_tlon_recorded_are_indexed(home):
    write(tau_file(home, "stranger"), chain((0, user("secret stranger words"))))
    tau(home, "mine", (0, user("my own words")))
    assert search.search("stranger")["total_messages"] == 0
    assert search.search("words")["total_messages"] == 1
    with sqlite3.connect(search.db_file()) as db:
        assert {r[0] for r in db.execute("SELECT session_id FROM sessions")} == {"mine"}


def test_reindexes_only_changed_sessions_and_drops_vanished_ones(home, monkeypatch):
    tau(home, "one", (0, user("alpha message")))
    tau(home, "two", (0, user("beta message")))
    read = []
    real = search._read
    monkeypatch.setattr(search, "_read", lambda file, *a: read.append(file.stem) or real(file, *a))
    assert search.search("message")["total_messages"] == 2
    assert sorted(read) == ["one", "two"]

    read.clear()
    assert search.search("message")["total_messages"] == 2
    assert read == []  # nothing changed: nothing parsed

    write(tau_file(home, "one"), chain((0, user("alpha message")), (1, user("gamma update"))))
    assert search.search("gamma")["total_messages"] == 1
    assert read == ["one"]

    tau_file(home, "two").unlink()
    assert search.search("beta")["total_messages"] == 0
    assert search.search("message")["total_messages"] == 1

    # A session no longer in the run history is forgotten.
    lines = runs._file().read_text().splitlines()
    runs._file().write_text("".join(f"{line}\n" for line in lines if '"one"' not in line))
    assert search.search("gamma")["total_messages"] == 0
    with sqlite3.connect(search.db_file()) as db:
        assert {r[0] for r in db.execute("SELECT session_id FROM sessions")} == {"two"}


def test_filters(home, tmp_path):
    tau(home, "chat", *CHAT)
    tau(home, "job", (0, user("Dream about caching.")),
        (5, assistant({"type": "text", "text": "Merged caching notes."}, stop="stop")),
        shift=10 * DAY, mode="run", job="dream", prompt="Dream about caching.", code=1)
    other = make_agent(tmp_path / "b", 'name = "other"\ncontext = ["MISSION.md"]\n')
    registry.add(other)
    tau(home, "elsewhere", (0, user("caching elsewhere")), agent="other")

    def sessions(q):
        return sorted({r["session_id"] for r in search.search(q, limit=100)["results"]})

    assert sessions("caching") == ["chat", "elsewhere", "job"]
    assert sessions("caching agent:other") == ["elsewhere"]
    assert sessions("caching agent:nobody") == []
    assert search.search("caching", agent="demo")["filters"] == {"agent": "demo"}
    assert sessions("caching kind:chat") == ["chat", "elsewhere"]
    assert sessions("caching kind:run") == ["job"]
    assert sessions("caching is:failed") == ["job"]
    assert sessions("caching after:2026-12-10") == ["job"]
    assert sessions("caching before:2026-12-10") == ["chat", "elsewhere"]
    pieces = {r["piece"] for r in search.search("caching from:me", limit=100)["results"]}
    assert pieces == {"user"}
    pieces = {r["piece"] for r in search.search("caching from:agent", limit=100)["results"]}
    assert pieces == {"reply", "tool"}
    assert search.search("caching from:me")["title_matches"] == []

    # Tool output: left out unless asked for, but counted.
    found = search.search("drafts")
    assert {r["piece"] for r in found["results"]} == {"tool"}
    assert found["tool_output_matches"] == 1
    found = search.search("drafts in:tools")
    assert {r["piece"] for r in found["results"]} == {"tool", "tool_output"}
    assert found["filters"] == {"in": "tools"}

    # Filters alone list the newest matching pieces.
    found = search.search("from:me kind:run")
    assert [r["snippet"] for r in found["results"]] == ["Dream about caching."]

    for bad in ("after:yesterday", "before:2026-13-01", "from:bob", "is:open", "kind:x",
                "in:files"):
        with pytest.raises(search.QueryError):
            search.search(f"caching {bad}")
    # Unknown filters are text.
    assert search.parse("foo:bar").terms[0].words == ["foo", "bar"]


def test_phrases_prefixes_and_awkward_input(home):
    tau(home, "s", *CHAT)
    assert search.search('"make it shorter"')["total_messages"] == 1
    assert search.search('"shorter it make"')["total_messages"] == 0
    assert search.search("shor")["total_messages"] == 2  # the word being typed
    assert search.search("shor ")["total_messages"] == 0
    for text in ('"', '""', '"unclosed', "*", "-", ":", "(", ")", "a:", "NEAR", "AND",
                 "OR NOT", "caching AND", "NEAR(caching shorter)", "^caching", "caching*",
                 "col:caching", "{caching}", "-caching", "caching -shorter", "'", "\\", "%",
                 "_", "caching:", "title:shorter", "from:", "agent:", "😀", "c++",
                 "drafts/caching.md", "x" * 500):
        found = search.search(text)
        assert found["total_messages"] >= 0, text
    assert search.search("NEAR(caching shorter)")["total_messages"] == 0
    assert search.search("-shorter")["total_messages"] == 2
    assert search.search("")["results"] == [] and search.search("  ")["total_messages"] == 0


def test_read_write_and_image_outputs_are_not_indexed(home):
    tau(home, "s", *CHAT, (100, user("show the chart")),
        (101, assistant(call("c9", "screenshot", target="chart"))),
        (102, result("c9", "screenshot", "zebrapixel", image=True)),
        (103, assistant({"type": "text", "text": "ok"}, stop="stop")))
    assert search.search("secret sauce in:tools")["total_messages"] == 0  # a read's output
    assert search.search("zebra in:tools")["total_messages"] == 0  # a write's output
    assert search.search("zebrapixel in:tools")["total_messages"] == 0  # an image
    found = search.search("caching.md in:tools")
    assert ("s", "tool_output") in ids(found) and ("s", "tool") in ids(found)


def test_long_tool_output_keeps_its_start_and_end(home):
    big = "headword " + "filler " * 2000 + "middleword " + "filler " * 2000 + "tailword"
    tau(home, "s", (0, user("go")),
        (1, assistant(call("c1", "bash", command="cat big", description="Reading"))),
        (2, result("c1", "bash", big, {"exit_code": 0})),
        (3, assistant({"type": "text", "text": "ok"}, stop="stop")))
    assert search.search("headword in:tools")["total_messages"] == 1
    assert search.search("tailword in:tools")["total_messages"] == 1
    assert search.search("middleword in:tools")["total_messages"] == 0


def test_snippets_and_highlights():
    terms = search.parse("shorter").terms
    text, marks = search.snippet("Done. I made it  shorter:\n4 posts.", terms)
    assert text == "Done. I made it shorter: 4 posts."
    assert [text[a:b] for a, b in marks] == ["shorter"]

    long = "word " * 100 + "needle in the haystack " + "word " * 100
    text, marks = search.snippet(long, search.parse('"needle in the"').terms)
    assert text.startswith("…") and text.endswith("…") and len(text) <= 162
    assert [text[a:b] for a, b in marks] == ["needle in the"]

    # Offsets count UTF-16 code units, the way JavaScript slices strings.
    text, marks = search.snippet("🎉 café Shorter", search.parse("cafe short").terms)
    units = text.encode("utf-16-le")
    assert [units[a * 2:b * 2].decode("utf-16-le") for a, b in marks] == ["café", "Shorter"]
    assert marks == [[3, 7], [8, 15]]


def test_rename_round_trip(api):
    tau(search.paths.home().parent / "user", "s1", *CHAT)
    record("s2", mode="run", prompt="write the newsletter")

    code, data = api("PATCH", "/api/v1/threads/s1", {"title": "  Caching   thread\n"})
    assert code == 200 and data == {"session_id": "s1", "agent": "demo",
                                    "title": "Caching thread", "title_is_custom": True}
    code, listed = api("GET", "/api/v1/agents/demo/threads")
    assert {t["session_id"]: (t["title"], t["title_is_custom"]) for t in listed} == {
        "s1": ("Caching thread", True), "s2": ("write the newsletter", False)}
    code, data = api("GET", "/api/v1/threads/s1?steps=0")
    assert (data["title"], data["title_is_custom"]) == ("Caching thread", True)
    code, data = api("GET", "/api/v1/search?q=thread")
    assert [t["session_id"] for t in data["title_matches"]] == ["s1"]
    assert data["title_matches"][0]["title_highlights"] == [[8, 14]]
    assert data["results"] == []
    code, data = api("GET", "/api/v1/search?q=shorter")
    assert {r["title"] for r in data["results"]} == {"Caching thread"}
    assert json.loads((search.paths.home() / "titles.json").read_text()) == {
        "s1": "Caching thread"}

    code, data = api("PATCH", "/api/v1/threads/s1", {"title": ""})
    assert data["title"] == "what can we post about today?" and not data["title_is_custom"]
    code, data = api("GET", "/api/v1/search?q=thread")
    assert data["title_matches"] == []
    assert api("PATCH", "/api/v1/threads/s1", {"title": None})[0] == 200

    assert api("PATCH", "/api/v1/threads/s1", {"title": "x" * 201})[0] == 400
    assert api("PATCH", "/api/v1/threads/s1", {"title": 5})[0] == 400
    assert api("PATCH", "/api/v1/threads/s1", {})[0] == 400
    assert api("PATCH", "/api/v1/threads/nope", {"title": "x"})[0] == 404
    assert api("PATCH", "/api/v1/threads/s1", {"title": "x"}, token=None)[0] == 401


def test_a_title_match_beats_message_matches(home):
    tau(home, "busy", (0, user("pelican pelican pelican pelican")),
        (1, assistant({"type": "text", "text": "pelican pelican"}, stop="stop")),
        prompt="bird report", mode="run")
    tau(home, "named", (0, user("something about birds")),
        (1, assistant({"type": "text", "text": "a pelican, once"}, stop="stop")))
    search.titles.rename("named", "Pelican plans")
    found = search.search("pelican", group="conversation")
    assert [r["session_id"] for r in found["results"]] == ["named", "busy"]
    named, busy = found["results"]
    assert named["title_match"] and named["title_highlights"] == [[0, 7]]
    assert named["matches"] == 1 and named["hits"][0]["piece"] == "reply"
    assert not busy["title_match"] and busy["matches"] == 2
    assert [h["piece"] for h in busy["hits"]] == ["user", "reply"]  # in the order said
    found = search.search("pelican")
    assert [t["session_id"] for t in found["title_matches"]] == ["named"]
    # Your words rank above the agent's.
    assert [(r["session_id"], r["piece"]) for r in found["results"]] == [
        ("busy", "user"), ("busy", "reply"), ("named", "reply")]


def test_conversation_mode_groups_hits(home):
    tau(home, "s", *CHAT)
    tau(home, "t", (0, user("shorter please")), shift=DAY)
    found = search.search("shorter", group="conversation", limit=1)
    assert found["total_messages"] == 3 and found["total_conversations"] == 2
    (conv,) = found["results"]
    assert conv["matches"] == len(conv["hits"]) or conv["matches"] > 0
    assert set(conv) >= {"session_id", "agent", "title", "kind", "job", "last_at", "matches",
                         "hits", "title_match", "title_highlights"}
    for hit in conv["hits"]:
        assert set(hit) >= {"turn", "piece", "call_id", "at", "snippet", "highlights",
                            "run_id"}
    page2 = search.search("shorter", group="conversation", limit=1, offset=1)
    assert page2["results"][0]["session_id"] != conv["session_id"]
    with pytest.raises(search.QueryError):
        search.search("x", group="nope")


def test_like_fallback(home, monkeypatch):
    monkeypatch.setattr(search, "fts5_available", lambda: False)
    tau(home, "s", *CHAT)
    found = search.search("shorter")
    assert found["engine"] == "like"
    assert {r["piece"] for r in found["results"]} == {"user", "reply"}
    assert found["tool_output_matches"] == 1
    assert search.search('"make it shorter"')["total_messages"] == 1
    assert search.search('"shorter it make"')["total_messages"] == 0
    assert search.search("100%")["total_messages"] == 0
    assert search.search("NEAR(")["total_messages"] == 0
    assert search.search("today")["title_matches"][0]["session_id"] == "s"
    found = search.search("shorter", group="conversation")
    assert found["results"][0]["hits"][0]["highlights"]


def test_index_rebuilds_on_schema_change(home, monkeypatch):
    tau(home, "s", *CHAT)
    assert search.search("shorter")["total_messages"] == 2
    with sqlite3.connect(search.db_file()) as db:
        db.execute("UPDATE meta SET value = 'old' WHERE key = 'version'")
    assert search.search("shorter")["total_messages"] == 2
    search.db_file().write_bytes(b"not a database at all" * 100)
    for suffix in ("-wal", "-shm"):
        search.db_file().with_name(search.db_file().name + suffix).unlink(missing_ok=True)
    assert search.search("shorter")["total_messages"] == 2


def test_search_route_and_jumping_to_a_turn(api):
    home = search.paths.home().parent / "user"
    tau(home, "s", *CHAT, (200, user("third")),
        (201, assistant({"type": "text", "text": "3"}, stop="stop")),
        (300, user("fourth")), (301, assistant({"type": "text", "text": "4"}, stop="stop")),
        (400, user("fifth")), (401, assistant({"type": "text", "text": "5"}, stop="stop")))
    code, data = api("GET", "/api/v1/search?q=shorter&limit=1")
    assert code == 200 and data["total_messages"] == 2 and len(data["results"]) == 1
    assert set(data) >= {"query", "total_messages", "total_conversations",
                         "tool_output_matches", "took_ms", "results", "title_matches"}
    hit = data["results"][0]
    assert set(hit) >= {"session_id", "agent", "title", "kind", "job", "run_id", "turn",
                        "piece", "call_id", "at", "snippet", "highlights"}
    code, data = api("GET", "/api/v1/search?q=fifth&group=conversation")
    assert data["results"][0]["hits"][0]["turn"] == 4

    code, data = api("GET", "/api/v1/threads/s?around_turn=4&steps=0")
    assert (data["from_turn"], data["to_turn"], data["turn_total"]) == (2, 5, 5)
    assert [t["index"] for t in data["turns"]] == [2, 3, 4]
    code, data = api("GET", "/api/v1/threads/s?around_turn=0&steps=0")
    assert [t["index"] for t in data["turns"]] == [0, 1, 2]
    code, data = api("GET", "/api/v1/threads/s?from_turn=0&to_turn=2&steps=0")
    assert [t["index"] for t in data["turns"]] == [0, 1] and data["to_turn"] == 2
    code, data = api("GET", "/api/v1/threads/s?from_turn=3&steps=0")
    assert [t["index"] for t in data["turns"]] == [3, 4] and data["to_turn"] == 5

    assert api("GET", "/api/v1/search?q=after:soon")[0] == 400
    assert api("GET", "/api/v1/search?q=x&group=all")[0] == 400
    assert api("GET", "/api/v1/search?q=x&limit=0")[0] == 400
    assert api("GET", '/api/v1/search?q=%22%2A%28NEAR%3A-')[0] == 200
    assert api("GET", "/api/v1/search?q=shorter", token=None)[0] == 401
    assert api("GET", "/api/v1/search?q=shorter", token="wrong")[0] == 401


def test_concurrent_searches(api):
    home = search.paths.home().parent / "user"
    for n in range(8):
        tau(home, f"s{n}", *CHAT, shift=n)
    results, errors = [], []

    def go(n):
        try:
            results.append(api("GET", f"/api/v1/search?q=shorter&group="
                                f"{'conversation' if n % 2 else 'message'}"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=go, args=(n,)) for n in range(12)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert not errors and len(results) == 12
    assert all(code == 200 and data["total_messages"] == 16 for code, data in results)


def test_cli_search(home, capsys):
    tau(home, "s", *CHAT)
    assert cli.main(["search", "shorter"]) == 0
    out = capsys.readouterr().out
    assert "you    go with caching, but make it shorter" in out
    assert "2 messages in 1 conversation" in out and "+ 1 match in tool output" in out
    assert cli.main(["search", "shorter", "--json", "--agent", "demo"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["filters"] == {"agent": "demo"} and data["total_messages"] == 2
    assert cli.main(["search", "nothing-like-this"]) == 0
    assert "no matches" in capsys.readouterr().out
    assert cli.main(["search", "x", "after:nope"]) == 1
    assert os.environ["TLON_HOME"] in str(search.db_file())
