"""How a chat talks to its harness: one driver per wire protocol.

`Chat` (chat.py) owns the process, its reader threads, the gate, the events and the run
record. A driver owns the protocol: it encodes `Chat._call`'s requests and recognises their
replies, turns the harness's output into app events, and implements the verbs `Chat` needs
(start, state, say, abort, models, set_model, thinking levels, session stats, compact,
export). Tau and pi share `PiRpc` (`--mode rpc`); Claude Code has `ClaudeStream` (`-p` with
stream-json in and out, and its control protocol).

A driver keeps per-process state (a stream's partial message, say): `Chat` calls `reset`
each time it starts a process.
"""

import base64
import json
import re
import time
from pathlib import Path

from tlon import AgentError, harnesses, runs, threads

BUILTIN = "Built in"  # the group of a harness's own tools
TOOLS_TIMEOUT = 10  # seconds for the tools to be listed: a chat starts without them after
SUGGEST_TIMEOUT = 60  # seconds for a suggestion: a model call nobody waits for
TOKENS = {"input": "input", "output": "output", "cache_read": "cacheRead",
          "cache_write": "cacheWrite", "total": "totalTokens"}  # ours: Tau's


def tool(name: str, description, group: str, kind: str, key: str | None = None) -> dict:
    """A tool as apps list it (without `used`, which `Chat` counts). `key` is the name the
    agent calls it by, when it isn't `name` (Claude Code's MCP tools)."""
    return {"name": name, "description": description if isinstance(description, str)
            and description else None, "group": group, "group_kind": kind,
            "key": key or name}


def wire_model(wire) -> dict | None:
    """A model as the harness's RPC describes it (Tau: `provider`, `id`, `name`, ...),
    reduced to what apps show."""
    if not isinstance(wire, dict) or not wire.get("id"):
        return None
    return {"provider": str(wire.get("provider") or ""), "id": str(wire["id"]),
            "name": str(wire.get("name") or wire["id"])}


