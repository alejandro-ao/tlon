"""Harness adapters: turn an agent and a request into a command line.

Headless runs always use the harness's JSON event stream: it is saved as the run log,
`final_text` pulls the agent's last reply out of it, and `usage` its model, tokens and cost.
"""

import functools
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Protocol

from tlon import AgentError, paths, subagents, suggestions, threads
from tlon.manifest import Agent

NAMES = ("tau", "pi", "claude")


class Harness(Protocol):
    name: str
    # True if `chat` can start the session under an id tlon picks; otherwise the CLI finds
    # the session a chat created with `sessions`.
    presets_chat_session: bool
    rpc_models: bool  # its RPC mode lists models and switches a chat's model
    commands: tuple[str, ...]  # slash commands tlon runs for its chats (`Chat`)
    driver: str | None  # how `Chat` talks to its RPC mode (`drivers.DRIVERS`); None: no chats

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]: ...

    def sessions(self, agent: Agent) -> list[str]:
        """The agent's session ids, newest first; used to find the session a chat created."""
        ...

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str],
            ideas: bool = False) -> list[str]:
        """`ideas`: with tlon's instruction to leave some at the end (`notes`), for a job."""
        ...

    def resume(self, agent: Agent, session_id: str, prompt: str | None, extra: list[str],
               ideas: bool = False) -> list[str]: ...

    def final_text(self, output: str) -> str: ...

    def usage(self, output: str) -> dict:
        """`model`, `tokens` and `cost_usd` from a run's event stream; keys it can't tell are
        left out. A zero cost (e.g. a subscription) is left out too, so it never reads as free."""
        ...

    def transcript(self, output: str) -> list[dict]:
        """A run's steps for people to read: `{"kind": "user" | "text" | "thinking" | "tool" |
        "result" | "error", "text": ..., "name": tool name for tool and result}`, long text cut."""
        ...

    def session_file(self, session_id: str) -> Path | None:
        """Where the harness saved this session, if it still exists."""
        ...

    def session_name(self, session_id: str, file: Path | None = None) -> str | None:
        """The name the harness keeps for the session (Tau names each one after its first
        message), if any; `file` is its session file, if already found."""
        ...

    def model_settings(self) -> list[Path]:
        """Files where switching a chat's model also saves it as the harness's default for
        every session; tlon puts them back, so a switch stays in its chat."""
        ...

    def messages(self, text: str) -> list[dict]:
        """A saved session as plain messages (see `threads`), following its current branch:
        the last message back through its parents."""
        ...

    def thread(self, text: str) -> list[dict]:
        """A saved session as steps (the transcript's format, plus `id`, `at` and tool
        fields): `threads.steps` of `messages`."""
        ...

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        """A long-running process that takes JSONL commands on stdin and streams events on
        stdout (its `driver` speaks the protocol), continuing `session_id` if given (a new
        session's id for adapters that preset it). None if this adapter can't chat that way."""
        ...

    def rpc_events(self, event: dict, root: Path | None = None) -> list[dict]:
        """Chat events for apps from one RPC event: `partial` (the reply so far, as steps),
        `step` (finished steps), `tool_start`, `tool_output`, `tool_end`, `queue`,
        `activity`, `busy`, `error`. `root` is the agent's folder, for tool titles."""
        ...


SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def _find(root: Path, session_id: str, *patterns: str) -> Path | None:
    if not SESSION_ID.match(session_id) or not root.is_dir():
        return None
    for pattern in patterns:
        match = next(iter(sorted(root.glob(pattern.format(id=session_id)))), None)
        if match:
            return match
    return None


def _events(output: str):
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def pi_usage(output: str) -> dict:
    """Usage from a Pi-style event stream (Tau, pi): each finished assistant message carries
    its model and that call's tokens and cost; each subagent's end and suggested message
    (Tau), what it spent."""
    model, tokens, cost = None, 0, 0.0
    for event in _events(output):
        if event.get("type") == "extension_event" and event.get("extension") == "subagents" \
                and event.get("event") == "subagent_end" and isinstance(event.get("data"), dict):
            spent = subagents.plain(event["data"])
            tokens += spent["tokens"]
            cost += spent["cost_usd"] or 0.0
            continue
        message = event.get("message")
        if event.get("type") == "response" and event.get("command") == "suggest_prompt" \
                and isinstance(event.get("data"), dict):  # a chat's suggested next message
            usage = event["data"].get("usage") or {}
            tokens += usage.get("totalTokens") or 0
            cost += (usage.get("cost") or {}).get("total") or 0.0
            continue
        if event.get("type") != "message_end" or not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        model = message.get("model") or model
        usage = message.get("usage") or {}
        tokens += usage.get("totalTokens") or 0
        cost += (usage.get("cost") or {}).get("total") or 0.0
    return _usage(model, tokens, cost)


