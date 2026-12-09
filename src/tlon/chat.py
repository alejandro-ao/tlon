"""Chats that apps hold through `tlon serve`: a harness kept running in its RPC mode.

Each chat is one harness process and one tlon run (`mode: "chat"`, `via: "api"`), recorded in
runs.jsonl like any other run. Its raw events go to the run's log, so `tlon status`, run
details and usage work as for headless runs. The conversation itself is saved by the harness,
so the thread view shows it; apps follow a chat's live events (the reply as it's written)
with `Chat.wait`.
"""

import dataclasses
import json
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from tlon import AgentError, exports, fingerprints, harnesses, registry, runs

START_TIMEOUT = 60  # seconds for the harness to answer its first command
REPLY_TIMEOUT = 30  # seconds for any later command to be acknowledged
COMPACT_TIMEOUT = 15 * 60  # seconds for `/compact`: a model call summarizing the conversation
IDLE_LIMIT = 30 * 60  # an idle chat's process stops after this long (0: never); reopening
# continues it
MAX_EVENTS = 5000  # events kept for clients that reconnect; older ones are dropped


def _now() -> str:
    return datetime.now(UTC).isoformat()


# One model switch at a time, so each puts back the harness's settings as they were before.
_SWITCH = threading.Lock()


@contextmanager
def _kept(files: list[Path]):
    """Put these files back as they were (or remove them if they didn't exist)."""
    saved = {}
    for file in files:
        try:
            saved[file] = file.read_bytes()
        except FileNotFoundError:
            saved[file] = None
        except OSError:
            pass  # can't read it, so don't touch it
    try:
        yield
    finally:
        for file, data in saved.items():
            try:
                current = file.read_bytes() if file.exists() else None
                if current == data:
                    continue
                if data is None:
                    file.unlink(missing_ok=True)
                    continue
                fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=f".{file.name}.")
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                os.replace(tmp, file)
            except OSError:
                pass


def chosen_model(session_id: str) -> str | None:
    """The model last picked in a chat of this session (`provider/id`), if any."""
    return next((r["model_choice"] for r in reversed(runs.history())
                 if r.get("session_id") == session_id and r.get("model_choice")), None)


def _model(wire) -> dict | None:
    """A model as the harness's RPC describes it (Tau: `provider`, `id`, `name`, ...),
    reduced to what apps show."""
    if not isinstance(wire, dict) or not wire.get("id"):
        return None
    return {"provider": str(wire.get("provider") or ""), "id": str(wire["id"]),
            "name": str(wire.get("name") or wire["id"])}


class Busy(Exception):
    """A command that needs the agent idle came while it works, or while another such
    command holds the chat."""


class BadArgs(ValueError):
    """A command's arguments don't fit (such as a thinking level the model doesn't have)."""


def chosen_thinking(session_id: str) -> str | None:
    """The thinking level last picked in a chat of this session, if any."""
    return next((r["thinking_choice"] for r in reversed(runs.history())
                 if r.get("session_id") == session_id and r.get("thinking_choice")), None)