class PiRpc:
    """Tau and pi's RPC mode: `{"id", "type", ...}` commands on stdin, `response` lines
    matched by id, everything else an event (`harness.rpc_events`)."""

    thinking_label = "Thinking"
    names_sessions = True  # Tau names a session after its first message (`sessionName`)
    keeps_thinking = True  # the session keeps its thinking level: reopening starts with it
    images = False  # attached images go by path: the agent opens them itself
    account = None
    mcp_servers = None  # Claude Code's only
    asks_suggestions = True  # Tau makes a suggestion when asked
    delegating = False  # (`Chat.subagents` has Tau's)

    def __init__(self, chat):
        self.chat = chat
        self.toolbox: list[dict] | None = None  # the agent's tools (`tool`), if known
        # What this chat's suggestions used: Tau's own statistics leave them out.
        self.suggested = {**dict.fromkeys(TOKENS, 0), "cost_usd": 0.0}
        self.reset()

    def reset(self) -> None:
        self.can_suggest = True  # until this process says it doesn't know the command

    # Suggestions

    def check_suggestions(self) -> None:
        """Whether this Tau knows `suggest_prompt`. Only in a conversation with nothing in it,
        where it answers without a model call."""
        try:
            self._suggest(TOOLS_TIMEOUT)
        except AgentError:
            pass

    def suggest(self, wanted) -> str | None:
        """Ask what you might send next (a model call), if it's still `wanted()`. Just after
        a reply ends, Tau can say it's streaming for a moment, and would refuse."""
        deadline = time.monotonic() + 1
        while self.state()["streaming"] and time.monotonic() < deadline:
            time.sleep(0.1)
        return self._suggest(SUGGEST_TIMEOUT) if wanted() else None

    def _suggest(self, timeout: float) -> str | None:
        try:
            data = self.chat._call("suggest_prompt", timeout)
        except AgentError as exc:
            if str(exc).lower().startswith("unknown command"):  # an older Tau
                self.can_suggest = False
            raise
        usage = data.get("usage") or {}
        with self.chat._cond:
            for key, field in TOKENS.items():
                self.suggested[key] += usage.get(field) or 0
            self.suggested["cost_usd"] += (usage.get("cost") or {}).get("total") or 0.0
        return data.get("suggestion")

    def pause_suggestions(self, paused: bool) -> None:
        pass  # tlon asks for each one

    def read_tools(self) -> bool:
        """Ask for the agent's tools (`get_tools`); None from a Tau without it. Whether they
        changed."""
        try:
            data = self.chat._call("get_tools", TOOLS_TIMEOUT)
        except AgentError:  # an older Tau: "Unknown command: get_tools"
            found = None
        else:
            found = [tool(str(t["name"]), t.get("description"),
                          str(t.get("extension") or "extension")
                          if t.get("source") == "extension" else BUILTIN,
                          "extension" if t.get("source") == "extension" else "builtin")
                     for t in data.get("tools") or []
                     if isinstance(t, dict) and isinstance(t.get("name"), str)]
        changed, self.toolbox = found != self.toolbox, found
        return changed

    # The wire

    def request(self, request_id: str, kind: str, fields: dict) -> dict:
        return {"id": request_id, "type": kind, **fields}

    def reply(self, event: dict) -> tuple[str, dict] | None:
        """`(request id, {"success", "data", "error"})` if the line answers a request of
        tlon's, else None."""
        if event.get("type") == "response" and str(event.get("id", "")).startswith("tlon-"):
            return event["id"], event
        return None

    def events(self, event: dict, root: Path | None) -> list[dict]:
        return self.chat.harness.rpc_events(event, root)

    # Verbs

    def start(self, timeout: float) -> dict:
        return self.state(timeout)

    def state(self, timeout: float | None = None) -> dict:
        """`session_id`, `model`, `thinking`, `name` (the session's) and `streaming`."""
        data = self.chat._call("get_state", **({"timeout": timeout} if timeout else {}))
        level = data.get("thinkingLevel")
        name = data.get("sessionName")
        return {"session_id": data.get("sessionId"), "model": wire_model(data.get("model")),
                "thinking": level if isinstance(level, str) and level else None,
                "name": name if isinstance(name, str) else None,
                "streaming": bool(data.get("isStreaming"))}

    def say(self, text: str, images: list[Path]) -> str:
        kind = "steer" if self.chat.busy else "prompt"
        # A prompt says to steer if the agent turns out to be working: a background subagent
        # reporting back starts a turn of its own, which `busy` may not show yet.
        extra = {"streamingBehavior": "steer"} if kind == "prompt" else {}
        self.chat._call(kind, message=text, **extra)
        return kind

    def abort(self) -> None:
        self.chat._call("abort")

    def models(self) -> list[dict]:
        data = self.chat._call("get_available_models")
        return [m for m in map(wire_model, data.get("models") or []) if m]

    def set_model(self, provider: str, model: str) -> dict | None:
        return wire_model(self.chat._call("set_model", provider=provider, modelId=model))

    def thinking_levels(self) -> list[str]:
        data = self.chat._call("get_available_thinking_levels")
        return [str(x) for x in data.get("levels") or []]

    def set_thinking(self, level: str) -> None:
        self.chat._call("set_thinking_level", level=level)

    @staticmethod
    def _context(stats: dict) -> dict:
        usage = stats.get("contextUsage") or {}
        percent = usage.get("percent")
        return {"tokens": usage.get("tokens"), "window": usage.get("contextWindow"),
                "percent": round(percent, 1) if isinstance(percent, int | float) else None}

    def context(self) -> dict:
        """How full the model's context is."""
        return self._context(self.chat._call("get_session_stats"))

    def session(self) -> dict:
        stats = self.chat._call("get_session_stats")
        tokens = stats.get("tokens") or {}
        suggested = [self.suggested, *(
            r["suggestions"] for r in runs.history()
            if r.get("session_id") == self.chat.session_id and r.get("suggestions"))]
        extra = {key: sum(s.get(key) or 0 for s in suggested) for key in self.suggested}
        return {
            "context": self._context(stats),
            "tokens": {"input": tokens.get("input", 0) + extra["input"],
                       "output": tokens.get("output", 0) + extra["output"],
                       "cache_read": tokens.get("cacheRead", 0) + extra["cache_read"],
                       "cache_write": tokens.get("cacheWrite", 0) + extra["cache_write"],
                       "total": tokens.get("total", 0) + extra["total"]},
            "cost": round(stats.get("cost", 0.0) + extra["cost_usd"], 6),
            "messages": {"user": stats.get("userMessages", 0),
                         "assistant": stats.get("assistantMessages", 0),
                         "tool_calls": stats.get("toolCalls", 0),
                         "total": stats.get("totalMessages", 0)},
            "session_id": stats.get("sessionId"),
            "session_file": stats.get("sessionFile") or None,
        }

    def compact(self, instructions: str | None, timeout: float) -> dict:
        fields = {"customInstructions": instructions} if instructions else {}
        data = self.chat._call("compact", timeout, **fields)
        return {"summary": str(data.get("summary") or ""),
                "tokens_before": data.get("tokensBefore"),
                "tokens_after": data.get("estimatedTokensAfter")}

    def export(self, path: Path, timeout: float) -> str | None:
        """Write the conversation as HTML to `path`; where the harness says it wrote it."""
        return self.chat._call("export_html", timeout, outputPath=str(path)).get("path")