STEP_LIMIT = 4000


def _step(kind: str, text, name: str | None = None) -> dict | None:
    if not isinstance(text, str):
        text = json.dumps(text, indent=2, ensure_ascii=False)
    if not text.strip():
        return None
    if len(text) > STEP_LIMIT:
        text = text[:STEP_LIMIT] + f"\n… ({len(text) - STEP_LIMIT} more characters in the log)"
    step = {"kind": kind, "text": text}
    if name:
        step["name"] = name
    return step


def _text(content) -> str:
    """Plain text of a message's content: a string, or a list of text parts."""
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or []
                   if isinstance(p, dict) and p.get("type") == "text")


def _assistant_steps(parts, tool_type: str, args_key: str) -> list[dict | None]:
    """Steps of one assistant message; adjacent text parts are one step."""
    steps: list[dict | None] = []
    text: list[str] = []

    def flush():
        if text:
            steps.append(_step("text", "".join(text)))
            text.clear()

    for part in parts or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            text.append(part.get("text", ""))
            continue
        flush()
        if kind == "thinking":
            steps.append(_step("thinking", part.get("thinking", "")))
        elif kind == tool_type:
            steps.append(_step("tool", part.get(args_key, {}), part.get("name")))
    flush()
    return steps


def _pi_steps(message: dict) -> list[dict | None]:
    role, content = message.get("role"), message.get("content")
    if role == "user":
        return [_step("user", _text(content))]
    if role == "toolResult":
        return [_step("result", _text(content), message.get("toolName"))]
    if role == "assistant":
        steps = _assistant_steps(content, "toolCall", "arguments")
        if message.get("stopReason") == "error":  # a model call that failed (rate limit…)
            error = message.get("errorMessage") or "the model call failed"
            steps.append(_step("error", str(error)))
        return steps
    if role == "error":
        return [_step("error", _text(content))]
    return []


def pi_transcript(output: str) -> list[dict]:
    steps = []
    for event in _events(output):
        message = event.get("message")
        if event.get("type") == "message_end" and isinstance(message, dict):
            steps += _pi_steps(message)
    return [s for s in steps if s]


def _live_steps(message: dict, root: Path | None) -> list[dict]:
    """A message from an RPC event as thread steps (no `id` or `at`)."""
    plain = threads.pi_message(message)
    if not plain:
        return []
    plain.update(entry="", at=None)
    # The agent's own messages stream whole, so a long reply isn't cut while it's written.
    found = threads.steps([plain], root, None if plain["role"] == "assistant" else
                          threads.TEXT_LIMIT)
    for step in found:
        step.pop("id", None)
    return found


def _tool_result(result) -> dict:
    """An RPC tool result (`{"content", "details"}`) as a plain result message."""
    result = result if isinstance(result, dict) else {}
    details = result.get("details")
    return {"text": threads.plain(result.get("content")),
            "images": threads.images(result.get("content")),
            "details": details if isinstance(details, dict) else {}}


