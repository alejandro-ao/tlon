"""A chat's tools: Tau's `get_tools`, Claude Code's `init` event and `mcp_status`, how often
the conversation called each, and the `tools` event when they change."""
# ruff: noqa: F811 (the `api` fixture is imported, then taken as an argument)

import json

from tests.test_chat import (
    api,  # noqa: F401  (the fixture)
    fake_rpc_tau,
)
from tests.test_claude_chat import CLAUDE_AGENT, _until_idle, fake_claude
from tests.test_cli import make_agent
from tlon import registry

TAU_TOOLS = [
    {"name": "bash", "description": "Run a command", "source": "builtin", "extension": None},
    {"name": "read", "description": "Read a file", "source": "builtin", "extension": None},
    {"name": "web_search", "description": "Search the web", "source": "extension",
     "extension": "web"},
]


def _tau_chat(tmp_path, monkeypatch, api, tools=None):
    argv = fake_rpc_tau(tmp_path / "bin", monkeypatch)
    if tools is not None:
        (tmp_path / "bin" / "tau.tools").write_text(json.dumps(tools))
    registry.add(make_agent(tmp_path / "a"))
    code, chat = api("POST", "/api/v1/agents/demo/chats", {})
    assert code == 201, chat
    return chat, argv


def test_an_older_tau_lists_no_tools(tmp_path, monkeypatch, api):
    chat, _ = _tau_chat(tmp_path, monkeypatch, api)
    assert chat["tools"] is None and chat["mcp_servers"] is None


def test_tau_tools_with_uses_and_a_reload(tmp_path, monkeypatch, api):
    chat, _ = _tau_chat(tmp_path, monkeypatch, api, TAU_TOOLS)
    cid = chat["chat_id"]
    assert chat["mcp_servers"] is None
    assert chat["tools"] == [
        {"name": "bash", "description": "Run a command", "group": "Built in",
         "group_kind": "builtin", "used": 0},
        {"name": "read", "description": "Read a file", "group": "Built in",
         "group_kind": "builtin", "used": 0},
        {"name": "web_search", "description": "Search the web", "group": "web",
         "group_kind": "extension", "used": 0}]

    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "tool"})[0] == 200
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"])
    assert "tools" not in [e["type"] for e in seen]  # a call changes only the counts
    used = {t["name"]: t["used"] for t in api("GET", f"/api/v1/chats/{cid}")[1]["tools"]}
    assert used == {"bash": 1, "read": 0, "web_search": 0}

    # An extension turned off, then /reload: the new process lists other tools.
    (tmp_path / "bin" / "tau.tools").write_text(json.dumps(TAU_TOOLS[:2]))
    code, _ = api("POST", f"/api/v1/chats/{cid}/commands/reload", {})
    assert code == 200
    seen = api.events(cid, lambda e: e["type"] == "tools", after=seen[-1]["seq"])
    event = seen[-1]
    assert [t["name"] for t in event["tools"]] == ["bash", "read"]
    assert event["tools"][0]["used"] == 1 and event["mcp_servers"] is None

    # Nothing changed: no event.
    last = event["seq"]
    assert api("POST", f"/api/v1/chats/{cid}/commands/reload", {})[0] == 200
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})[0] == 200
    seen = api.events(cid, lambda e: e["type"] == "busy" and not e["busy"], after=last)
    assert "tools" not in [e["type"] for e in seen]


MCP = [{"name": "claude.ai Gmail", "status": "connected", "scope": "claudeai",
        "tools": [{"name": "search_threads", "annotations": {"readOnly": True}}]},
       {"name": "linear", "status": "needs-auth", "scope": "user"}]
INIT = {"tools": ["Bash", "Read", "mcp__claude_ai_Gmail__search_threads"],
        "mcp_servers": [{"name": "claude.ai Gmail", "status": "connected"},
                        {"name": "linear", "status": "needs-auth"}],
        "model": "claude-sonnet-test", "permissionMode": "bypassPermissions"}


def _claude_chat(tmp_path, monkeypatch, api, body=None, fresh=True):
    if fresh:
        fake_claude(tmp_path / "bin", monkeypatch)
        registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    code, chat = api("POST", "/api/v1/agents/claudy/chats", body or {})
    assert code == 201, chat
    return chat


def _tools(chat_or_event) -> list[tuple]:
    return [(t["group"], t["group_kind"], t["name"], t["used"]) for t in chat_or_event["tools"]]


def test_claude_without_mcp_status_or_init(tmp_path, monkeypatch, api):
    chat = _claude_chat(tmp_path, monkeypatch, api)
    assert chat["tools"] is None and chat["mcp_servers"] is None


def test_claude_tools_from_init_and_mcp_status(tmp_path, monkeypatch, api):
    fake_claude(tmp_path / "bin", monkeypatch)
    (tmp_path / "bin" / "claude.mcp").write_text(json.dumps(MCP))
    registry.add(make_agent(tmp_path / "c", CLAUDE_AGENT))
    # Before its first turn, a first chat knows only the MCP servers and their tools.
    chat = _claude_chat(tmp_path, monkeypatch, api, fresh=False)
    cid = chat["chat_id"]
    assert chat["mcp_servers"] == [{"name": "claude.ai Gmail", "status": "connected"},
                                   {"name": "linear", "status": "needs-auth"}]
    assert _tools(chat) == [("claude.ai Gmail", "mcp", "search_threads", 0)]
    assert chat["tools"][0]["description"] is None

    # Each turn starts with an `init` that lists them all.
    (tmp_path / "bin" / "claude.init").write_text(json.dumps(INIT))
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "tool"})[0] == 200
    seen = _until_idle(api, cid)
    event = next(e for e in seen if e["type"] == "tools")
    assert _tools(event) == [("Built in", "builtin", "Bash", 0), ("Built in", "builtin", "Read", 0),
                             ("claude.ai Gmail", "mcp", "search_threads", 0)]
    info = api("GET", f"/api/v1/chats/{cid}")[1]
    assert _tools(info)[0] == ("Built in", "builtin", "Bash", 1)

    # A server's status changes: the next turn's `init` says so.
    changed = {**INIT, "mcp_servers": [{"name": "claude.ai Gmail", "status": "failed"},
                                       {"name": "linear", "status": "needs-auth"}],
               "tools": ["Bash", "Read"]}
    (tmp_path / "bin" / "claude.init").write_text(json.dumps(changed))
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})[0] == 200
    seen = _until_idle(api, cid, seen[-1]["seq"])
    event = next(e for e in seen if e["type"] == "tools")
    assert event["mcp_servers"][0] == {"name": "claude.ai Gmail", "status": "failed"}
    assert [t["name"] for t in event["tools"]] == ["Bash", "Read"]
    # The same again: no event.
    assert api("POST", f"/api/v1/chats/{cid}/messages", {"text": "hi"})[0] == 200
    later = _until_idle(api, cid, seen[-1]["seq"])
    assert "tools" not in [e["type"] for e in later]
    session = info["session_id"]
    assert api("DELETE", f"/api/v1/chats/{cid}") == (200, {})

    # Its next chat lists the built-in tools from the last `init` at once, with the MCP
    # servers as they are now; a reopened conversation counts its earlier calls.
    chat = _claude_chat(tmp_path, monkeypatch, api, {"session_id": session}, fresh=False)
    assert _tools(chat) == [("Built in", "builtin", "Bash", 1), ("Built in", "builtin", "Read", 0),
                            ("claude.ai Gmail", "mcp", "search_threads", 0)]
    assert chat["mcp_servers"][0]["status"] == "connected"
