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

from tlon import AgentError, harnesses, registry, runs

START_TIMEOUT = 60  # seconds for the harness to answer its first command
REPLY_TIMEOUT = 30  # seconds for any later command to be acknowledged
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


class Chat:
    def __init__(self, agent_name: str, session_id: str | None = None):
        self.agent = registry.get(agent_name)
        self.harness = harnesses.get(self.agent.harness)
        choice = chosen_model(session_id) if session_id else None
        if choice:  # the model picked in this conversation, over agent.toml's
            self.agent = dataclasses.replace(
                self.agent, models={**self.agent.models, self.harness.name: choice})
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
        self._seq = 0
        self._cond = threading.Condition()
        self._replies: dict[str, dict] = {}
        self._next_request = 0
        self._stderr = ""
        self._write = threading.Lock()
        self._calls: dict[str, tuple[dict, float]] = {}  # running tool calls by call id
        self.log = runs.log_path(self.agent.name, self.id)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=self.agent.path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1)
        except FileNotFoundError:
            raise AgentError(f"{cmd[0]} not found on PATH") from None
        threading.Thread(target=self._read, daemon=True).start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_reader.start()
        try:
            state = self.request("get_state", timeout=START_TIMEOUT)
        except AgentError:
            self.close(record=False)
            raise
        self.session_id = state.get("sessionId") or session_id
        self.model = _model(state.get("model"))
        record = {"resumed_from_session": session_id} if session_id else {}
        runs.start(self.id, agent=self.agent.name, harness=self.harness.name,
                   session_id=self.session_id, log=str(self.log), mode="chat", via="api",
                   **record)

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

    def request(self, kind: str, timeout: float = REPLY_TIMEOUT, **fields) -> dict:
        """Send a command and wait for its response; returns the response's `data`."""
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
        with _SWITCH, _kept(self.harness.model_settings()):
            reply = self.request("set_model", provider=provider, modelId=model)
        self.model = _model(reply) or {"provider": provider, "id": model, "name": model}
        runs.note(self.id, model_choice=f"{self.model['provider'] or provider}/"
                                       f"{self.model['id']}")
        return {"current": self.model}

    def abort(self) -> None:
        self.activity = time.monotonic()
        self.request("abort")

    # Reading the harness

    def _read(self) -> None:
        with self.log.open("w", encoding="utf-8") as log:
            for line in self.proc.stdout:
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

    def _read_stderr(self) -> None:
        for line in self.proc.stderr:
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
            self._cond.notify_all()
        if self.proc.stdin:
            try:
                self.proc.stdin.close()  # the harness exits at the end of its input
            except OSError:
                pass
        try:
            code = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            code = self.proc.wait()
        if record:
            try:
                usage = self.harness.usage(self.log.read_text(encoding="utf-8"))
            except OSError:
                usage = {}
            runs.end(self.id, code, **({"usage": usage} if usage else {}))

    def info(self) -> dict:
        return {"chat_id": self.id, "agent": self.agent.name, "harness": self.harness.name,
                "session_id": self.session_id, "model": self.model, "busy": self.busy,
                "closed": self.closed, "last_seq": self._seq}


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
                    if c.closed or (self.idle_limit and not c.busy
                                    and now - c.activity > self.idle_limit)]

    def _reap(self) -> None:
        while True:
            time.sleep(min(60, max(self.idle_limit / 4, 0.05)) if self.idle_limit else 60)
            for chat in self.idle(time.monotonic()):
                chat.close()
                with self._lock:
                    self._chats.pop(chat.id, None)