def pi_rpc_events(event: dict, root: Path | None = None) -> list[dict]:
    """Tau and pi RPC: while the agent writes, each `message_update` carries the whole
    message so far; `message_end` finishes a message; `tool_execution_*` run its tool calls;
    `agent_end` reports a failed model call it won't retry; `agent_settled` ends the turn."""
    kind, message = event.get("type"), event.get("message")
    if kind == "message_update" and isinstance(message, dict):
        return [{"type": "partial", "steps": _live_steps(message, root)}]
    if kind == "message_end" and isinstance(message, dict):
        return [{"type": "step", "steps": _live_steps(message, root)}]
    if kind == "agent_end" and not event.get("willRetry"):
        # A failed model call is an error once the harness gives up on it: Tau retries some
        # (after compacting an overflowing context, or on another route) and says so here.
        messages = [m for m in event.get("messages") or [] if isinstance(m, dict)]
        last = messages[-1] if messages else {}
        if last.get("role") == "assistant" and last.get("stopReason") == "error":
            return [{"type": "error", "text": str(last.get("errorMessage")
                                                  or "the model call failed")}]
        return []
    if kind == "compaction_end" and event.get("reason") == "overflow" \
            and not event.get("willRetry") and event.get("errorMessage"):
        return [{"type": "error", "text": str(event["errorMessage"])}]
    if kind == "tool_execution_start":
        args = event.get("args")
        call = threads.tool_call({"call_id": event.get("toolCallId"),
                                  "name": event.get("toolName"),
                                  "args": args if isinstance(args, dict) else {}}, root)
        return [{"type": "tool_start", "call": call},
                {"type": "activity", "text": f"running {event.get('toolName') or 'a tool'}"}]
    if kind == "tool_execution_update":
        output, _ = threads.cut(_tool_result(event.get("partialResult"))["text"])
        return [{"type": "tool_output", "call_id": event.get("toolCallId"), "output": output}]
    if kind == "tool_execution_end":
        args = event.get("args")
        call = threads.tool_call({"call_id": event.get("toolCallId"),
                                  "name": event.get("toolName"),
                                  "args": args if isinstance(args, dict) else {}}, root)
        result = {**_tool_result(event.get("result")), "is_error": bool(event.get("isError"))}
        call = threads.finish(call, result)
        if not args:  # the end event has no arguments: don't overwrite the start's
            for key in ("args", "title", "path", "added", "removed", "diff"):
                call.pop(key, None)
        return [{"type": "tool_end", "call": call}]
    if kind == "queue_update":
        return [{"type": "queue", "steering": list(event.get("steering") or []),
                 "follow_up": list(event.get("followUp") or [])}]
    if kind == "auto_retry_start":
        return [{"type": "activity", "text": f"retrying ({event.get('attempt')} of "
                 f"{event.get('maxAttempts')}): {event.get('errorMessage') or 'error'}"}]
    if kind == "compaction_start":
        return [{"type": "activity", "text": "compacting the conversation"}]
    if kind == "agent_start":
        return [{"type": "busy", "busy": True}]
    if kind == "agent_settled":
        return [{"type": "busy", "busy": False}]
    if kind == "rpc_error":
        return [{"type": "error", "text": str(event.get("error", "unknown error"))}]
    if kind == "extension_event" and event.get("extension") == "subagents":
        return _subagent_events(event.get("event"), event.get("data"))
    return []


def _subagent_events(name, data) -> list[dict]:
    """Tau's subagents extension: a subagent started, moved on or ended (its whole summary
    each time), or the chat's subagent settings changed."""
    if not isinstance(data, dict):
        return []
    if name in ("subagent_start", "subagent_update", "subagent_end"):
        return [{"type": "subagent", "subagent": subagents.plain(data)}]
    if name == "subagents_settings":
        return [{"type": "subagents_settings", "enabled": bool(data.get("enabled")),
                 "max_depth": data.get("maxDepth")}]
    return []


def _usage(model: str | None, tokens: int, cost: float) -> dict:
    found: dict = {}
    if model:
        found["model"] = model
    if tokens:
        found["tokens"] = tokens
    if cost > 0:
        found["cost_usd"] = round(cost, 4)
    return found


def last_assistant_text(output: str) -> str:
    """Text of the last assistant message in a Pi-style JSON event stream (Tau, pi)."""
    text = ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = event.get("message") if isinstance(event, dict) else None
        if event.get("type") == "message_end" and isinstance(message, dict):
            if message.get("role") == "assistant":
                parts = message.get("content") or []
                text = "".join(
                    p.get("text", "") for p in parts
                    if isinstance(p, dict) and p.get("type") == "text"
                )
    return text


WORKSPACE_PROMPT = Path(__file__).parent / "prompts" / "workspace.md"


