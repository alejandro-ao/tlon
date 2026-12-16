"""How a chat talks to its harness: one driver per wire protocol.

`Chat` (chat.py) owns the process, its reader threads, the gate, the events and the run
record. A driver owns the protocol: it encodes `Chat._call`'s requests and recognises their
replies, turns the harness's output into app events, and implements the verbs `Chat` needs
(start, state, say, abort, models, set_model, thinking levels, session stats, compact,
export). Tau and pi share `PiRpc` (`--mode rpc`).

A driver keeps per-process state (a stream's partial message, say): `Chat` calls `reset`
each time it starts a process.
"""

from pathlib import Path

from tlon import AgentError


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

    def __init__(self, chat):
        self.chat = chat

    def reset(self) -> None:
        pass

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

    def session(self) -> dict:
        stats = self.chat._call("get_session_stats")
        usage = stats.get("contextUsage") or {}
        tokens = stats.get("tokens") or {}
        percent = usage.get("percent")
        return {
            "context": {"tokens": usage.get("tokens"), "window": usage.get("contextWindow"),
                        "percent": round(percent, 1) if isinstance(percent, int | float)
                        else None},
            "tokens": {"input": tokens.get("input", 0), "output": tokens.get("output", 0),
                       "cache_read": tokens.get("cacheRead", 0),
                       "cache_write": tokens.get("cacheWrite", 0),
                       "total": tokens.get("total", 0)},
            "cost": stats.get("cost", 0.0),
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


DRIVERS = {"pi_rpc": PiRpc}


def get(chat):
    """A driver for the chat's harness, or AgentError if it can't chat from apps."""
    kind = DRIVERS.get(getattr(chat.harness, "driver", None) or "")
    if kind is None:
        raise AgentError(f"chatting from apps doesn't support {chat.harness.name} yet; "
                         "only Tau agents for now")
    return kind(chat)
