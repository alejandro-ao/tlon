"""Chats that apps hold through `tlon serve`: a harness kept running in its RPC mode.

Each chat is one harness process and one tlon run (`mode: "chat"`, `via: "api"`), recorded in
runs.jsonl like any other run. Its raw events go to the run's log, so `tlon status`, run
details and usage work as for headless runs. The conversation itself is saved by the harness,
so the thread view shows it; apps follow a chat's live events (the reply as it's written)
with `Chat.wait`. The run starts with `sent: false` and notes `sent: true` at its first
message, so a chat opened and left before anything was sent is no conversation in lists
(`runs.unsent`).
"""

import dataclasses
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from tlon import (
    AgentError,
    active,
    connections,
    context,
    drivers,
    exports,
    fingerprints,
    harnesses,
    registry,
    runs,
    search,
    subagents,
    suggestions,
    titles,
)

START_TIMEOUT = 60  # seconds for the harness to answer its first command
REPLY_TIMEOUT = 30  # seconds for any later command to be acknowledged
COMPACT_TIMEOUT = 15 * 60  # seconds for `/compact`: a model call summarizing the conversation
EXPORT_TIMEOUT = 60  # seconds for `/export` to write the file
IDLE_LIMIT = 30 * 60  # an idle chat's process stops after this long (0: never); reopening
# continues it
MAX_EVENTS = 5000  # events kept for clients that reconnect; older ones are dropped
NAME_WAIT = 10  # seconds after the first reply to wait for the harness to name the session
NAME_EVERY = 1  # seconds between asks (`get_state`) meanwhile
TAKEN = 10  # seconds a message sent counts as the agent's turn before the harness says so

# Threads waiting for a session's name (tests wait for them before their homes go away).
_NAMING: list[threading.Thread] = []
_NAMING_LOCK = threading.Lock()


def wait_for_names(timeout: float = NAME_WAIT + 5) -> None:
    """Wait for chats still waiting for their session's name."""
    with _NAMING_LOCK:
        waiting = list(_NAMING)
    for thread in waiting:
        thread.join(timeout)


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


def chosen_thinking(session_id: str) -> str | None:
    """The thinking level last picked in a chat of this session, for harnesses whose session
    doesn't keep it (Claude Code's effort)."""
    return next((r["thinking_choice"] for r in reversed(runs.history())
                 if r.get("session_id") == session_id and r.get("thinking_choice")), None)


_model = drivers.wire_model


class Busy(Exception):
    """A command that needs the agent idle came while it works, or while another such
    command holds the chat (`command` names it)."""

    def __init__(self, message: str, command: str | None = None):
        super().__init__(message)
        self.command = command


class BadArgs(ValueError):
    """A command's arguments don't fit (such as a thinking level the model doesn't have)."""


class Aborted(Exception):
    """A command that Stop ended (`/compact`)."""


class Timeout(AgentError):
    """The harness didn't answer a command in time (it may still)."""


def _tidy(text: str) -> str:
    """A harness's error output as one line for people: its last line that isn't part of a
    traceback, with paths in your home folder shortened to `~`. A message in a box drawn
    with box characters (Typer's errors) is that line, unboxed."""
    lines = _unboxed([line.rstrip() for line in text.splitlines() if line.strip()])
    lines = [line for line in lines if not line[0].isspace()
             and not line.startswith(("Traceback (most recent call last)", "During handling",
                                      "The above exception"))]
    last = lines[-1].strip() if lines else ""
    return _home_short(last)[:300]


BOX = "╭╮╰╯─│┌┐└┘├┤━┃"


def _unboxed(lines: list[str]) -> list[str]:
    """Lines with each box (`╭─ Error ─╮`, `│ text │`, `╰─╯`) replaced by its text joined
    into one line."""
    out: list[str] = []
    inside: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped[:1] in ("│", "┃"):
            inside.append(stripped.strip("│┃ "))
            continue
        if inside and stripped and all(c in BOX or c.isspace() for c in stripped):
            out.append(" ".join(t for t in inside if t))  # the bottom edge: the box ends
            inside = []
            continue
        if inside:
            out.append(" ".join(t for t in inside if t))
            inside = []
        if stripped[:1] in ("╭", "┌") or (stripped and all(c in BOX for c in stripped)):
            continue  # a top edge (it may hold a title, such as `Error`)
        out.append(line)
    if inside:
        out.append(" ".join(t for t in inside if t))
    return out


def _home_short(text: str) -> str:
    home = str(Path.home())
    return text.replace(home + "/", "~/").replace(home, "~") if len(home) > 1 else text