def workspace_prompt(agent: Agent) -> Path | None:
    """tlon's guide to the workspace, unless `agent.toml` turns it off.
    Passed like a context file; never written to the agent's folder."""
    # Tau and pi read a value that isn't a file as the prompt's text: a missing file (a
    # moved install, a checkout without it) would give the agent a bare path. Leave it out.
    return WORKSPACE_PROMPT if agent.workspace_prompt and WORKSPACE_PROMPT.is_file() else None


IDEAS_PROMPT = Path(__file__).parent / "prompts" / "ideas.md"


def notes(agent: Agent, ideas: bool = False) -> list[Path]:
    """tlon's own instructions after the agent's context files: the workspace guide,
    and with `ideas` (a job's run and its retries) to leave ideas for what to ask it next,
    unless its `agent.toml` turns either off. Every other session must start exactly as it did
    before: a changed system prompt breaks the prompt's caching."""
    found = [workspace_prompt(agent)]
    if ideas and agent.ideas and IDEAS_PROMPT.is_file():
        found.append(IDEAS_PROMPT)
    return [file for file in found if file]


OUTPUTS = "outputs"


def prepare(agent: Agent) -> None:
    """Before a session starts: with the workspace prompt on, make `outputs/` (where it sends
    files that belong to no draft) with a `.gitignore` of `*`, so plots and exports stay out
    of git. Only when there is no `outputs/` yet: one that's there, perhaps with its
    `.gitignore` deleted on purpose, is left alone. Never stops a session from starting."""
    if not workspace_prompt(agent):
        return
    folder = agent.path / OUTPUTS
    try:
        folder.mkdir()
    except OSError:  # there already (a folder, a link or a file), or the folder is read-only
        return
    try:
        fd = os.open(folder / ".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w") as out:
            out.write("# Made by tlon: what agents make here stays out of git.\n*\n")
    except OSError:
        pass


@functools.lru_cache(maxsize=64)
def _index_titles(index: str, mtime_ns: int, size: int) -> dict[str, str]:
    """A Tau session index's titles by session id, read once per version of the file."""
    found: dict[str, str] = {}
    try:
        text = Path(index).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return found
    for line in text.split("\n"):  # (not splitlines: JSON strings may hold U+2028)
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("title"), str) \
                and record["title"].strip() and isinstance(record.get("id"), str):
            found[record["id"]] = record["title"]
    return found


def tau_home() -> Path:
    """Tau's data folder: `$TAU_HOME`, else `~/.tau`."""
    value = os.environ.get("TAU_HOME")
    return Path(value).expanduser() if value else Path.home() / ".tau"


class Tau:
    name = "tau"
    presets_chat_session = False
    rpc_models = True
    driver = "pi_rpc"
    commands = ("session", "compact", "thinking", "export", "reload")

    def session_file(self, session_id: str) -> Path | None:
        """`~/.tau/sessions/<folder>/<id>.jsonl` (older sessions sit at the top level)."""
        return _find(tau_home() / "sessions", session_id, "*/{id}.jsonl", "{id}.jsonl")

    def session_name(self, session_id: str, file: Path | None = None) -> str | None:
        """The session's `title` in `index.jsonl` beside its file: the name Tau gave it after
        its first message (or one set in Tau)."""
        file = file or self.session_file(session_id)
        if file is None:
            return None
        index = file.parent / "index.jsonl"
        try:
            stat = index.stat()
        except OSError:
            return None
        return _index_titles(str(index), stat.st_mtime_ns, stat.st_size).get(session_id)

    def model_settings(self) -> list[Path]:
        # Tau's `set_model` saves the model as the default in its provider settings.
        return [tau_home() / "providers.json"]

    def _base(self, agent: Agent, ideas: bool = False) -> list[str]:
        cmd = ["tau", "--cwd", str(agent.path)]
        model = agent.models.get(self.name)
        if model:
            provider, _, name = model.partition("/")
            cmd += ["--provider", provider, "--model", name] if name else ["--model", provider]
        if agent.thinking:  # for this process only; Tau's remembered default stays
            cmd += ["--thinking", agent.thinking]
        for file in (*agent.context, *notes(agent, ideas)):
            cmd += ["--append-system-prompt", str(file)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        # Tau accepts --session-id only in print mode; the CLI finds the id afterwards.
        return [*self._base(agent), *extra]

    def sessions(self, agent: Agent) -> list[str]:
        """Ids from `tau sessions` (id, title, model, cwd; newest first) for this agent's cwd."""
        try:
            result = subprocess.run(["tau", "sessions"], cwd=agent.path, capture_output=True,
                                    text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return []
        ids = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) >= 4 and fields[-1] == str(agent.path):
                ids.append(fields[0])
        return ids

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str],
            ideas: bool = False) -> list[str]:
        return [
            *self._base(agent, ideas), "-p", "--mode", "json", "--session-id", session_id,
            *extra, prompt
        ]

    def resume(self, agent: Agent, session_id: str, prompt: str | None, extra: list[str],
               ideas: bool = False) -> list[str]:
        cmd = [*self._base(agent, ideas), "--session", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, "-p", "--mode", "json", *extra, prompt]

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        cmd = [*self._base(agent), "--mode", "rpc"]
        return [*cmd, "--session", session_id] if session_id else cmd

    def models_rpc(self, cwd: Path) -> list[str]:
        """`tau --mode rpc` in a folder with no model, context or session of an agent: to
        ask what Tau itself offers (its default model, the providers it's signed in to)."""
        return ["tau", "--cwd", str(cwd), "--mode", "rpc"]

    def rpc_events(self, event: dict, root: Path | None = None) -> list[dict]:
        return pi_rpc_events(event, root)

    def final_text(self, output: str) -> str:
        return last_assistant_text(output)

    def usage(self, output: str) -> dict:
        return pi_usage(output)

    def transcript(self, output: str) -> list[dict]:
        return pi_transcript(output)

    def messages(self, text: str) -> list[dict]:
        return threads.pi_messages(text)

    def thread(self, text: str) -> list[dict]:
        return threads.steps(self.messages(text))