class Chat:
    def __init__(self, agent_name: str, session_id: str | None = None):
        self.agent = self._agent(agent_name, session_id)
        self.harness = harnesses.get(self.agent.harness)
        cmd = self.harness.rpc(self.agent, session_id)
        if cmd is None:
            raise AgentError(f"chatting from apps doesn't support {self.harness.name} yet; "
                             "only Tau agents for now")
        self.id = runs.new_id()
        self.resumed = session_id
        self.session_id: str | None = session_id
        self.busy = False
        self.closed = False
        self.activity = time.monotonic()
        self.events: list[dict] = []  # {"seq": n, "type": ..., ...}
        self.model: dict | None = None
        self.thinking: str | None = None
        self._seq = 0
        self._cond = threading.Condition()
        self._replies: dict[str, dict] = {}
        self._next_request = 0
        self._stderr = ""
        self._write = threading.Lock()
        self._calls: dict[str, tuple[dict, float]] = {}  # running tool calls by call id
        # Requests share the process; a command that needs the agent idle (compact, export,
        # reload, ...) holds it alone: `_holder` names it, `_users` counts requests in flight.
        self._gate = threading.Condition()
        self._holder: str | None = None
        self._users = 0
        self._retiring: subprocess.Popen | None = None  # the process a reload is replacing
        self._ended = False  # `closed` event sent
        self._context: dict[str, fingerprints.Seen] = {}
        self.log = runs.log_path(self.agent.name, self.id)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self._spawn(cmd, log_mode="w")
        try:
            state = self._call("get_state", timeout=START_TIMEOUT)
        except AgentError:
            self.close(record=False)
            raise
        self.session_id = state.get("sessionId") or session_id
        self._state(state)
        record = {"resumed_from_session": session_id} if session_id else {}
        runs.start(self.id, agent=self.agent.name, harness=self.harness.name,
                   session_id=self.session_id, log=str(self.log), mode="chat", via="api",
                   **record)
        self._restore_thinking(session_id)
        self._context = fingerprints.snapshot(self.agent)

    @property
    def commands(self) -> tuple[str, ...]:
        """The slash commands tlon runs for this chat."""
        return self.harness.commands

    @staticmethod
    def _agent(name: str, session_id: str | None):
        """The agent as agent.toml says, with the model picked in this conversation (if
        any) over agent.toml's."""
        agent = registry.get(name)
        choice = chosen_model(session_id) if session_id else None
        if choice:
            harness = harnesses.get(agent.harness)
            agent = dataclasses.replace(agent, models={**agent.models, harness.name: choice})
        return agent

    def _spawn(self, cmd: list[str], log_mode: str) -> None:
        try:
            proc = subprocess.Popen(
                cmd, cwd=self.agent.path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1)
        except FileNotFoundError:
            raise AgentError(f"{cmd[0]} not found on PATH") from None
        with self._cond:
            closed = self.closed  # closed while a reload started it
            if not closed:
                self.proc = proc
                self._stderr = ""
        if closed:
            _stop(proc)
            raise AgentError("the chat was closed")
        self._reader = threading.Thread(target=self._read, args=(proc, log_mode), daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, args=(proc,),
                                               daemon=True)
        self._stderr_reader.start()

    def _state(self, state: dict) -> None:
        """Take the model and thinking level from a `get_state` answer."""
        self.model = _model(state.get("model")) or self.model
        level = state.get("thinkingLevel")
        self.thinking = level if isinstance(level, str) and level else None

    def _restore_thinking(self, session_id: str | None) -> None:
        """Reopening a conversation (or reloading its process): the thinking level picked
        in it, if the harness didn't keep it and the model still has it."""
        choice = chosen_thinking(session_id) if session_id else None
        if not choice or choice == self.thinking:
            return
        try:
            with _SWITCH, _kept(self.harness.model_settings()):
                self._call("set_thinking_level", level=choice)
            self.thinking = choice
        except AgentError:
            pass  # this model doesn't have that level: keep the harness's

    # Talking to the harness

    def _send(self, command: dict) -> None:
        with self._write:
            if self.proc.poll() is not None or self.proc.stdin is None:
                raise self._stopped()
            try:
                self.proc.stdin.write(json.dumps(command) + "\n")
                self.proc.stdin.flush()
            except OSError:
                raise self._stopped() from None

    def _stopped(self) -> AgentError:
        """The error for a harness process that has exited, with the end of its stderr. Waits
        briefly for the stderr reader, so what the process wrote before exiting is in it."""
        if self.proc.poll() is not None:
            self._stderr_reader.join(timeout=2)
        detail = self._stderr.strip()[-300:]
        return AgentError(f"{self.harness.name} stopped" + (f": {detail}" if detail else ""))

    @contextmanager
    def _shared(self, timeout: float):
        """Use the process alongside other requests; waits up to `timeout` for a command
        that holds it alone."""
        deadline = time.monotonic() + timeout
        with self._gate:
            while self._holder is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Busy(f"the chat is busy running /{self._holder}")
                self._gate.wait(left)
            self._users += 1
        try:
            yield
        finally:
            with self._gate:
                self._users -= 1
                self._gate.notify_all()

    @contextmanager
    def _alone(self, name: str):
        """Hold the process for a command that needs the agent idle: no other request runs
        meanwhile (they wait for it), and Busy if the agent is working."""
        with self._gate:
            if self._holder is not None:
                raise Busy(f"the chat is busy running /{self._holder}")
            self._holder = name
            while self._users:  # requests already sent finish first (each has a timeout)
                self._gate.wait()
        try:
            if self.closed:
                raise self._stopped()
            if self.busy or self._call("get_state").get("isStreaming"):
                raise Busy(f"/{name} waits until the agent is done replying")
            self.activity = time.monotonic()
            yield
        finally:
            self.activity = time.monotonic()
            with self._gate:
                self._holder = None
                self._gate.notify_all()

    @property
    def working(self) -> bool:
        """Replying, or running a command."""
        return self.busy or self._holder is not None

    def request(self, kind: str, timeout: float = REPLY_TIMEOUT, **fields) -> dict:
        """Send a command and wait for its response; returns the response's `data`."""
        with self._shared(timeout):
            return self._call(kind, timeout, **fields)

    def _call(self, kind: str, timeout: float = REPLY_TIMEOUT, **fields) -> dict:
        with self._cond:
            self._next_request += 1
            request_id = f"tlon-{self._next_request}"
        self._send({"id": request_id, "type": kind, **fields})
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._replies:
                left = deadline - time.monotonic()
                if self.closed or self.proc.poll() is not None:
                    break
                if left <= 0:
                    raise AgentError(f"{self.harness.name} didn't answer `{kind}` in {timeout}s")
                self._cond.wait(min(left, 0.5))
            reply = self._replies.pop(request_id, None)
        if reply is None:
            raise self._stopped()
        if not reply.get("success"):
            raise AgentError(reply.get("error") or f"`{kind}` failed")
        return reply.get("data") or {}

    def say(self, text: str) -> str:
        """Send a message: a new prompt, or, while the agent is working, a steer that it
        reads before its next step. Returns which one it was."""
        if not text.strip():
            raise AgentError("empty message")
        self.activity = time.monotonic()
        kind = "steer" if self.busy else "prompt"
        self.request(kind, message=text)
        return kind

    def models(self) -> dict:
        """The models the harness offers this chat, and the one it uses now."""
        data = self.request("get_available_models")
        models = [m for m in map(_model, data.get("models") or []) if m]
        return {"current": self.model, "models": models}

    def set_model(self, provider: str, model: str) -> dict:
        """Switch the chat's model; its next model call uses it. Only this conversation:
        the harness's default (which Tau's switch also sets) is put back, and reopening the
        conversation starts it with this model."""
        self.activity = time.monotonic()
        # The chat first, then the switch lock: a reload holding the chat takes it too.
        with self._shared(REPLY_TIMEOUT), _SWITCH, _kept(self.harness.model_settings()):
            reply = self._call("set_model", provider=provider, modelId=model)
        self.model = _model(reply) or {"provider": provider, "id": model, "name": model}
        runs.note(self.id, model_choice=f"{self.model['provider'] or provider}/"
                                       f"{self.model['id']}")
        try:  # the new model may not have the thinking level: the harness picks another
            self._state(self.request("get_state"))
        except (AgentError, Busy):
            pass
        return {"current": self.model}

    def abort(self) -> None:
        self.activity = time.monotonic()
        self.request("abort")

    # Slash commands: tlon runs them for the app; nothing is sent to the agent as a message

    def session(self) -> dict:
        """The conversation's context use, tokens, cost and messages (any time, also while
        the agent replies)."""
        stats = self.request("get_session_stats")
        self._state(self.request("get_state"))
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
            "model": self.model,
            "thinking": self.thinking,
            "session_id": stats.get("sessionId") or self.session_id,
            "session_file": stats.get("sessionFile") or None,
        }

    def compact(self, instructions: str | None = None) -> dict:
        """Summarize the conversation so far for the model (the harness saves it in the
        session). `instructions` says what to keep."""
        with self._alone("compact"):
            fields = {"customInstructions": instructions} if instructions else {}
            data = self._call("compact", COMPACT_TIMEOUT, **fields)
        return {"summary": str(data.get("summary") or ""),
                "tokens_before": data.get("tokensBefore"),
                "tokens_after": data.get("estimatedTokensAfter")}

    def thinking_levels(self) -> dict:
        """The thinking levels the chat's model has, and the one it uses now."""
        data = self.request("get_available_thinking_levels")
        self._state(self.request("get_state"))
        return {"current": self.thinking, "levels": [str(x) for x in data.get("levels") or []]}

    def set_thinking(self, level: str) -> dict:
        """Switch the thinking level for this conversation only, like `set_model`: Tau also
        saves it as the model's default, which tlon puts back; reopening the conversation (or
        reloading it) starts with it."""
        with self._alone("thinking"):
            levels = self._call("get_available_thinking_levels").get("levels") or []
            if level not in levels:
                raise BadArgs(f"{level!r} isn't a thinking level of this model; it has: "
                              f"{', '.join(levels)}" if levels else
                              "this model has no thinking levels")
            with _SWITCH, _kept(self.harness.model_settings()):
                self._call("set_thinking_level", level=level)
            self.thinking = level
            runs.note(self.id, thinking_choice=level)
        return {"current": level}

    def export(self, name: str) -> dict:
        """Save the conversation as HTML in ~/Downloads, as `<name>.html` (numbered if
        taken)."""
        with self._alone("export"):
            path = exports.reserve(name)
            try:
                self._call("export_html", outputPath=str(path))
            except BaseException:
                exports.discard(path)
                raise
        return {"path": str(path)}

    def reload(self) -> dict:
        """Restart the harness process on the same session, so it reads its context files
        and skills again. Same chat (id, events), model and thinking level."""
        with self._alone("reload"):
            started = time.monotonic()
            agent = self._agent(self.agent.name, self.session_id)  # agent.toml read again
            cmd = self.harness.rpc(agent, self.session_id)
            if cmd is None:
                raise AgentError(f"{self.harness.name} can't chat from apps")
            before = self._context
            self._retire()
            self.agent = agent
            try:
                self._spawn(cmd, log_mode="a")
                state = self._call("get_state", timeout=START_TIMEOUT)
            except AgentError:
                self._end()  # the chat can't go on
                raise
            self._state(state)
            self._restore_thinking(self.session_id)
            self._context = fingerprints.snapshot(agent)
        return {"context_files": fingerprints.compare(before, self._context),
                "seconds": round(time.monotonic() - started, 1)}

    def _retire(self) -> None:
        """Stop the process for a reload: its readers finish (every event it wrote is
        emitted and logged) and it's reaped, without ending the chat."""
        with self._cond:
            old = self._retiring = self.proc
        _stop(old)
        self._reader.join(timeout=10)  # ends at the end of the process's output
        self._stderr_reader.join(timeout=2)
        with self._cond:
            self._replies.clear()
            self._calls.clear()
        self.busy = False

    # Reading the harness

    def _read(self, proc: subprocess.Popen, log_mode: str) -> None:
        with self.log.open(log_mode, encoding="utf-8") as log:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "response" and str(event.get("id", "")).startswith(
                        "tlon-"):
                    with self._cond:
                        self._replies[event["id"]] = event
                        self._cond.notify_all()
                    continue
                for out in self.harness.rpc_events(event, self.agent.path):
                    if out["type"] == "busy":
                        self.busy = out["busy"]
                    self._emit(self._track(out))
        with self._cond:
            if proc is self._retiring:  # a reload stopped it: the chat goes on
                return
        self._end()

    def _end(self) -> None:
        """The process ended (or never started again): say so once, and close."""
        with self._cond:
            ended, self._ended = self._ended, True
        if not ended:
            self._emit({"type": "closed"})
        self.close()

    def _track(self, event: dict) -> dict:
        """Tool calls: a call's end carries what its start said (arguments, title) and how
        long it ran; the start carries when it began."""
        call = event.get("call")
        if event["type"] == "tool_start" and call:
            call["started_at"] = _now()
            self._calls[call.get("call_id") or ""] = (call, time.monotonic())
        elif event["type"] == "tool_end" and call:
            started = self._calls.pop(call.get("call_id") or "", None)
            if started:
                event["call"] = call = {**started[0], **call}
                call.setdefault("duration_s", round(time.monotonic() - started[1], 3))
            call["ended_at"] = _now()
        return event

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            self._stderr = (self._stderr + line)[-4000:]

    def _emit(self, event: dict) -> None:
        with self._cond:
            self._seq += 1
            self.events.append({"seq": self._seq, "at": _now(), **event})
            del self.events[:-MAX_EVENTS]
            self.activity = time.monotonic()
            self._cond.notify_all()

    def wait(self, after: int, timeout: float = 15.0) -> list[dict]:
        """Events after `after` (a `seq`), waiting up to `timeout` for one if there are none.
        Empty means none came; check `closed` to tell a quiet chat from a finished one."""
        with self._cond:
            if not self._newer(after) and not self.closed:
                self._cond.wait(timeout)
            return self._newer(after)

    def _newer(self, after: int) -> list[dict]:
        return [e for e in self.events if e["seq"] > after]

    def stream(self, after: int = 0, heartbeat: float = 15.0) -> Iterator[list[dict]]:
        """Batches of events as they come; an empty batch every `heartbeat` seconds."""
        while True:
            batch = self.wait(after, heartbeat)
            if batch:
                after = batch[-1]["seq"]
            yield batch
            if self.closed and not self._newer(after):
                return

    # Ending

    def close(self, record: bool = True) -> None:
        with self._cond:
            if self.closed:
                return
            self.closed = True
            proc = self.proc
            self._cond.notify_all()
        code = _stop(proc)
        if record:
            try:
                usage = self.harness.usage(self.log.read_text(encoding="utf-8"))
            except OSError:
                usage = {}
            runs.end(self.id, code, **({"usage": usage} if usage else {}))

    def info(self) -> dict:
        return {"chat_id": self.id, "agent": self.agent.name, "harness": self.harness.name,
                "session_id": self.session_id, "model": self.model, "thinking": self.thinking,
                "busy": self.busy, "closed": self.closed, "last_seq": self._seq,
                "commands": list(self.commands),
                "context_changed": self._context_changed()}

    def _context_changed(self) -> list[str]:
        """Context files and skills that changed since the process started."""
        try:
            return fingerprints.changed(self.agent, self._context)
        except OSError:
            return []