ANTHROPIC = "anthropic"  # the provider apps see for Claude Code's models
# Image types the Anthropic API takes, and its size limit (5 MB once base64-encoded).
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
IMAGE_LIMIT = 3_750_000
LOCAL_OUTPUT = ("<local-command-stdout>", "</local-command-stdout>",
                "<local-command-stderr>", "</local-command-stderr>")


class ClaudeStream:
    """Claude Code's print mode with stream-json in and out (`Claude.rpc`).

    Requests are `control_request`s answered by `control_response`s. A message is a `user`
    line: taken at once when idle; while the agent works, after its running tool calls and
    before its next model call (a steer), or, during its final answer, as the next turn.
    `--replay-user-messages` echoes each message when Claude Code takes it. `stream_event`s
    carry the reply as it's written, `assistant` lines each finished block, `user` lines the
    tool results, and `result` ends a turn with its usage and cost. Claude Code sends nothing
    when a turn starts: `say` sends `busy: true` itself.
    """

    thinking_label = "Effort"
    names_sessions = False  # Claude Code names nothing: the title is the first message
    keeps_thinking = False  # effort is the process's setting: tlon sets it again on reopen
    images = True  # attached images also go to the model as image blocks
    asks_suggestions = False  # Claude Code sends one by itself (`--prompt-suggestions`)
    suggested: dict = {}  # its running cost already has them

    def __init__(self, chat):
        self.chat = chat
        model = chat.agent.models.get(chat.harness.name)
        # The model picked (an alias such as `sonnet`), and the effort level set: both live
        # in the process, so a new process (a stopped /compact) gets them again.
        self.chosen: str | None = model.removeprefix(f"{ANTHROPIC}/") if model else None
        self.effort: str | None = None
        self.account: dict | None = None
        self.listed: list[dict] = []  # Claude Code's models, as `initialize` lists them
        self.cost_before = 0.0  # what earlier processes of this chat cost
        self.cost = 0.0  # this process's running total (each `result` has it)
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self.results = 0  # turns ended, so `compact` can wait for its own
        self.started = False
        # Tools: Claude Code lists them (names only) in the `system`/`init` event each turn
        # starts with. Until this chat's first, those of the agent's last chat (from its log),
        # with the MCP servers and their tools as `mcp_status` says now.
        self.init: dict | None = None
        self.toolbox: list[dict] | None = None
        self.mcp_servers: list[dict] | None = None
        self.reset()

    def reset(self) -> None:
        self.cost_before += self.cost
        self.cost = 0.0
        self.message_id: str | None = None
        self.done: list[dict] = []  # the finished blocks of the message being written
        self.block: dict | None = None  # the block being written
        self.tools: dict[str, dict] = {}  # running tool calls by id: name and args
        self.aborting = False  # a Stop: the turn's error result is no error
        self.compaction: dict = {}
        self.summary = ""
        self.local_output = ""
        self.delegating = False  # subagents of its own still work in the background
        self.can_suggest = self.chat.harness.suggests()

    # Suggestions

    def check_suggestions(self) -> None:
        pass  # `reset` asked the installed version

    def pause_suggestions(self, paused: bool) -> None:
        """Ask it to stop making suggestions, or go on. Claude Code 2.1.351 says yes and
        makes them all the same, so tlon drops them too (`Chat._suggest`). One started without
        the flag can't make any until its next process."""
        if harnesses.SUGGEST_FLAG in self.chat.proc.args:
            self.chat._call("set_prompt_suggestions_paused", paused=paused)

    # The wire

    def request(self, request_id: str, kind: str, fields: dict) -> dict:
        return {"type": "control_request", "request_id": request_id,
                "request": {"subtype": kind, **fields}}

    def reply(self, event: dict) -> tuple[str, dict] | None:
        if event.get("type") != "control_response":
            return None
        response = event.get("response") if isinstance(event.get("response"), dict) else {}
        request_id = str(response.get("request_id") or "")
        if not request_id.startswith("tlon-"):
            return None
        data = response.get("response")
        return request_id, {"success": response.get("subtype") == "success",
                            "data": data if isinstance(data, dict) else {},
                            "error": response.get("error")}

    def _user(self, content) -> None:
        self.chat._send({"type": "user", "message": {"role": "user", "content": content}})

    # Tools

    def read_tools(self) -> bool:
        """Ask for the MCP servers (`mcp_status`) and list the tools again. Whether they
        changed."""
        try:
            servers = self.chat._call("mcp_status", TOOLS_TIMEOUT).get("mcpServers")
        except AgentError:
            servers = None
        servers = [s for s in servers or [] if isinstance(s, dict)
                   and isinstance(s.get("name"), str)] if servers is not None else None
        if self.init is not None:  # this chat's own list is newer: keep its MCP tools
            return self._take(self.init, servers)
        last = _last_init(self.chat.agent.name, self.chat.harness.name)
        if last is None and servers is None:
            return self._set(None, None)
        names = [t for t in (last or {}).get("tools") or []
                 if isinstance(t, str) and not t.startswith("mcp__")]
        listed = [tool(n, None, BUILTIN, "builtin") for n in names]
        for server in servers or []:
            for found in server.get("tools") or []:
                name = found.get("name") if isinstance(found, dict) else None
                if isinstance(name, str):
                    listed.append(tool(name, None, server["name"], "mcp",
                                       f"mcp__{_mcp_name(server['name'])}__{name}"))
        return self._set(listed if last is not None or listed else None,
                         _servers(servers))

    def _take(self, init: dict, servers: list[dict] | None = None) -> bool:
        """The tools an `init` event lists, grouped by MCP server."""
        known = servers if servers is not None else [
            s for s in init.get("mcp_servers") or [] if isinstance(s, dict)
            and isinstance(s.get("name"), str)]
        prefixes = sorted(((f"mcp__{_mcp_name(s['name'])}__", s["name"]) for s in known),
                          key=lambda p: -len(p[0]))
        listed = []
        for name in init.get("tools") or []:
            if not isinstance(name, str):
                continue
            server = next((p for p in prefixes if name.startswith(p[0])), None)
            if server:
                listed.append(tool(name[len(server[0]):], None, server[1], "mcp", name))
            elif name.startswith("mcp__") and "__" in name[5:]:
                group, short = name[5:].split("__", 1)
                listed.append(tool(short, None, group, "mcp", name))
            else:
                listed.append(tool(name, None, BUILTIN, "builtin"))
        return self._set(listed, _servers(known))

    def _set(self, tools: list[dict] | None, servers: list[dict] | None) -> bool:
        changed = (tools, servers) != (self.toolbox, self.mcp_servers)
        self.toolbox, self.mcp_servers = tools, servers
        return changed

    # Verbs

    def start(self, timeout: float) -> dict:
        data = self.chat._call("initialize", timeout)
        self.listed = [m for m in data.get("models") or []
                       if isinstance(m, dict) and isinstance(m.get("value"), str)]
        account = data.get("account") if isinstance(data.get("account"), dict) else {}
        # Whose plan it runs on, never who: the email and organization stay out.
        self.account = {"plan": account.get("subscriptionType") or None,
                        "provider": account.get("apiProvider") or None}
        if self.started:  # a new process: what this chat picked, again
            if self.chosen:
                self.chat._call("set_model", model=self.chosen)
            if self.effort:
                self.set_thinking(self.effort)
        self.started = True
        return self.state(timeout)

    def _entry(self, value: str | None) -> dict | None:
        """The listed model a model id or alias stands for: the one picked if it fits, else
        the default (with nothing picked), else the first that resolves to it."""
        if not value:
            return None
        found = [m for m in self.listed if value in (m["value"], m.get("resolvedModel"))]
        for wanted in (self.chosen, None if self.chosen else "default"):
            match = next((m for m in found if m["value"] == wanted), None)
            if match:
                return match
        return found[0] if found else {"value": value}

    @staticmethod
    def _shown(entry: dict | None) -> dict | None:
        if not entry:
            return None
        return {"provider": ANTHROPIC, "id": entry["value"],
                "name": str(entry.get("displayName") or entry["value"])}

    def _levels(self, entry: dict | None) -> list[str]:
        if not entry or not entry.get("supportsEffort"):
            return []
        return [str(x) for x in entry.get("supportedEffortLevels") or []]

    def state(self, timeout: float | None = None) -> dict:
        data = self.chat._call("get_settings", **({"timeout": timeout} if timeout else {}))
        applied = data.get("applied") if isinstance(data.get("applied"), dict) else {}
        entry = self._entry(applied.get("model"))
        effort = applied.get("effort")
        return {"session_id": None, "model": self._shown(entry),
                "thinking": effort if isinstance(effort, str) and effort
                in self._levels(entry) else None,
                "name": None, "streaming": self.chat.busy}

    def say(self, text: str, images: list[Path]) -> str:
        with self.chat._cond:
            working = self.chat.busy
        if not working:  # Claude Code says nothing when it starts
            self.chat._event({"type": "busy", "busy": True})
        try:
            self._user([{"type": "text", "text": text}, *_image_blocks(images)])
        except AgentError:
            if not working:
                self.chat._event({"type": "busy", "busy": False})
            raise
        return "steer" if working else "prompt"

    def abort(self) -> None:
        self.aborting = self.chat.busy
        self.chat._call("interrupt")

    def models(self) -> list[dict]:
        return [self._shown(m) for m in self.listed]

    def set_model(self, provider: str, model: str) -> dict | None:
        if provider != ANTHROPIC:
            raise BadModel(f"Claude Code's models are under `{ANTHROPIC}`, not `{provider}`")
        resolved = self.chat._call("set_model", model=model).get("model")
        self.chosen = model
        return self._shown(self._entry(model) if any(
            m["value"] == model for m in self.listed) else self._entry(resolved or model))

    def thinking_levels(self) -> list[str]:
        model = self.chat.model or {}
        return self._levels(next((m for m in self.listed if m["value"] == model.get("id")),
                                 None))

    def set_thinking(self, level: str) -> None:
        self.chat._call("apply_flag_settings", settings={"effortLevel": level})
        self.effort = level

    def context(self) -> dict:
        usage = self.chat._call("get_context_usage")
        used, window = usage.get("totalTokens"), usage.get("maxTokens")
        percent = round(used / window * 100, 1) if isinstance(used, int | float) \
            and isinstance(window, int | float) and window > 0 else None
        return {"tokens": used, "window": window, "percent": percent}

    def session(self) -> dict:
        context = self.context()
        file = self.chat.harness.session_file(self.chat.session_id or "")
        tokens, messages = _session_counts(file)
        earlier = sum((r.get("usage") or {}).get("cost_usd") or 0.0 for r in runs.history()
                      if r.get("session_id") == self.chat.session_id
                      and r.get("run_id") != self.chat.id)
        return {"context": context,
                "tokens": tokens,
                "cost": round(earlier + self.cost_before + self.cost, 4),
                "messages": messages, "session_id": self.chat.session_id,
                "session_file": str(file) if file else None}

    def compact(self, instructions: str | None, timeout: float) -> dict:
        with self.chat._cond:
            before = self.results
            proc = self.chat.proc
            self.compaction, self.summary, self.local_output = {}, "", ""
        self._user([{"type": "text", "text": "/compact" + (f" {instructions}"
                                                          if instructions else "")}])
        deadline = time.monotonic() + timeout
        with self.chat._cond:
            while self.results == before and not self.chat.closed and proc.poll() is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AgentError(f"claude didn't finish /compact in {timeout:g}s")
                self.chat._cond.wait(min(left, 0.5))
            ended = self.results != before
        if not ended:
            raise self.chat._stopped()
        if not self.compaction:
            raise AgentError(self.local_output or "Claude Code didn't compact the conversation")
        return {"summary": self.summary, "tokens_before": self.compaction.get("pre_tokens"),
                "tokens_after": self.compaction.get("post_tokens")}

    def export(self, path: Path, timeout: float) -> str | None:
        raise AgentError("Claude Code chats can't export")

    # Events

    def events(self, event: dict, root: Path | None) -> list[dict]:
        kind = event.get("type")
        if event.get("parent_tool_use_id"):
            return []  # a subagent's own work: its call shows as a plain tool call
        if kind == "control_request":
            self._refuse(event)
            return []
        if kind == "stream_event" and isinstance(event.get("event"), dict):
            return self._stream(event["event"], root)
        if kind == "assistant" and isinstance(event.get("message"), dict):
            return self._assistant(event["message"], root)
        if kind == "user" and isinstance(event.get("message"), dict):
            return self._user_event(event, root)
        if kind == "system":
            return self._system(event)
        if kind == "result":
            return self._result(event)
        if kind == "prompt_suggestion" and isinstance(event.get("suggestion"), str):
            return [{"type": "suggestion", "text": event["suggestion"]}]
        return []

    def _refuse(self, event: dict) -> None:
        """Claude Code asking tlon something (a permission, a hook): tlon answers nothing,
        so say no rather than leave it waiting."""
        try:
            self.chat._send({"type": "control_response", "response": {
                "subtype": "error", "request_id": event.get("request_id"),
                "error": "tlon doesn't answer Claude Code's requests"}})
        except AgentError:
            pass

    def _steps(self, blocks: list[dict], root: Path | None) -> list[dict]:
        plain = threads.claude_assistant({"content": blocks})
        plain.update(entry="", at=None)
        found = threads.steps([plain], root, None)
        for step in found:
            step.pop("id", None)
        return found

    def _stream(self, event: dict, root: Path | None) -> list[dict]:
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            self.message_id, self.done, self.block = message.get("id"), [], None
            return []
        if kind == "content_block_start" and isinstance(event.get("content_block"), dict):
            self.block = dict(event["content_block"])
            if self.block.get("type") != "tool_use":
                return []
        elif kind == "content_block_delta" and self.block is not None:
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("type") == "text_delta":
                self.block["text"] = self.block.get("text", "") + str(delta.get("text", ""))
            elif delta.get("type") == "thinking_delta":
                self.block["thinking"] = (self.block.get("thinking", "")
                                          + str(delta.get("thinking", "")))
            else:
                return []
        else:
            return []
        return [{"type": "partial", "steps": self._steps([*self.done, self.block], root)}]

    def _assistant(self, message: dict, root: Path | None) -> list[dict]:
        """A finished block (Claude Code sends each one as an `assistant` line): the message
        so far is a step, and a tool call starts."""
        content = [p for p in message.get("content") or [] if isinstance(p, dict)]
        if message.get("id") != self.message_id:
            self.message_id, self.done = message.get("id"), []
        self.done += content
        self.block = None
        out = [{"type": "step", "steps": self._steps(self.done, root)}]
        for part in content:
            if part.get("type") != "tool_use":
                continue
            args = part.get("input")
            args = args if isinstance(args, dict) else {"input": args}
            self.tools[str(part.get("id"))] = {"name": part.get("name"), "args": args}
            call = threads.tool_call({"call_id": part.get("id"), "name": part.get("name"),
                                      "args": args}, root)
            out += [{"type": "tool_start", "call": call},
                    {"type": "activity", "text": f"running {part.get('name') or 'a tool'}"}]
        return out

    def _user_event(self, event: dict, root: Path | None) -> list[dict]:
        content = event["message"].get("content")
        if event.get("isReplay"):
            if isinstance(event.get("local_command_run"), dict):
                # A command Claude Code ran itself (/compact, a model switch): not a message.
                text = threads.plain(content)
                for tag in LOCAL_OUTPUT:
                    text = text.replace(tag, "")
                self.local_output = text.strip()
                return []
            # Your message, as Claude Code takes it: a new turn, or a steer read now.
            plain = threads.claude_user(content)
            out = [] if self.chat.busy else [{"type": "busy", "busy": True}]
            if plain:
                plain.update(entry="", at=None)
                steps = threads.steps([plain], root)
                for step in steps:
                    step.pop("id", None)
                out.append({"type": "step", "steps": steps})
            return out
        if event.get("isSynthetic") and isinstance(content, str):
            self.summary = content  # what a compaction left for the model
            return []
        if not isinstance(content, list):
            return []
        extra = event.get("tool_use_result")
        meta = {m.get("id"): m for m in event.get("tool_result_meta") or []
                if isinstance(m, dict)}
        ends, results = [], []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "tool_result":
                continue
            call_id = part.get("tool_use_id")
            known = self.tools.pop(str(call_id), {})
            details = dict(extra) if isinstance(extra, dict) else {}
            ended = meta.get(call_id) or {}
            if ended.get("call_ended") == "stopped_during_run" or (
                    self.aborting and ended.get("non_execution_kind") == "user-rejected"):
                details["cancelled"] = True  # Stop ended it: stopped, not failed
            output = part.get("content")
            result = {"role": "result", "call_id": call_id, "name": known.get("name"),
                      "text": threads.plain(output), "images": threads.images(output),
                      "is_error": bool(part.get("is_error")), "details": details,
                      "duration_s": None, "entry": "", "at": None}
            call = threads.tool_call({"call_id": call_id, "name": known.get("name"),
                                      "args": known.get("args") or {}}, root)
            ends.append({"type": "tool_end", "call": threads.finish(call, result)})
            results.append(result)
        if not results:
            return []
        steps = threads.steps(results, root)
        for step in steps:
            step.pop("id", None)
        return [*ends, {"type": "step", "steps": steps}]

    def _system(self, event: dict) -> list[dict]:
        kind = event.get("subtype")
        if kind == "init":  # each turn starts with one: tools and MCP servers as they are now
            self.init = event
            return [{"type": "tools"}] if self._take(event) else []
        if kind == "status" and event.get("status") == "compacting":
            return [{"type": "activity", "text": "compacting the conversation"}]
        if kind == "compact_boundary" and isinstance(event.get("compact_metadata"), dict):
            self.compaction = event["compact_metadata"]
        elif kind == "background_tasks_changed":  # all those running now
            self.delegating = any(isinstance(t, dict) and t.get("task_type") == "local_agent"
                                  for t in event.get("tasks") or [])
        elif kind == "api_retry":
            attempt, most = event.get("attempt"), event.get("max_retries")
            error = event.get("error")
            text = "retrying" + (f" ({attempt} of {most})" if attempt and most else "")
            return [{"type": "activity",
                     "text": text + (f": {error}" if isinstance(error, str) and error else "")}]
        return []

    def _result(self, event: dict) -> list[dict]:
        usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
        for key, field in (("input", "input_tokens"), ("output", "output_tokens"),
                           ("cache_read", "cache_read_input_tokens"),
                           ("cache_write", "cache_creation_input_tokens")):
            self.tokens[key] += usage.get(field) or 0
        if isinstance(event.get("total_cost_usd"), int | float):
            self.cost = float(event["total_cost_usd"])  # the process's running total
        out = []
        stopped = self.aborting or str(event.get("terminal_reason") or "").startswith("aborted")
        if event.get("is_error") and not stopped:
            out.append({"type": "error", "text": _result_error(event)})
        self.aborting = False
        with self.chat._cond:
            self.results += 1
            self.chat._cond.notify_all()
        queued = event.get("queued_turn_count")
        if not (isinstance(queued, int) and queued > 0):  # else the next turn starts now
            out.append({"type": "busy", "busy": False})
        return out