class Pi:
    """pi (pi.dev): Tau's flags and event stream, but `--session-id` works interactively too,
    and project skills load only from trusted folders, so they are passed explicitly."""

    name = "pi"
    presets_chat_session = True
    rpc_models = False
    driver = None  # not wired up yet: its RPC mode is Tau's, but untested
    commands = ()

    def model_settings(self) -> list[Path]:
        return []

    def session_file(self, session_id: str) -> Path | None:
        """`~/.pi/agent/sessions/<folder>/<time>_<id>.jsonl`."""
        return _find(Path.home() / ".pi" / "agent" / "sessions", session_id, "*/*_{id}.jsonl")

    def session_name(self, session_id: str, file: Path | None = None) -> str | None:
        return None

    def _base(self, agent: Agent, ideas: bool = False) -> list[str]:
        cmd = ["pi"]
        model = agent.models.get(self.name)
        if model:
            cmd += ["--model", model]
        for file in (*agent.context, *notes(agent, ideas)):
            cmd += ["--append-system-prompt", str(file)]
        if agent.skills and agent.skills.is_dir():
            cmd += ["--skill", str(agent.skills)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), "--session-id", session_id, *extra]

    def sessions(self, agent: Agent) -> list[str]:
        return []

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        return None  # not wired up yet: chat from apps is Tau-only for now

    def rpc_events(self, event: dict, root: Path | None = None) -> list[dict]:
        return []

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str],
            ideas: bool = False) -> list[str]:
        return [*self._base(agent, ideas), "-p", "--mode", "json", "--session-id", session_id,
                *extra, "--", prompt]

    def resume(self, agent: Agent, session_id: str, prompt: str | None, extra: list[str],
               ideas: bool = False) -> list[str]:
        cmd = [*self._base(agent, ideas), "--session-id", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, "-p", "--mode", "json", *extra, "--", prompt]

    def final_text(self, output: str) -> str:
        return last_assistant_text(output)

    def usage(self, output: str) -> dict:
        return pi_usage(output)

    def transcript(self, output: str) -> list[dict]:
        return pi_transcript(output)

    def messages(self, text: str) -> list[dict]:
        return threads.pi_messages(text)

    def thread(self, text: str) -> list[dict]:
        return threads.steps(self.messages(text))


SUGGEST_FLAG = "--prompt-suggestions"


@functools.lru_cache(maxsize=8)
def _claude_help(path: str, mtime_ns: int, size: int) -> str:
    """`claude --help`, asked once per installed version."""
    return subprocess.run([path, "--help"], capture_output=True, text=True, timeout=10,
                          stdin=subprocess.DEVNULL).stdout