def _stop(proc: subprocess.Popen) -> int:
    """End a harness process and reap it; its exit code."""
    if proc.stdin:
        try:
            proc.stdin.close()  # the harness exits at the end of its input
        except OSError:
            pass
    try:
        return proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


class Chats:
    """The chats a server holds. One chat per session: opening a session that already has a
    chat returns that chat, so two windows share it."""

    def __init__(self, idle_limit: float = IDLE_LIMIT):
        self._chats: dict[str, Chat] = {}
        self._lock = threading.Lock()
        self.idle_limit = idle_limit
        threading.Thread(target=self._reap, daemon=True).start()

    def open(self, agent: str, session_id: str | None = None) -> Chat:
        with self._lock:
            for chat in self._chats.values():
                if session_id and chat.session_id == session_id and not chat.closed:
                    return chat
        chat = Chat(agent, session_id)
        with self._lock:
            self._chats[chat.id] = chat
        return chat

    def get(self, chat_id: str) -> Chat:
        with self._lock:
            chat = self._chats.get(chat_id)
        if chat is None:
            raise LookupError(f"no chat {chat_id!r}")
        return chat

    def all(self) -> list[Chat]:
        with self._lock:
            return [c for c in self._chats.values() if not c.closed]

    def close(self, chat_id: str) -> None:
        self.get(chat_id).close()
        with self._lock:
            self._chats.pop(chat_id, None)

    def close_all(self) -> None:
        with self._lock:
            chats, self._chats = list(self._chats.values()), {}
        for chat in chats:
            chat.close()

    def idle(self, now: float) -> list[Chat]:
        """Chats to close: ended ones, and those idle longer than the limit (if any)."""
        with self._lock:
            return [c for c in self._chats.values()
                    if c.closed or (self.idle_limit and not c.working
                                    and now - c.activity > self.idle_limit)]

    def _reap(self) -> None:
        while True:
            time.sleep(min(60, max(self.idle_limit / 4, 0.05)) if self.idle_limit else 60)
            for chat in self.idle(time.monotonic()):
                chat.close()
                with self._lock:
                    self._chats.pop(chat.id, None)