class BadModel(AgentError):
    """A model the harness can't have (such as another provider's)."""


def _result_error(event: dict) -> str:
    """Why a turn failed, in Claude Code's words."""
    text = event.get("result")
    if isinstance(text, str) and text.strip():
        return text.strip()
    errors = [e for e in event.get("errors") or [] if isinstance(e, str)
              and not e.startswith("[")]
    return "; ".join(errors) or f"Claude Code failed ({event.get('subtype') or 'error'})"


def _mcp_name(server: str) -> str:
    """A server's name as Claude Code puts it in its tools' names (`mcp__<name>__<tool>`)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", server)


def _servers(servers: list[dict] | None) -> list[dict] | None:
    """MCP servers as apps list them: name and status, in Claude Code's words."""
    if servers is None:
        return None
    return [{"name": s["name"], "status": str(s.get("status") or "unknown")} for s in servers]


INIT = '"subtype":"init"'
INIT_RUNS = 20  # the agent's latest runs whose logs may hold an `init`


def _last_init(agent: str, harness: str) -> dict | None:
    """The newest `init` event in the logs of the agent's latest runs with this harness."""
    mine = [r for r in runs.history() if r.get("agent") == agent
            and r.get("harness") == harness and r.get("log")]
    for run in reversed(mine[-INIT_RUNS:]):
        try:
            text = Path(run["log"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in reversed(text.splitlines()):
            if INIT not in line.replace(" ", ""):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type") == "system" \
                    and event.get("subtype") == "init":
                return event
    return None


def _image_blocks(images: list[Path]) -> list[dict]:
    """Images as content blocks, for those the API takes; the rest go by path only."""
    blocks = []
    for path in images:
        media = IMAGE_TYPES.get(path.suffix.lower())
        try:
            if not media or path.stat().st_size > IMAGE_LIMIT:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        blocks.append({"type": "image", "source": {
            "type": "base64", "media_type": media,
            "data": base64.b64encode(data).decode("ascii")}})
    return blocks


def _session_counts(file: Path | None) -> tuple[dict, dict]:
    """Tokens (each model call once) and message counts of a Claude Code session file."""
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0}
    messages = {"user": 0, "assistant": 0, "tool_calls": 0, "total": 0}
    if file is None:
        return tokens, messages
    try:
        text = file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return tokens, messages
    calls: dict[str, dict] = {}
    for entry in threads.events(text):
        message = entry.get("message")
        if entry.get("type") == "assistant" and not entry.get("isSidechain") \
                and isinstance(message, dict) and isinstance(message.get("usage"), dict):
            calls[str(message.get("id") or len(calls))] = message["usage"]
    for usage in calls.values():
        for key, field in (("input", "input_tokens"), ("output", "output_tokens"),
                           ("cache_read", "cache_read_input_tokens"),
                           ("cache_write", "cache_creation_input_tokens")):
            tokens[key] += usage.get(field) or 0
    tokens["total"] = sum(tokens[k] for k in ("input", "output", "cache_read", "cache_write"))
    found = threads.claude_messages(text)
    results = sum(m["role"] == "result" for m in found)
    messages.update(user=sum(m["role"] == "user" for m in found),
                    assistant=len({m["key"] or id(m) for m in found
                                   if m["role"] == "assistant"}),
                    tool_calls=sum(p["type"] == "tool" for m in found
                                   if m["role"] == "assistant" for p in m["parts"]))
    messages["total"] = messages["user"] + messages["assistant"] + results
    return tokens, messages


DRIVERS = {"pi_rpc": PiRpc, "claude_stream": ClaudeStream}


def get(chat):
    """A driver for the chat's harness, or AgentError if it can't chat from apps."""
    kind = DRIVERS.get(getattr(chat.harness, "driver", None) or "")
    if kind is None:
        raise AgentError(f"chatting from apps doesn't support {chat.harness.name} yet; "
                         "only Tau and Claude Code agents for now")
    return kind(chat)