class Claude:
    """Claude Code. It reads neither AGENTS.md nor `.agents/skills`, so the context files
    (AGENTS.md first, unless there is a CLAUDE.md) go in the system prompt, and the skills
    folder is loaded as a plugin named after the agent. Agents run with full permissions
    (`bypassPermissions`): nothing asks for approval, in chats or unattended runs."""

    name = "claude"
    presets_chat_session = True
    rpc_models = True
    driver = "claude_stream"
    commands = ("session", "compact", "thinking")
    permission_mode = "bypassPermissions"
    # A chat's process: messages and requests as JSON lines in, events out, each message
    # echoed when taken, and never waiting for an answer nobody gives (the ask-the-user
    # tool, a permission prompt).
    STREAM = ("-p", "--input-format", "stream-json", "--output-format", "stream-json",
              "--verbose", "--include-partial-messages", "--replay-user-messages",
              "--permission-prompts", "none", "--disallowedTools", "AskUserQuestion")

    def suggests(self) -> bool:
        """Whether the installed version can suggest your next message: an older one won't
        start with a flag it doesn't know."""
        found = shutil.which(self.name)
        if not found:
            return False
        try:
            path = os.path.realpath(found)
            stat = os.stat(path)
            return SUGGEST_FLAG in _claude_help(path, stat.st_mtime_ns, stat.st_size)
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return False

    def model_settings(self) -> list[Path]:
        return []  # a chat's model switch stays in its process

    def _context(self, agent: Agent, ideas: bool = False) -> str:
        files = list(agent.context)
        agents_md = agent.path / "AGENTS.md"
        if agents_md.is_file() and not (agent.path / "CLAUDE.md").exists():
            files.insert(0, agents_md)
        parts = [f"# {f.name}\n\n{f.read_text(encoding='utf-8').strip()}" for f in files]
        parts += [f.read_text(encoding="utf-8").strip() for f in notes(agent, ideas)]
        return "\n\n".join(parts)

    def _plugin(self, agent: Agent) -> Path | None:
        """A plugin folder whose `skills` links to the agent's skills, rebuilt as needed."""
        if not agent.skills or not agent.skills.is_dir():
            return None
        folder = paths.cache_dir() / "claude-plugins" / agent.name
        manifest = folder / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": agent.name,
                                        "description": f"Skills of the {agent.name} agent"}))
        link = folder / "skills"
        if link.is_symlink() and link.readlink() != agent.skills:
            link.unlink()
        if not link.is_symlink():
            link.symlink_to(agent.skills, target_is_directory=True)
        return folder

    def _base(self, agent: Agent, ideas: bool = False) -> list[str]:
        cmd = ["claude", "--permission-mode", self.permission_mode]
        model = agent.models.get(self.name)
        if model:  # (a model picked in a chat is `anthropic/<id>`)
            cmd += ["--model", model.removeprefix("anthropic/")]
        context = self._context(agent, ideas)
        if context:
            cmd += ["--append-system-prompt", context]
        plugin = self._plugin(agent)
        if plugin:
            cmd += ["--plugin-dir", str(plugin)]
        return cmd

    def chat(self, agent: Agent, session_id: str, extra: list[str]) -> list[str]:
        return [*self._base(agent), "--session-id", session_id, *extra]

    def sessions(self, agent: Agent) -> list[str]:
        return []

    def rpc(self, agent: Agent, session_id: str | None) -> list[str] | None:
        """Print mode with stream-json in and out (`drivers.ClaudeStream`): `--resume` for a
        session Claude Code saved, else `--session-id` (tlon picks the id of a new one)."""
        session_id = session_id or str(uuid.uuid4())
        saved = self.session_file(session_id) is not None
        suggest = [SUGGEST_FLAG] if self.suggests() and suggestions.enabled() else []
        return [*self._base(agent), *self.STREAM, *suggest,
                "--resume" if saved else "--session-id", session_id]

    def rpc_events(self, event: dict, root: Path | None = None) -> list[dict]:
        return []  # the driver turns them into events: it keeps the message being written

    def _print(self) -> list[str]:
        return ["-p", "--output-format", "stream-json", "--verbose"]

    def run(self, agent: Agent, session_id: str, prompt: str, extra: list[str],
            ideas: bool = False) -> list[str]:
        return [*self._base(agent, ideas), *self._print(), "--session-id", session_id, *extra,
                "--", prompt]

    def resume(self, agent: Agent, session_id: str, prompt: str | None, extra: list[str],
               ideas: bool = False) -> list[str]:
        cmd = [*self._base(agent, ideas), "--resume", session_id]
        if prompt is None:
            return [*cmd, *extra]
        return [*cmd, *self._print(), *extra, "--", prompt]

    def final_text(self, output: str) -> str:
        """The `result` of Claude's stream-json output, else the last assistant text."""
        text = ""
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result" and isinstance(event.get("result"), str):
                return event["result"]
            message = event.get("message")
            if event.get("type") == "assistant" and isinstance(message, dict):
                parts = [p.get("text", "") for p in message.get("content") or []
                         if isinstance(p, dict) and p.get("type") == "text"]
                if parts:
                    text = "".join(parts)
        return text


    def usage(self, output: str) -> dict:
        """The model from the first assistant message; tokens and cost from the result
        events: one per turn (a chat has many), each with that turn's tokens and the
        process's running cost, which starts again when a chat's process does."""
        model, tokens, cost, running = None, 0, 0.0, 0.0
        for event in _events(output):
            message = event.get("message")
            if event.get("type") == "assistant" and isinstance(message, dict) and not model:
                model = message.get("model")
            if event.get("type") == "result":
                usage = event.get("usage") or {}
                tokens += sum(usage.get(key) or 0 for key in (
                    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                    "output_tokens"))
                total = event.get("total_cost_usd") or 0.0
                if total < running:  # a new process
                    cost += running
                running = total
        return _usage(model, tokens, cost + running)

    @staticmethod
    def _steps(kind: str, message: dict, names: dict) -> list[dict | None]:
        """One stream or session entry's steps; `names` maps tool ids to tool names, so a
        result can say which tool it came from."""
        content = message.get("content")
        if kind == "user" and isinstance(content, str):
            return [_step("user", content)]
        if kind == "user":
            steps = []
            for part in content or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_result":
                    steps.append(_step("result", _text(part.get("content")),
                                       names.get(part.get("tool_use_id"))))
                elif part.get("type") == "text":
                    steps.append(_step("user", part.get("text", "")))
            return steps
        if kind == "assistant":
            for part in content or []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    names[part.get("id")] = part.get("name")
            return _assistant_steps(content, "tool_use", "input")
        return []

    def transcript(self, output: str) -> list[dict]:
        steps, names = [], {}
        for event in _events(output):
            if isinstance(event.get("message"), dict):
                steps += self._steps(event.get("type"), event["message"], names)
        return [s for s in steps if s]

    def session_file(self, session_id: str) -> Path | None:
        """`~/.claude/projects/<folder>/<id>.jsonl` (`$CLAUDE_CONFIG_DIR` instead of
        `~/.claude` when set)."""
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        return _find(root / "projects", session_id, "*/{id}.jsonl")

    def session_name(self, session_id: str, file: Path | None = None) -> str | None:
        return None

    def messages(self, text: str) -> list[dict]:
        return threads.claude_messages(text)

    def thread(self, text: str) -> list[dict]:
        return threads.steps(self.messages(text))


ADAPTERS: dict[str, Harness] = {"tau": Tau(), "pi": Pi(), "claude": Claude()}


_FOUND: dict[tuple[str, str], Path] = {}  # session files, by harness and session id


def saved_session(name: str | None, session_id: str) -> Path | None:
    """The session's file (`session_file`), remembered while it's there: finding it looks in
    every folder the harness has, too much for lists asked for every few seconds."""
    file = _FOUND.get((name or "", session_id))
    if file is None or not file.exists():
        adapter = ADAPTERS.get(name or "")
        file = adapter.session_file(session_id) if adapter else None
        if file is not None:
            _FOUND[name, session_id] = file
    return file


def get(name: str) -> Harness:
    if name not in NAMES:
        raise AgentError(f"unknown harness {name!r} (known: {', '.join(NAMES)})")
    if name not in ADAPTERS:
        raise AgentError(f"the {name} adapter isn't implemented yet; use --harness tau")
    return ADAPTERS[name]