class Chat:
    def __init__(self, agent_name: str, session_id: str | None = None,
                 model: str | None = None, thinking: str | None = None):
        """`model` (`provider/id`) and `thinking` start it on that model and level, for this
        conversation only, as `set_model` and `set_thinking` would."""
        self.agent = self._agent(agent_name, session_id, model)
        self.harness = harnesses.get(self.agent.harness)
        self.driver = drivers.get(self)
        # A harness that takes the id of a new session gets one now (Claude Code).
        preset = session_id or (str(uuid.uuid4()) if self.harness.presets_chat_session
                                else None)
        cmd = self.harness.rpc(self.agent, preset)
        if cmd is None:
            raise AgentError(f"{self.harness.name} can't chat from apps")
        self.id = runs.new_id()
        self.resumed = session_id
        self.session_id: str | None = preset
        self.busy = False
        self.closed = False
        self._turn_at = _now()  # when the agent's turn began (`replying`)
        self._asked: float | None = None  # a message was sent, and it hasn't begun on it yet
        self.activity = time.monotonic()
        self.events: list[dict] = []  # {"seq": n, "type": ..., ...}
        self.model: dict | None = None
        self.thinking: str | None = None
        self.levels: list[str] = []  # the model's thinking levels, as last asked
        self._recorded = False  # the run's start is in runs.jsonl
        self._sent = False  # a message was sent: the run noted `sent: true`
        self._seq = 0
        self._cond = threading.Condition()
        self._replies: dict[str, dict] = {}
        self._next_request = 0
        self._stderr = ""
        self._write = threading.Lock()
        self._calls: dict[str, tuple[dict, float]] = {}  # running tool calls by call id
        # Subagents this chat's agent started (their latest summary, by id), and whether it
        # may start more: the agent's setting until the chat changes it (`set_subagents`).
        self.subagents: dict[str, dict] = {}
        # Whether its agent may start subagents, as Tau says (None: a harness without them).
        self.subagents_enabled: bool | None = None
        self._subagents_chosen: bool | None = None
        self._context_files: tuple[object, context.ContextFiles] | None = None  # per agent
        # Tool calls in this conversation by the name the agent calls the tool, from its saved
        # session and then live.
        self.tool_uses: Counter[str] = Counter(self._uses(session_id) if session_id else {})
        # Requests share the process; a command that needs the agent idle (compact, export,
        # reload, ...) holds it alone: `_holder` names it, `_users` counts requests in flight.
        self._gate = threading.Condition()
        self._holder: str | None = None
        self._users = 0
        self._waiting = 0  # requests waiting for a command to end
        self._aborts = 0  # Stops that ended a /compact
        self._restart_pending = False  # Stop killed the process under /compact
        # Each process is a generation; a reader whose process was replaced (or killed by
        # Stop) only drains it to the log.
        self._gen = 0
        self._ended = False  # `closed` event sent
        self._context: dict[str, fingerprints.Seen] | None = None
        self._auto: dict[str, fingerprints.Seen] | None = None  # read automatically
        self.started_at: str | None = None  # when the current process started
        self._untitled = False  # its next message names the conversation (set once started)
        self._naming = False  # waiting for the harness's name for the session (`sessionName`)
        # What you might send next, shown in apps' empty message box. `_turn` is the finished
        # turn one may still come for: anything that makes it stale clears it (`_unsuggest`).
        self.suggestion: str | None = None
        self._turn: object | None = None
        self._clean = False  # a turn began, and had no error or Stop so far
        self._queued = False  # messages wait for the agent
        self._followers = 0  # event streams open on this chat
        self._pausing = threading.Lock()
        self.log = runs.log_path(self.agent.name, self.id)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self._spawn(cmd, log_mode="w")
        try:
            state = self.driver.start(START_TIMEOUT)
            self.session_id = state.get("session_id") or preset
            self._state(state)
            self._read_subagents()
            self._read_levels()
            self.driver.read_tools()
            self._context = fingerprints.snapshot(self.agent)  # never fails
            self._auto = fingerprints.auto_snapshot(self.agent)  # never fails
            # A new conversation takes the name the harness gives it (see `say`).
            self._untitled = not session_id or not self._has_turns(session_id)
            if self._untitled:  # (Tau calls no model for a conversation with nothing in it)
                self.driver.check_suggestions()
            recalled = None  # the level picked in this conversation, if its session forgets
            if thinking is None and session_id and not self.driver.keeps_thinking:
                thinking = recalled = chosen_thinking(session_id)
            if thinking and thinking != self.thinking:  # before it's recorded: may refuse
                try:
                    self.set_thinking(thinking)
                except BadArgs:
                    if not recalled:
                        raise  # (one picked for another model: its own level stays)
            record = {"resumed_from_session": session_id} if session_id else {}
            if model:  # opening the conversation again starts it on this model too
                record["model_choice"] = model
            if thinking and thinking == self.thinking and not self.driver.keeps_thinking:
                record["thinking_choice"] = thinking
            runs.start(self.id, agent=self.agent.name, harness=self.harness.name,
                       session_id=self.session_id, log=str(self.log), mode="chat", via="api",
                       sent=False, **record)
            self._recorded = True
        except BaseException:
            self.close(record=False)
            raise

    @property
    def commands(self) -> tuple[str, ...]:
        """The slash commands tlon runs for this chat."""
        return self.harness.commands

    @staticmethod
    def _agent(name: str, session_id: str | None, model: str | None = None):
        """The agent as agent.toml says, with `model`, else the model picked in this
        conversation (if any), over agent.toml's."""
        agent = registry.get(name)
        choice = model or (chosen_model(session_id) if session_id else None)
        if choice:
            harness = harnesses.get(agent.harness)
            agent = dataclasses.replace(agent, models={**agent.models, harness.name: choice})
        return agent

    def _spawn(self, cmd: list[str], log_mode: str) -> None:
        harnesses.prepare(self.agent)
        try:
            env = subagents.environ(self.agent, self.harness.name,
                                    connections.environ(self.agent))
            if self._subagents_chosen is not None and self.harness.name == "tau":
                env[subagents.ENABLED_ENV] = "1" if self._subagents_chosen else "0"
            proc = subprocess.Popen(
                cmd, cwd=self.agent.path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
        except FileNotFoundError:
            raise AgentError(f"{Path(cmd[0]).name} not found on PATH") from None
        except OSError as exc:  # not executable, too many processes, ...
            raise AgentError(f"couldn't start {Path(cmd[0]).name}: "
                             f"{exc.strerror or type(exc).__name__}") from None
        with self._cond:
            closed = self.closed  # closed while a reload started it
            if not closed:
                self._gen += 1
                gen = self._gen
                self.proc = proc
                self.started_at = _now()
                self._stderr = ""
                self._queued = self._clean = False
                self.driver.reset()
        if closed:
            _stop(proc)
            raise AgentError("the chat was closed")
        self._reader = threading.Thread(target=self._read, args=(proc, gen, log_mode),
                                        daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, args=(proc, gen),
                                               daemon=True)
        self._stderr_reader.start()

    def _state(self, state: dict) -> None:
        """Take the model, thinking level and (while waiting for it) the session's name from
        the driver's `state`."""
        self.model = state.get("model") or self.model
        self.thinking = state.get("thinking")
        name = state.get("name")
        if self._naming and isinstance(name, str) and name.strip():
            self._take_name(name)

    def _read_levels(self) -> None:
        """The current model's thinking levels, kept for `info`."""
        try:
            self.levels = self.driver.thinking_levels()
        except AgentError:
            self.levels = []

    def _read_tools(self) -> None:
        """Ask the harness for its tools again; a `tools` event if they changed (a reload,
        an extension turned on or off)."""
        try:
            changed = self.driver.read_tools()
        except AgentError:
            return
        if changed:
            self._emit(self._track({"type": "tools"}))

    def _uses(self, session_id: str) -> Counter[str]:
        """Tool calls in a saved session, by tool name."""
        file = self.harness.session_file(session_id)
        try:
            messages = self.harness.messages(file.read_text(encoding="utf-8",
                                                            errors="replace")) if file else []
        except Exception:  # never fail opening a chat over this
            return Counter()
        return Counter(p.get("name") for m in messages if m.get("role") == "assistant"
                       for p in m.get("parts") or []
                       if p.get("type") == "tool" and isinstance(p.get("name"), str))

    def tools(self) -> dict:
        """The agent's tools (None if the harness can't say), each with how often this
        conversation called it, and Claude Code's MCP servers with their status."""
        listed = self.driver.toolbox
        with self._cond:
            uses = dict(self.tool_uses)
        return {"tools": None if listed is None else [
                    {k: v for k, v in t.items() if k != "key"} | {"used": uses.get(t["key"], 0)}
                    for t in listed],
                "mcp_servers": self.driver.mcp_servers}

    def _read_subagents(self) -> None:
        """Whether its new process lets the agent start subagents: Tau's own settings, with
        tlon's environment (and a switch from the app) on top. None for a harness, or an
        older Tau, without them."""
        self.subagents_enabled = None
        if self.harness.name != "tau":
            return
        try:
            data = self._call("get_subagents", timeout=START_TIMEOUT)
        except AgentError:
            return
        if isinstance(data.get("enabled"), bool):
            self.subagents_enabled = data["enabled"]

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
        """The error for a harness process that has exited, with the last line of its
        stderr. Waits briefly for the stderr reader, so what the process wrote before exiting
        is in it."""
        if self.proc.poll() is not None:
            self._stderr_reader.join(timeout=2)
        detail = _tidy(self._stderr)
        return AgentError(f"{self.harness.name} stopped" + (f": {detail}" if detail else ""))

    @contextmanager
    def _shared(self, timeout: float):
        """Use the process alongside other requests. A short command holding it alone is
        waited for, up to `timeout`; `/compact` isn't (Tau answers nothing while it
        compacts)."""
        deadline = time.monotonic() + timeout
        with self._gate:
            self._waiting += 1  # a command coming next lets these in first
            try:
                while self._holder is not None:
                    left = deadline - time.monotonic()
                    if self._holder == "compact" or left <= 0:
                        raise Busy(f"the chat is busy running /{self._holder}", self._holder)
                    self._gate.wait(left)
            finally:
                self._waiting -= 1
                self._gate.notify_all()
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
        meanwhile, and Busy if the agent is working."""
        with self._gate:
            while self._waiting and self._holder is None:  # requests waiting go first
                self._gate.wait()
            if self._holder is not None:
                raise Busy(f"the chat is busy running /{self._holder}", self._holder)
            self._holder = name
            while self._users:  # requests already sent finish first (each has a timeout)
                self._gate.wait()
        try:
            if self.closed:
                raise self._stopped()
            self._wait_idle(name)
            self.activity = time.monotonic()
            self._unsuggest()
            yield
        finally:
            self.activity = time.monotonic()
            self._release()

    def _wait_idle(self, name: str) -> None:
        """Busy unless the agent is idle. Just after a reply ends, Tau can still say it's
        streaming for a moment: ask again for about a second."""
        deadline = time.monotonic() + 1
        while True:
            if self.busy:
                raise Busy(f"/{name} waits until the agent is done replying")
            if not self.driver.state()["streaming"]:
                return
            if time.monotonic() > deadline:
                raise Busy(f"/{name} waits until the agent is done replying")
            time.sleep(0.1)

    def _release(self) -> None:
        """Let other requests in again; first, if Stop killed the process under /compact,
        start it again (atomically with the check, so a Stop can't slip in between)."""
        while True:
            with self._gate:
                if not self._restart_pending:
                    self._holder = None
                    self._gate.notify_all()
                    return
                self._restart_pending = False
            try:
                self._restart(self.agent)
            except AgentError:
                pass  # the chat has ended (`closed` event)

    @property
    def running(self) -> str | None:
        """The command holding the chat, if any."""
        return self._holder

    @property
    def working(self) -> bool:
        """Replying, running a command, or with subagents still going (a background one
        outlives the turn that started it: the chat isn't idle)."""
        return self.busy or self._holder is not None or bool(self.running_subagents())

    def _on_turn(self) -> bool:
        asked = self._asked
        return not self.closed and (
            self.busy or self.driver.delegating or bool(self.running_subagents())
            or (asked is not None and time.monotonic() - asked < TAKEN))

    @property
    def replying(self) -> str | None:
        """Since when the agent has been on its turn, its subagents' work included; None while
        it's yours. A command (`/compact`, a model switch) is no turn."""
        return self._turn_at if self._on_turn() else None

    def _begin_turn(self) -> None:
        with self._cond:
            if not self._on_turn():
                self._turn_at = _now()

    def request(self, kind: str, timeout: float = REPLY_TIMEOUT, **fields) -> dict:
        """Send a command and wait for its response; returns the response's `data`."""
        with self._shared(timeout):
            return self._call(kind, timeout, **fields)

    def _call(self, kind: str, timeout: float = REPLY_TIMEOUT, **fields) -> dict:
        """Send the harness a request (encoded by the driver) and wait for its reply:
        `{"success", "data", "error"}`. Returns `data`."""
        with self._cond:
            self._next_request += 1
            request_id = f"tlon-{self._next_request}"
            proc = self.proc
        self._send(self.driver.request(request_id, kind, fields))
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._replies:
                left = deadline - time.monotonic()
                if self.closed or proc.poll() is not None:
                    break
                if left <= 0:
                    raise Timeout(f"{self.harness.name} didn't answer `{kind}` in {timeout:g}s")
                self._cond.wait(min(left, 0.5))
            reply = self._replies.pop(request_id, None)
        if reply is None:
            raise self._stopped()
        if not reply.get("success"):
            raise AgentError(_home_short(str(reply.get("error") or f"`{kind}` failed")))
        return reply.get("data") or {}

    def say(self, text: str, auto_title: bool = True, images: list[Path] | None = None) -> str:
        """Send a message: a new prompt, or, while the agent is working, a steer that it
        reads before its next step. Returns which one it was.

        Tau names a session after its first message, with the session's model, alongside the
        reply. After the first message of a conversation with no earlier turns, tlon waits for
        that name (`sessionName` in `get_state`) and keeps it as the conversation's automatic
        title (never over one you set), with a `title` event. With `auto_title` false, tlon
        ignores the name for this conversation (Tau still names its own session). `images`
        (files in the agent's folder) go along as images where the harness takes them."""
        if not text.strip():
            raise AgentError("empty message")
        self.activity = time.monotonic()
        with self._shared(REPLY_TIMEOUT):
            self._unsuggest()
            self._begin_turn()
            self._asked = time.monotonic()
            try:
                kind = self.driver.say(text, images or [])
            except BaseException:
                self._asked = None
                raise
        with self._cond:
            first, self._untitled = self._untitled, False
            unsent, self._sent = not self._sent, True
        if unsent:  # it holds a message now: lists and search show the conversation
            runs.note(self.id, sent=True)
            search.changed()
        if self.session_id:
            active.sent(self.session_id)
        if first and self.session_id and self.driver.names_sessions:
            if not auto_title:
                titles.decline(self.session_id)
            elif self.session_id not in titles.custom():
                self._naming = True
                waiting = threading.Thread(target=self._await_name, daemon=True,
                                           name=f"name-{self.session_id}")
                with _NAMING_LOCK:
                    _NAMING[:] = [t for t in _NAMING if t.is_alive()]
                    _NAMING.append(waiting)
                waiting.start()
        return kind

    def _await_name(self) -> None:
        """Once the first turn is over, ask for the session's name every second, for up to
        `NAME_WAIT` seconds (Tau names it alongside the reply; a failed naming call falls back
        to the message's first words). Gives up quietly: the title stays the first line."""
        idle_since = None
        while self._naming and not self.closed:
            if self.busy:
                idle_since = None
                with self._cond:
                    self._cond.wait(0.5)
                continue
            now = time.monotonic()
            idle_since = idle_since or now
            try:
                with self._shared(REPLY_TIMEOUT):
                    self._state(self.driver.state())
            except Exception:  # (a restart, a slow answer: ask again next time)
                pass
            if not self._naming:
                return
            if now - idle_since >= NAME_WAIT:
                break
            with self._cond:
                self._cond.wait(NAME_EVERY)
        self._naming = False

    def _take_name(self, name: str) -> None:
        """Keep the harness's name for the session as its automatic title, and say so."""
        title = titles.first_line(" ".join(name.split()))
        with self._cond:
            if not self._naming or not title:
                return
            self._naming = False
        if self.session_id and titles.set_model_title(self.session_id, title):
            search.changed()
            self._emit({"type": "title", "title": title})

    # Suggested next messages

    def _unsuggest(self) -> None:
        """The suggestion no longer applies, nor does one still being made."""
        with self._cond:
            self._turn = None
            if self.suggestion is not None:
                self.suggestion = None
                self._emit({"type": "suggestion", "text": None})

    def _turn_over(self) -> None:
        """The agent is done: a suggestion may come for this turn, unless it had an error or
        a Stop, messages are queued, or subagents still run."""
        with self._cond:
            clean, self._clean = self._clean, False
            if clean and not self._queued and not self.driver.delegating \
                    and not self.running_subagents():
                self._turn = object()

    def _suggest_soon(self, text: str | None = None) -> None:
        turn = self._turn
        if turn is not None:  # (the reader calls this: it can't wait for an answer)
            threading.Thread(target=self._suggest, args=(turn, text), daemon=True).start()

    def _suggest(self, turn: object, text: str | None = None) -> None:
        """Suggest `text` (Claude Code's), else what Tau answers, unless the turn it's for is
        over with by then. Requests skip the gate, so nothing waits for them."""
        try:
            if not suggestions.enabled() \
                    or (self.driver.context()["percent"] or 0) > suggestions.FULL:
                return
            if text is None:
                text = self.driver.suggest(lambda: self._turn is turn)
        except AgentError:
            return
        text = suggestions.plain(text)
        with self._cond:
            if text is not None and self._turn is turn:
                self.suggestion = text
                self._emit({"type": "suggestion", "text": text})

    def suggestions_switched(self) -> None:
        """The setting changed: an open chat follows it at once."""
        if not suggestions.enabled():
            self._unsuggest()
        threading.Thread(target=self._pause_suggestions, daemon=True).start()

    def _pause_suggestions(self) -> None:
        with self._pausing:  # in turn, each with the setting as it is by then
            try:
                self.driver.pause_suggestions(not suggestions.enabled())
            except AgentError:
                pass  # it keeps making them: `_suggest` drops them

    def _has_turns(self, session_id: str) -> bool:
        """Whether a saved session already has a message of yours, not counting tlon's
        commands such as a model switch (True if unsure, or if its file is gone but tlon
        recorded runs on it)."""
        file = self.harness.session_file(session_id)
        if file is None:
            return any(r.get("session_id") == session_id for r in runs.history())
        try:
            messages = self.harness.messages(file.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return True
        return any(m.get("role") == "user" and not m.get("control") for m in messages)

    def models(self) -> dict:
        """The models the harness offers this chat, and the one it uses now."""
        with self._shared(REPLY_TIMEOUT):
            models = self.driver.models()
        return {"current": self.model, "models": models}

    def set_model(self, provider: str, model: str) -> dict:
        """Switch the chat's model; its next model call uses it. Only this conversation:
        the harness's default (which Tau's switch also sets) is put back, and reopening the
        conversation starts it with this model."""
        self.activity = time.monotonic()
        # The chat first, then the switch lock: a command holding the chat takes it too.
        with self._shared(REPLY_TIMEOUT), _SWITCH, _kept(self.harness.model_settings()):
            found = self.driver.set_model(provider, model)
            self._unsuggest()
        self.model = found or {"provider": provider, "id": model, "name": model}
        runs.note(self.id, model_choice=f"{self.model['provider'] or provider}/"
                                       f"{self.model['id']}")
        try:  # the new model may not have the thinking level: the harness picks another
            with self._shared(REPLY_TIMEOUT):
                self._state(self.driver.state())
                self._read_levels()
        except (AgentError, Busy):
            pass
        return {"current": self.model}

    def abort(self) -> dict:
        """Stop what the agent is doing. A running /compact can't be stopped from inside
        Tau: its process is killed and started again on the same session (Tau saves the
        compaction only once it's done, so nothing is half saved). Returns
        `{"stopped": "compact"}` then, else `{}`."""
        self.activity = time.monotonic()
        self._clean = False
        with self._gate:
            compacting = self._holder == "compact"
            if compacting:
                self._aborts += 1
                self._restart_pending = True
                with self._cond:
                    self._gen += 1  # its reader mustn't end the chat
                    proc = self.proc
        if not compacting:
            with self._shared(REPLY_TIMEOUT):
                self.driver.abort()
            return {}
        proc.kill()
        with self._gate:  # until /compact has ended and the process is back
            deadline = time.monotonic() + START_TIMEOUT + 15
            while self._holder == "compact" and time.monotonic() < deadline:
                self._gate.wait(deadline - time.monotonic())
        return {"stopped": "compact"}

    # Slash commands: tlon runs them for the app; nothing is sent to the agent as a message

    def session(self) -> dict:
        """The conversation's context use, tokens, cost and messages (any time, also while
        the agent replies)."""
        with self._shared(REPLY_TIMEOUT):
            stats = self.driver.session()
            self._state(self.driver.state())
        return {**stats, "model": self.model, "thinking": self.thinking,
                "session_id": stats.get("session_id") or self.session_id,
                "session_file": stats.get("session_file")}

    def compact(self, instructions: str | None = None) -> dict:
        """Summarize the conversation so far for the model (the harness saves it in the
        session). `instructions` says what to keep. Aborted if Stop ends it."""
        aborts = self._aborts
        try:
            with self._alone("compact"):
                return self.driver.compact(instructions, COMPACT_TIMEOUT)
        except AgentError:
            if self._aborts != aborts:  # the process is back by now
                raise Aborted("stopped: the conversation wasn't compacted") from None
            raise

    def thinking_levels(self) -> dict:
        """The thinking levels the chat's model has, and the one it uses now."""
        with self._shared(REPLY_TIMEOUT):
            levels = self.levels = self.driver.thinking_levels()
            self._state(self.driver.state())
        return {"current": self.thinking, "levels": levels}

    def set_thinking(self, level: str) -> dict:
        """Switch the thinking level for this conversation only, like `set_model`: Tau also
        saves it as the model's default, which tlon puts back. Tau keeps the level in the
        session, so reopening the conversation (or reloading it) starts with it."""
        with self._alone("thinking"):
            levels = self.driver.thinking_levels()
            if level not in levels:
                raise BadArgs(f"{level!r} isn't a thinking level of this model; it has: "
                              f"{', '.join(levels)}" if levels else
                              "this model has no thinking levels")
            with _SWITCH, _kept(self.harness.model_settings()):
                self.driver.set_thinking(level)
            self.thinking = level
        if self._recorded and not self.driver.keeps_thinking:  # opening it again sets it
            runs.note(self.id, thinking_choice=level)
        return {"current": level}

    def export(self, name: str) -> dict:
        """Save the conversation as HTML in ~/Downloads, as `<name>.html` (numbered if
        taken)."""
        with self._alone("export"):
            path = exports.reserve(name)
            try:
                written = self.driver.export(path, EXPORT_TIMEOUT)
            except Timeout:  # it may still write the file: leave it
                raise AgentError(f"{self.harness.name} is still exporting; "
                                 f"~/Downloads/{path.name} may still finish") from None
            except BaseException:
                exports.discard(path)
                raise
            if not exports.same(written, path):
                exports.discard(path)
                raise AgentError(f"{self.harness.name} saved the export somewhere else")
        return {"path": str(path)}

    def reload(self) -> dict:
        """Restart the harness process on the same session, so it reads its context files
        and skills again. Same chat (id, events), model and thinking level."""
        with self._alone("reload"):
            if self.running_subagents():  # a new process would end them
                raise Busy("/reload waits until its subagents finish")
            started = time.monotonic()
            try:
                agent = self._agent(self.agent.name, self.session_id)  # agent.toml again
            except AgentError as exc:  # it's broken: say where, without the folders
                text = str(exc).replace(f"{self.agent.path}/", "")
                raise AgentError(_home_short(text)) from None
            before = self._context
            self._restart(agent)
        return {"context_files": fingerprints.compare(before, self._context),
                "seconds": round(time.monotonic() - started, 1)}

    def _restart(self, agent) -> None:
        """Holding the chat: stop its process and start a new one on the same session. If
        it doesn't start, the chat ends (`closed`) and AgentError says why."""
        cmd = self.harness.rpc(agent, self.session_id)
        if cmd is None:
            raise AgentError(f"{self.harness.name} can't chat from apps")
        self._retire()
        self.agent = agent
        try:
            self._spawn(cmd, log_mode="a")
            state = self.driver.start(START_TIMEOUT)
        except AgentError:
            self._end()  # the chat can't go on
            raise
        self._state(state)
        self._read_subagents()
        self._read_levels()
        self._read_tools()
        self._context = fingerprints.snapshot(agent)  # never fails
        self._auto = fingerprints.auto_snapshot(agent)  # never fails

    def _retire(self) -> None:
        """Stop the process without ending the chat: from here its reader only drains it to
        the log; it's reaped, and its readers finish before the next process starts."""
        with self._cond:
            self._gen += 1
            old = self.proc
        _stop(old)
        self._reader.join(timeout=10)  # ends at the end of the process's output
        self._stderr_reader.join(timeout=2)
        with self._cond:
            self._replies.clear()
            self._calls.clear()
            ended = [s for s in self.subagents.values() if s["status"] in subagents.ACTIVE]
        self.busy, self._asked = False, None
        for summary in ended:  # they ended with the process
            self._emit(self._track({"type": "subagent",
                                    "subagent": {**summary, "status": "stopped"}}))

    # Reading the harness

    def _current(self, gen: int) -> bool:
        return gen == self._gen

    def _read(self, proc: subprocess.Popen, gen: int, log_mode: str) -> None:
        with self.log.open(log_mode, encoding="utf-8") as log:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                if not self._current(gen):
                    continue  # replaced: drain it to the log only
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                answer = self.driver.reply(event)
                if answer is not None:
                    with self._cond:
                        self._replies[answer[0]] = answer[1]
                        self._cond.notify_all()
                    continue
                for out in self.driver.events(event, self.agent.path):
                    if not self._event(out, gen):
                        break
        with self._cond:
            if not self._current(gen):  # a reload or Stop replaced it: the chat goes on
                return
        self._end()

    def _event(self, out: dict, gen: int | None = None) -> bool:
        """Emit an app event from the harness (`busy` also sets `busy`). False if the
        process it came from has been replaced (`gen`): nothing is emitted."""
        with self._cond:
            if gen is not None and not self._current(gen):
                return False
            if out["type"] == "busy":
                if out["busy"]:
                    self._begin_turn()
                self.busy, self._asked = out["busy"], None
                if self.busy:
                    self._unsuggest()
                    self._clean = True
                else:
                    self._turn_over()
            elif out["type"] == "error":
                self._clean = False
            elif out["type"] == "queue":
                self._queued = bool(out["steering"] or out["follow_up"])
        if out["type"] == "suggestion":  # Claude Code's
            self._suggest_soon(out["text"])
            return True
        self._emit(self._track(out))
        if out["type"] == "busy" and self._followers and self.driver.asks_suggestions \
                and self.driver.can_suggest:
            self._suggest_soon()
        return True

    def _end(self) -> None:
        """The process ended (or never started again): say so once, and close."""
        with self._cond:
            ended, self._ended = self._ended, True
        if not ended:
            self._unsuggest()
            self._emit({"type": "closed"})
        self.close()

    def _track(self, event: dict) -> dict:
        """Tool calls: a call's end carries what its start said (arguments, title) and how
        long it ran; the start carries when it began."""
        if event["type"] == "subagent":
            with self._cond:
                self.subagents[event["subagent"]["id"]] = event["subagent"]
        elif event["type"] == "subagents_settings":
            self.subagents_enabled = event["enabled"]
        elif event["type"] == "tools":
            event.update(self.tools())
        call = event.get("call")
        if call and call.get("path") and call.get("kind") in ("write", "edit"):
            call["context"] = call["path"] in self._context_of()
        if event["type"] == "tool_start" and call:
            call["started_at"] = _now()
            if isinstance(call.get("name"), str):
                with self._cond:
                    self.tool_uses[call["name"]] += 1
            self._calls[call.get("call_id") or ""] = (call, time.monotonic())
        elif event["type"] == "tool_end" and call:
            started = self._calls.pop(call.get("call_id") or "", None)
            if started:
                event["call"] = call = {**started[0], **call}
                call.setdefault("duration_s", round(time.monotonic() - started[1], 3))
            call["ended_at"] = _now()
        return event

    def _context_of(self) -> context.ContextFiles:
        """Which files are the agent's context (built once per agent.toml it runs with)."""
        if self._context_files is None or self._context_files[0] is not self.agent:
            self._context_files = (self.agent, context.ContextFiles(self.agent))
        return self._context_files[1]

    def _read_stderr(self, proc: subprocess.Popen, gen: int) -> None:
        for line in proc.stderr:
            if self._current(gen):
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
        with self._cond:
            self._followers += 1
        try:
            while True:
                batch = self.wait(after, heartbeat)
                if batch:
                    after = batch[-1]["seq"]
                yield batch
                if self.closed and not self._newer(after):
                    return
        finally:
            with self._cond:
                self._followers -= 1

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
            suggested = self.driver.suggested
            runs.end(self.id, code, **({"usage": usage} if usage else {}),
                     **({"suggestions": suggested} if any(suggested.values()) else {}))

    def info(self) -> dict:
        before = self._context
        now = fingerprints.snapshot(self.agent) if before is not None else None
        auto = self._auto
        auto_now = fingerprints.auto_snapshot(self.agent) if auto is not None else None
        return {"chat_id": self.id, "agent": self.agent.name, "harness": self.harness.name,
                "session_id": self.session_id, "model": self.model, "thinking": self.thinking,
                "busy": self.busy, "running": self.running, "closed": self.closed,
                "last_seq": self._seq, "commands": list(self.commands),
                "started_at": self.started_at,
                "context_changed": fingerprints.changed(self.agent, before, now),
                "context_read": fingerprints.read(before, now),
                "context_auto": fingerprints.auto(auto, auto_now),
                "subagents_enabled": self.subagents_enabled,
                "subagents": self.running_subagents(), "suggestion": self.suggestion,
                "capabilities": self.capabilities(), "account": self.driver.account,
                **self.tools()}

    def capabilities(self) -> dict:
        """What the chat offers, for apps to show only what works."""
        return {"commands": list(self.commands), "attachments": True,
                "images": self.driver.images, "subagents": self.harness.name == "tau",
                "suggestions": self.driver.can_suggest,
                "thinking": {"label": self.driver.thinking_label, "levels": list(self.levels)}}

    def running_subagents(self) -> list[dict]:
        """The subagents still queued or running, oldest first."""
        with self._cond:
            found = [s for s in self.subagents.values() if s["status"] in subagents.ACTIVE]
        return sorted(found, key=lambda s: s.get("created_at") or "")

    def set_subagents(self, enabled: bool) -> dict:
        """Let this chat's agent start subagents, or not, from its next turn (and after a
        reload). Subagents already running keep going."""
        if not isinstance(enabled, bool):
            raise ValueError("`enabled` must be true or false")
        data = self.request("set_subagents", enabled=enabled)  # Tau sends the event
        self._subagents_chosen = self.subagents_enabled = bool(data.get("enabled", enabled))
        try:  # its tools may come and go with it
            with self._shared(REPLY_TIMEOUT):
                self._read_tools()
        except Busy:
            pass
        return {"enabled": self.subagents_enabled, "max_depth": data.get("maxDepth")}

    def steer_subagent(self, subagent_id: str, text: str) -> dict:
        """Send a running subagent a message it reads before its next step."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("`text` must be a message")
        return subagents.plain(self.request("steer_subagent", subagentId=subagent_id,
                                            message=text))

    def stop_subagent(self, subagent_id: str) -> dict:
        """Stop a subagent (and the ones it started)."""
        return subagents.plain(self.request("stop_subagent", subagentId=subagent_id))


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
        self._opening: dict[str, threading.Lock] = {}  # by session: one start at a time
        self.idle_limit = idle_limit
        threading.Thread(target=self._reap, daemon=True).start()

    def open(self, agent: str, session_id: str | None = None, model: str | None = None,
             thinking: str | None = None) -> Chat:
        """The chat on `session_id` (a new conversation without one), on `model`
        (`provider/id`) and `thinking` when given: a chat already open on the session
        switches to them."""
        if not session_id:
            return self._add(Chat(agent, model=model, thinking=thinking))
        # Two opens of one session at once: the second waits for the first's chat rather
        # than start a second harness process on the same session file. The global lock
        # isn't held while the harness starts.
        with self._lock:
            opening = self._opening.setdefault(session_id, threading.Lock())
        with opening:
            with self._lock:
                found = next((c for c in self._chats.values()
                              if c.session_id == session_id and not c.closed), None)
            if found is None:
                return self._add(Chat(agent, session_id, model, thinking))
        current = found.model or {}
        if model and model != f"{current.get('provider')}/{current.get('id')}":
            found.set_model(*model.split("/", 1))
        if thinking and thinking != found.thinking:
            found.set_thinking(thinking)
        return found

    def _add(self, chat: Chat) -> Chat:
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
