"""Conversations as people read them: a harness's saved session, grouped into turns.

Each harness saves sessions its own way. `pi_messages` (Tau, pi) and `claude_messages` turn a
session file into one list of plain messages:

- `{"role": "user", "text", "images"}`: a message you sent; `control: true` when it's one
  of tlon's commands that Claude Code saves as one (`CONTROL`: `/model`, `/compact`)
- `{"role": "assistant", "parts", "usage", "stop", "error", "duration_s"}`: one model call;
  `parts` are `{"type": "text" | "thinking", "text"}` and `{"type": "tool", "call_id",
  "name", "args"}`; `stop` is `tool`, `end`, `aborted` or `error`
- `{"role": "result", "call_id", "name", "text", "images", "is_error", "details"}`
- `{"role": "error", "text"}`
- `{"role": "compaction", "summary", "tokens_before"}`: the harness summarized the messages
  before it for the model (Tau, pi); you still see them

Every message also has `entry` (the session entry's id) and `at` (an ISO time). `turns` groups
them: your message, the agent's work (thinking, notes, tool calls, steers), its reply, and a
summary. `steps` is the older flat list, kept for existing clients.
"""

import difflib
import json
import posixpath
import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from tlon import paths

TEXT_LIMIT = 4000  # characters of a step, a reply's thinking, or a tool's output
HEAD = 1000  # a cut output keeps its start and its end, where errors usually are
ARG_LIMIT = 2000  # characters of one string argument (a file's new content, an edit)

SHELL = {"bash", "shell", "exec", "run_command"}
READ = {"read", "notebookread", "view"}
WRITE = {"write"}
EDIT = {"edit", "multiedit", "notebookedit", "str_replace", "apply_patch"}
SEARCH = {"grep", "glob", "find", "ls", "search"}
WEB = {"webfetch", "websearch", "web_fetch", "web_search", "fetch"}

ATTACHED = "Attached files:"
ATTACHMENTS = re.compile(r"(?:\A|\n\n)" + re.escape(ATTACHED) + r"\n((?:- [^\n]+(?:\n|\Z))+)\s*\Z")
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp", ".svg"}


# Reading session files


def events(text: str):
    """The JSON objects of a JSONL text; bad lines are skipped."""
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def branch(entries: list[dict], id_key: str, parent_key: str, is_message) -> list[dict]:
    """Message entries on the current branch, oldest first. Sessions are trees: each entry
    points to its parent, and an edited or retried turn starts a new branch."""
    leaf = next((e for e in reversed(entries) if is_message(e)), None)
    if leaf is None or not leaf.get(id_key):
        return [e for e in entries if is_message(e)]
    by_id = {e[id_key]: e for e in entries if e.get(id_key)}
    chain, seen = [], set()
    while leaf is not None and leaf.get(id_key) not in seen:
        seen.add(leaf.get(id_key))
        chain.append(leaf)
        leaf = by_id.get(leaf.get(parent_key))
    return [e for e in reversed(chain) if is_message(e)]


def iso(when) -> str | None:
    """An entry's time as ISO 8601: Tau saves seconds, pi and Claude ISO strings."""
    if isinstance(when, bool):
        return None
    if isinstance(when, int | float):
        return datetime.fromtimestamp(when / 1000 if when > 1e11 else when, UTC).isoformat()
    return when if isinstance(when, str) and when else None


def seconds(when: str | None) -> float | None:
    if not when:
        return None
    try:
        return datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def plain(content) -> str:
    """Plain text of a message's content: a string, or a list of text parts."""
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content or []
                   if isinstance(p, dict) and p.get("type") == "text")


def images(content) -> list[str]:
    """Media types of the images in a content list."""
    if not isinstance(content, list):
        return []
    found = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image":
            source = part.get("source") if isinstance(part.get("source"), dict) else {}
            found.append(part.get("mimeType") or source.get("media_type") or "image")
    return found


def _ms(value) -> float | None:
    return round(value / 1000, 3) if isinstance(value, int | float) and value >= 0 else None


PI_STOPS = {"toolUse": "tool", "stop": "end", "length": "end", "aborted": "aborted",
            "error": "error"}


def _pi_message(entry: dict) -> dict | None:
    """A session entry's message: `message` in current Tau and pi, `data` in older Tau."""
    if entry.get("type") != "message":
        return None
    message = entry.get("message", entry.get("data"))
    return message if isinstance(message, dict) else None


def pi_message(message: dict) -> dict | None:
    """One Tau or pi message (from a session entry or an RPC event) as a plain message."""
    role, content = message.get("role"), message.get("content")
    if role == "user":
        return {"role": "user", "text": plain(content), "images": len(images(content))}
    if role == "toolResult":
        details = message.get("details")
        return {"role": "result", "call_id": message.get("toolCallId"),
                "name": message.get("toolName"), "text": plain(content),
                "images": images(content), "is_error": bool(message.get("isError")),
                "details": details if isinstance(details, dict) else {},
                "duration_s": _ms(message.get("durationMs"))}
    if role == "error":  # older Tau
        return {"role": "error", "text": plain(content)}
    if role != "assistant":
        return None
    parts = []
    for part in content if isinstance(content, list) else []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            parts.append({"type": "text", "text": part.get("text", "")})
        elif kind == "thinking":
            parts.append({"type": "thinking", "text": part.get("thinking", "")})
        elif kind == "toolCall":
            args = part.get("arguments")
            parts.append({"type": "tool", "call_id": part.get("id"), "name": part.get("name"),
                          "args": args if isinstance(args, dict) else {"input": args}})
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    timing = message.get("timing") if isinstance(message.get("timing"), dict) else {}
    stop = message.get("stopReason")
    return {"role": "assistant", "parts": parts, "key": None,
            "usage": {"model": message.get("model"), "tokens": usage.get("totalTokens") or 0,
                      "cost_usd": (usage.get("cost") or {}).get("total") or 0.0},
            "stop": PI_STOPS.get(stop, "tool" if any(p["type"] == "tool" for p in parts)
                                 else "end"),
            "error": message.get("errorMessage"),
            "duration_s": _ms(timing.get("totalDurationMs", message.get("durationMs")))}


def _pi_compaction(entry: dict) -> dict | None:
    """A compaction entry (`tokens_before` in Tau, `tokensBefore` in pi) as a plain message."""
    if entry.get("type") != "compaction" or not isinstance(entry.get("summary"), str):
        return None
    before = entry.get("tokens_before", entry.get("tokensBefore"))
    return {"role": "compaction", "summary": entry["summary"],
            "tokens_before": before if isinstance(before, int)
            and not isinstance(before, bool) else None}


def pi_messages(text: str) -> list[dict]:
    """Tau and pi sessions: one entry per message, linked by `parent_id` (Tau), `parentId`
    (pi) or `parent` (older Tau). Compactions are on the branch too."""
    entries = list(events(text))
    parent = next((k for k in ("parent_id", "parentId", "parent")
                   if any(k in e for e in entries)), "parent_id")
    found = []

    def is_message(e: dict) -> bool:
        return _pi_message(e) is not None or _pi_compaction(e) is not None

    for entry in branch(entries, "id", parent, is_message):
        message = _pi_compaction(entry) or pi_message(_pi_message(entry))
        if message:
            message.update(entry=str(entry.get("id", "")), at=iso(entry.get("timestamp")))
            found.append(message)
    return found


CLAUDE_STOPS = {"tool_use": "tool", "end_turn": "end", "max_tokens": "end",
                "stop_sequence": "end", "refusal": "end"}
INTERRUPTED = "[Request interrupted by user"
COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.S)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
COMMAND_OUTPUT = ("<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>")
# Commands tlon has Claude Code run, which it saves as messages of yours: a model switch
# (`/model <id>`) and `/compact`. Such a message is marked `control`: it's no title, and a
# session with only these has no turn of yours yet.
CONTROL = ("/model", "/compact")


def control(text: str) -> bool:
    """Whether a message of yours is one of tlon's commands (`CONTROL`)."""
    words = text.split(maxsplit=1)
    return bool(words) and words[0] in CONTROL


def claude_user_text(text: str) -> str | None:
    """What you typed, as Claude Code saves it: a slash command is `/name args`; a local
    command's output or caveat is `None` (left out, it isn't a message)."""
    head = text.lstrip()
    if head.startswith(COMMAND_OUTPUT):
        return None
    if head.startswith(("<command-name>", "<command-message>")):
        name = COMMAND.search(text)
        if name:
            args = COMMAND_ARGS.search(text)
            return f"{name.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    return text


def claude_user(content) -> dict | None:
    """A Claude Code user message's text and pasted images, as one plain user message; None
    if it has neither (only tool results, or a local command's output)."""
    if isinstance(content, str):
        said_text = claude_user_text(content)
        return None if said_text is None else _marked({"role": "user", "text": said_text,
                                                       "images": 0})
    said: dict | None = None
    for part in content or []:
        if not isinstance(part, dict) or part.get("type") not in ("text", "image"):
            continue
        if said is None:
            said = {"role": "user", "text": "", "images": 0}
        if part["type"] == "image":
            said["images"] += 1
        elif part.get("text"):
            said["text"] = "\n\n".join(t for t in (said["text"], part["text"]) if t)
    if said is None:
        return None
    said_text = claude_user_text(said["text"])
    if said_text is None and not said["images"]:
        return None
    said["text"] = said_text or ""
    return _marked(said)


def _marked(said: dict) -> dict:
    """A message of yours, marked `control` if it's one of tlon's commands."""
    if not said["images"] and control(said["text"]):
        said["control"] = True
    return said


def claude_assistant(message: dict) -> dict:
    """A Claude Code assistant message (or the blocks of one so far) as a plain message."""
    parts = []
    for part in message.get("content") or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            parts.append({"type": "text", "text": part.get("text", "")})
        elif kind == "thinking":
            parts.append({"type": "thinking", "text": part.get("thinking", "")})
        elif kind == "tool_use":
            args = part.get("input")
            parts.append({"type": "tool", "call_id": part.get("id"), "name": part.get("name"),
                          "args": args if isinstance(args, dict) else {"input": args}})
    usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
    tokens = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                             "cache_read_input_tokens", "output_tokens"))
    stop = message.get("stop_reason")
    return {"role": "assistant", "parts": parts, "key": message.get("id"),
            "usage": {"model": message.get("model"), "tokens": tokens, "cost_usd": 0.0},
            "stop": CLAUDE_STOPS.get(stop) or (
                "tool" if any(p["type"] == "tool" for p in parts) else "end"),
            "error": None, "duration_s": None}


def claude_messages(text: str) -> list[dict]:
    """Claude Code sessions link entries by `uuid`/`parentUuid`; subagent work (sidechains)
    and injected context (`isMeta`) are left out. One model call can span several entries
    (one per content block) that share `message.id`."""
    entries = list(events(text))

    def is_message(e: dict) -> bool:
        return (e.get("type") in ("user", "assistant") and not e.get("isSidechain")
                and isinstance(e.get("message"), dict))

    chosen = branch(entries, "uuid", "parentUuid", is_message)
    # Results of parallel tool calls can hang off a side branch: keep those whose call is on
    # the current branch, in file order.
    on_branch = {id(e) for e in chosen}
    calls = {p.get("id") for e in chosen if e["type"] == "assistant"
             for p in e["message"].get("content") or [] if isinstance(p, dict)
             and p.get("type") == "tool_use"}

    def stray_result(e: dict) -> bool:
        content = e["message"].get("content")
        return (e["type"] == "user" and isinstance(content, list) and bool(content)
                and all(isinstance(p, dict) and p.get("type") == "tool_result"
                        and p.get("tool_use_id") in calls for p in content))

    chosen = [e for e in entries if id(e) in on_branch or (is_message(e) and stray_result(e))]
    found = []
    for entry in chosen:
        if entry.get("isMeta") or entry.get("isCompactSummary"):
            continue
        message, at = entry["message"], iso(entry.get("timestamp"))
        base = {"entry": str(entry.get("uuid", "")), "at": at}
        content = message.get("content")
        if entry["type"] == "user":
            extra = entry.get("toolUseResult")
            said = claude_user(content)  # the entry's text and pasted images, as one message
            for part in content if isinstance(content, list) else []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_result":
                    output = part.get("content")
                    found.append({"role": "result", "call_id": part.get("tool_use_id"),
                                  "name": None, "text": plain(output), "images": images(output),
                                  "is_error": bool(part.get("is_error")),
                                  "details": extra if isinstance(extra, dict) else {},
                                  "duration_s": None, **base})
                elif part.get("type") in ("text", "image") and said:
                    found.append({**said, **base})  # where its first part is
                    said = None
            if said:
                found.append({**said, **base})
            continue
        found.append({**claude_assistant(message), **base})
    names = {p["call_id"]: p["name"] for m in found if m["role"] == "assistant"
             for p in m["parts"] if p["type"] == "tool"}
    for m in found:
        if m["role"] == "result":
            m["name"] = names.get(m["call_id"])
    # Merge the merged messages' usage: the same model call is counted once.
    seen = set()
    for m in found:
        if m["role"] == "assistant" and m["key"]:
            if m["key"] in seen:
                m["usage"] = {"model": m["usage"]["model"], "tokens": 0, "cost_usd": 0.0}
            seen.add(m["key"])
    return found


# Tool calls


def tool_kind(name: str | None) -> str:
    """What a tool does, for its icon: shell, read, write, edit, search, web or other."""
    key = (name or "").lower()
    for kind, names in (("shell", SHELL), ("read", READ), ("write", WRITE), ("edit", EDIT),
                        ("search", SEARCH), ("web", WEB)):
        if key in names:
            return kind
    return "other"


def _string(args: dict, *keys: str) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def relative(path: str, root: Path | None) -> str:
    """A path as the agent's folder sees it: relative when it's inside the folder."""
    if not path or root is None:
        return path
    given = Path(path)
    if not given.is_absolute():
        return path
    for base in (root, root.resolve()):
        if given.is_relative_to(base):
            return given.relative_to(base).as_posix() or "."
    return path


def _short(text: str, limit: int = 80) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[:limit - 1] + "…"


def tool_path(name: str | None, args: dict, root: Path | None) -> str | None:
    """The file a read, write or edit works on."""
    if tool_kind(name) not in ("read", "write", "edit"):
        return None
    path = _string(args, "path", "file_path", "notebook_path", "filePath")
    return relative(path, root) if path else None


def tool_title(name: str | None, args: dict, root: Path | None = None) -> str:
    """The line a call is shown as: its `description` argument when it has one (Tau's bash
    always does), else a verb and what it worked on."""
    description = _string(args, "description")
    if description:
        return _short(description, 120)
    kind, path = tool_kind(name), tool_path(name, args, root)
    if kind == "shell":
        command = _string(args, "command", "cmd")
        return f"Ran {_short(command)}" if command else "Ran a command"
    if kind in ("read", "write", "edit") and path:
        verb = {"read": "Read", "write": "Wrote", "edit": "Edited"}[kind]
        return f"{verb} {path}"
    if kind == "search":
        pattern = _string(args, "pattern", "query", "glob", "path")
        return f"Searched {_short(pattern)}" if pattern else "Searched"
    if kind == "web":
        url, query = _string(args, "url"), _string(args, "query")
        if url:
            return f"Fetched {_short(url)}"
        return f"Searched the web for {_short(query)}" if query else "Searched the web"
    target = next((v for v in args.values() if isinstance(v, str) and v.strip()), "")
    return f"{name or 'tool'} {_short(target, 60)}".strip()


def _edits(name: str | None, args: dict) -> list[tuple[str, str]]:
    """The (old, new) text pairs of an edit call, in any harness's argument shape."""
    pairs = []
    raw = args.get("edits")
    if isinstance(raw, str):  # Tau accepts the list as a JSON string too
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    edits = [*raw, args] if isinstance(raw, list) else [args]
    for edit in edits:
        if not isinstance(edit, dict):
            continue
        old = edit.get("oldText", edit.get("old_string", edit.get("old_str")))
        new = edit.get("newText", edit.get("new_string", edit.get("new_str")))
        if isinstance(old, str) and isinstance(new, str):
            pairs.append((old, new))
    return pairs


def diff(name: str | None, args: dict) -> tuple[str, int, int]:
    """An edit's changes as diff lines (`-`, `+`, ` `, `@@`) and the lines removed and
    added; a write counts its content as added."""
    if tool_kind(name) == "write":
        content = _string(args, "content")
        return "", len(content.splitlines()) if content else 0, 0
    lines = []
    for old, new in _edits(name, args):
        lines += _hunks(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="",
                                             n=2))
    return _counted(lines)


def _hunks(lines) -> list[str]:
    """A unified diff's lines from its first `@@` on: the `---`/`+++` file headers go."""
    found, started = [], False
    for line in lines:
        started = started or line.startswith("@@")
        if started:
            found.append(line.rstrip("\r\n"))
    return found


def _counted(lines: list[str]) -> tuple[str, int, int]:
    body = [line for line in lines if not line.startswith("@@")]
    return ("\n".join(lines), sum(line.startswith("+") for line in body),
            sum(line.startswith("-") for line in body))


def saved_diff(details: dict) -> tuple[str, int, int] | None:
    """An edit's diff as the harness saved it with the result, with the file's own line
    numbers: Tau's `patch` (a unified diff), Claude Code's `structuredPatch` (hunks)."""
    patch = details.get("patch")
    if isinstance(patch, str) and patch.strip():
        lines = _hunks(patch.splitlines())
        return _counted(lines) if lines else None
    hunks = details.get("structuredPatch")
    if isinstance(hunks, list) and hunks:
        lines = []
        for hunk in hunks:
            if not isinstance(hunk, dict):
                continue
            numbers = [hunk.get(k) for k in ("oldStart", "oldLines", "newStart", "newLines")]
            if not all(isinstance(n, int) for n in numbers):
                continue
            lines.append("@@ -{},{} +{},{} @@".format(*numbers))
            lines += [str(line) for line in hunk.get("lines") or []]
        return _counted(lines) if lines else None
    return None


def cut(text: str, limit: int | None = TEXT_LIMIT) -> tuple[str, bool]:
    """Text within `limit` characters, keeping its start and end; and whether it was cut."""
    if limit is None or len(text) <= limit:
        return text, False
    tail = limit - HEAD
    return (f"{text[:HEAD]}\n… {len(text) - limit:,} more characters …\n{text[-tail:]}", True)


def cut_args(args: dict, limit: int | None = ARG_LIMIT) -> tuple[dict, bool]:
    """Arguments with long strings cut (a file's content, an edit's text)."""
    if limit is None:
        return args, False
    cut_any = False

    def walk(value):
        nonlocal cut_any
        if isinstance(value, str) and len(value) > limit:
            cut_any = True
            return value[:limit] + f"\n… {len(value) - limit:,} more characters"
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return walk(args), cut_any


EXIT = re.compile(r"(?:Command exited with code|Exit code:?) (-?\d+)")


def _exit_code(kind: str, result: dict) -> int | None:
    details = result.get("details") or {}
    code = details.get("exit_code", details.get("exitCode"))
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    if kind == "shell":
        match = EXIT.search(result.get("text", "")[-300:]) or EXIT.match(result.get("text", ""))
        if match:
            return int(match.group(1))
        if not result.get("is_error"):
            return 0
    return None


def tool_call(part: dict, root: Path | None, limit: int | None = TEXT_LIMIT) -> dict:
    """A tool call as clients show it, before its result."""
    name, args = part.get("name"), part.get("args") or {}
    kind = tool_kind(name)
    shown, args_cut = cut_args(args, None if limit is None else ARG_LIMIT)
    call = {"type": "tool", "call_id": part.get("call_id"), "name": name, "kind": kind,
            "title": tool_title(name, args, root), "args": shown, "status": "running"}
    if args_cut:
        call["args_truncated"] = True
    path = tool_path(name, args, root)
    if path:
        call["path"] = path
    if kind in ("edit", "write"):
        text, added, removed = diff(name, args)
        call.update(added=added, removed=removed)
        if text:
            call["diff"], diff_cut = cut(text, limit)
            if diff_cut:
                call["diff_truncated"] = True
    return call


def finish(call: dict, result: dict, limit: int | None = TEXT_LIMIT) -> dict:
    """Fill in a call from its result: output, status, exit code, and what it read."""
    kind, details = call["kind"], result.get("details") or {}
    output = result.get("text") or ""
    call["output"], truncated = cut(output, limit)
    if truncated:
        call.update(output_truncated=True, output_chars=len(output))
    code = _exit_code(kind, result)
    if code is not None and kind == "shell":
        call["exit_code"] = code
    failed = result.get("is_error") or (kind == "shell" and code not in (0, None))
    # Stopping the agent cancels the running call (Tau: `details.cancelled`, exit -9): that's
    # the stop, not a failure.
    stopped = details.get("cancelled") is True
    call["status"] = "stopped" if stopped else "error" if failed else "ok"
    failed = failed and not stopped
    duration = details.get("duration_seconds") if isinstance(
        details.get("duration_seconds"), int | float) else result.get("duration_s")
    if duration is not None:
        call["duration_s"] = round(duration, 3)
    images = result.get("images") or []
    mime = details.get("mime_type") or details.get("source_mime_type")
    file = details.get("file") if isinstance(details.get("file"), dict) else {}
    if images or mime or details.get("type") == "image":
        call["image"] = {"mime_type": (images or [None])[0] or mime or file.get("type")
                         or "image"}
    elif kind == "read" and not failed:
        truncation = details.get("truncation") if isinstance(details.get("truncation"),
                                                             dict) else {}
        lines = truncation.get("output_lines")
        if not isinstance(lines, int):
            file_lines = file.get("numLines") if isinstance(file.get("numLines"), int) else None
            lines = file_lines if file_lines is not None else len(output.splitlines())
        call["lines"] = lines
    saved = saved_diff(details) if kind == "edit" and not failed else None
    if saved:
        text, added, removed = saved
        call.update(added=added, removed=removed)
        call["diff"], diff_cut = cut(text, limit)
        call.pop("diff_truncated", None)
        if diff_cut:
            call["diff_truncated"] = True
    if kind == "write" and details.get("type") in ("create", "update"):
        call["change"] = "new" if details["type"] == "create" else "edited"
    for key in ("full_output_path", "persistedOutputPath"):
        if isinstance(details.get(key), str):
            call["full_output_path"] = details[key]
    return call


# Attachments


def attach(text: str, paths: list[str]) -> str:
    """A message with attachment paths appended, the way tlon sends them to the agent."""
    if not paths:
        return text
    block = ATTACHED + "\n" + "\n".join(f"- {p}" for p in paths)
    return f"{text.rstrip()}\n\n{block}" if text.strip() else block


def split_attachments(text: str) -> tuple[str, list[dict]]:
    """A message's text without its appended attachment paths, and those attachments."""
    match = ATTACHMENTS.search(text)
    if not match:
        return text, []
    files = []
    for line in match.group(1).splitlines():
        path = line[2:].strip()
        if path:
            name = PurePosixPath(path).name
            kind = "image" if PurePosixPath(name).suffix.lower() in IMAGE_TYPES else "file"
            files.append({"path": path, "name": name, "kind": kind})
    return text[:match.start()].rstrip(), files


# Turns


def _usage_add(total: dict, usage: dict) -> None:
    if usage.get("model"):
        total["model"] = usage["model"]
    total["tokens"] += usage.get("tokens") or 0
    total["cost_usd"] += usage.get("cost_usd") or 0.0


def _span(start: str | None, end: str | None) -> float | None:
    a, b = seconds(start), seconds(end)
    return round(max(b - a, 0.0), 3) if a is not None and b is not None else None


def merged(parts: list[dict]):
    """An assistant message's parts with its streamed pieces joined: between two tool calls,
    all its thinking is one part and all its text another, thinking first (models can stream
    them interleaved: thinking, text, thinking, text). Yields each with the position of its
    first piece."""
    group: dict[str, tuple[int, dict]] = {}

    def flush():
        found = [group[k] for k in ("thinking", "text") if k in group]
        group.clear()
        return found

    for i, part in enumerate(parts):
        if part["type"] not in ("text", "thinking"):
            yield from flush()
            yield i, part
        elif part["text"]:
            if part["type"] in group:
                group[part["type"]][1]["text"] += part["text"]
            else:
                group[part["type"]] = (i, {"type": part["type"], "text": part["text"]})
    yield from flush()


def turns(messages: list[dict], root: Path | None = None, live: bool = False,
          run_starts: list[str] = (), limit: int | None = TEXT_LIMIT) -> list[dict]:
    """Messages grouped into turns: your message, the agent's work, its reply.

    A user message that comes while the agent is still working (after its first step, before
    its last answer, with no new run in between) is a steer: it goes in the work, not in a new
    turn. `live` says the conversation is still going, so a last turn without a reply is
    running, not stopped. `run_starts` are the times tlon runs began in this session.
    """
    out: list[dict] = []
    starts = sorted(s for s in (seconds(r) for r in run_starts) if s is not None)
    seen_paths: set[str] = set()  # files read or changed earlier: a write to them is an edit
    turn: dict | None = None
    calls: dict[str, dict] = {}
    last_at: str | None = None  # the previous message's time
    clock: str | None = None  # when the next tool call started

    def new_run_between(a: str | None, b: str | None) -> bool:
        x, y = seconds(a), seconds(b)
        return x is not None and y is not None and any(x < s <= y for s in starts)

    def new_turn(at: str | None, entry: str | None) -> dict:
        turn = {"index": len(out), "id": entry, "user": None, "work": [], "reply": None,
                "error": None, "status": "done", "started_at": at, "ended_at": None,
                "usage": {"model": None, "tokens": 0, "cost_usd": 0.0}, "files": [],
                "_open": True, "_stopped": False}
        out.append(turn)
        return turn

    for m in messages:
        role = m["role"]
        if role == "compaction":
            marker = {"summary": m["summary"], "tokens_before": m["tokens_before"]}
            if turn and (turn["_open"] or turn["error"]):
                # Mid-turn: Tau compacts an overflowing context (after the failed call) and
                # retries, which continues the turn
                turn["work"].append({"type": "compaction", **marker, "at": m["at"],
                                     "id": m["entry"]})
            else:  # between turns: a marker of its own
                turn = new_turn(m["at"], m["entry"])
                turn.update(kind="compaction", compaction=marker, ended_at=m["at"],
                            _open=False)
            continue
        if role == "user":
            text = m.get("text") or ""
            if text.startswith(INTERRUPTED):  # Claude: you stopped it
                if turn:
                    turn["_stopped"], turn["_open"] = True, False
                continue
            body, files = split_attachments(text)
            item = {"text": body, "at": m["at"], "id": m["entry"], "attachments": files}
            if m.get("images"):
                item["images"] = m["images"]
            if (turn and turn["_open"] and turn["work"]
                    and not new_run_between(last_at, m["at"])):
                turn["work"].append({"type": "steer", **item})
            else:
                turn = new_turn(m["at"], m["entry"])
                turn["user"] = item
            last_at = m["at"]
            continue
        if turn is None or turn.get("kind") == "compaction":
            # messages before the first one you sent, or right after a compaction
            turn = new_turn(m["at"], m["entry"])
        if turn["error"] and role in ("assistant", "result"):
            # The harness retried the failed call (Tau does after compacting an overflowing
            # context, or on another route): the turn goes on.
            turn["error"], turn["_open"] = None, True
        turn["ended_at"] = m["at"] or turn["ended_at"]
        if role == "assistant":
            _usage_add(turn["usage"], m["usage"])
            thinking_s = m.get("duration_s")
            if thinking_s is None:
                thinking_s = _span(last_at, m["at"])
            has_tools = False
            for i, part in merged(m["parts"]):
                item_id = f"{m['entry']}.{i}"
                if part["type"] in ("text", "thinking"):
                    if not part["text"].strip():
                        continue
                    shown = part["text"]  # messages and replies whole; thinking can be long
                    if part["type"] == "thinking":
                        shown, _ = cut(shown, limit)
                    item = {"type": part["type"], "text": shown, "at": m["at"], "id": item_id}
                    if part["type"] == "thinking" and thinking_s is not None:
                        item["duration_s"] = thinking_s
                        thinking_s = None  # the model call's time counts once
                    turn["work"].append(item)
                    continue
                has_tools = True
                call = tool_call(part, root, limit)
                call.update(id=item_id, at=m["at"])
                turn["work"].append(call)
                if call["call_id"]:
                    calls[call["call_id"]] = call
            if m["stop"] == "aborted":
                turn["_stopped"], turn["_open"] = True, False
            elif m["stop"] == "error":
                turn["error"] = m.get("error") or "the model call failed"
                turn["_open"] = False
            else:
                turn["_open"] = m["stop"] != "end" or has_tools
            last_at = clock = m["at"]
        elif role == "result":
            call = calls.get(m.get("call_id") or "")
            if call is None:  # a result whose call isn't on this branch
                call = tool_call({"call_id": m.get("call_id"), "name": m.get("name"),
                                  "args": {}}, root, limit)
                call.update(id=f"{m['entry']}.0", at=m["at"])
                turn["work"].append(call)
            finish(call, m, limit)
            if "duration_s" not in call:
                duration = _span(clock or call["at"], m["at"])
                if duration is not None:
                    call["duration_s"] = duration
            call["ended_at"] = m["at"]
            turn["_open"] = True
            last_at = clock = m["at"]
            path = call.get("path")
            if path:
                if call["status"] == "ok" and call["kind"] in ("write", "edit"):
                    change = call.get("change") or (
                        "edited" if call["kind"] == "edit" or path in seen_paths else "new")
                    call["change"] = change
                    own = posixpath.normpath(path).startswith(f"{paths.OWN}/")  # (`ideas`)
                    if not own and path not in {f["path"] for f in turn["files"]}:
                        turn["files"].append({"path": path, "change": change})
                seen_paths.add(path)
        elif role == "error":
            turn["error"] = (m.get("text") or "").strip() or "the harness reported an error"
            turn["_open"] = False
            last_at = m["at"]

    for turn in out:
        last = turn is out[-1]
        if turn["_stopped"]:
            turn["status"] = "stopped"
        elif turn["error"]:
            turn["status"] = "error"
        elif turn["_open"]:
            if last and live:
                turn["status"] = "running"
            elif turn["work"] or last:
                turn["status"] = "stopped"
            # else: no work and another message came (a slash command, a shell command's
            # output you added): nothing was stopped
        work = turn["work"]
        # The reply: the last note, if no tool call came after it, once the turn is done.
        if turn["status"] == "done" and work and work[-1]["type"] == "text":
            reply = work.pop()
            turn["reply"] = {"text": reply["text"], "at": reply["at"], "id": reply["id"],
                             "tokens": turn["usage"]["tokens"]}
        for item in work:
            if item["type"] == "tool" and item["status"] == "running" \
                    and turn["status"] != "running":
                item["status"] = "stopped"
        tools = [w for w in work if w["type"] == "tool"]
        thinking = [w.get("duration_s") or 0 for w in work if w["type"] == "thinking"]
        turn["summary"] = {
            "tool_calls": len(tools),
            "failed": sum(t["status"] == "error" for t in tools),
            "steers": sum(w["type"] == "steer" for w in work),
            "stopped": turn["status"] == "stopped",
            "elapsed_s": _span(turn["started_at"], turn["ended_at"]),
            "thinking_s": round(sum(thinking), 3) if thinking else None,
        }
        usage = turn["usage"]
        usage["cost_usd"] = round(usage["cost_usd"], 6)
        if turn["reply"] is not None:
            if usage["cost_usd"]:
                turn["reply"]["cost_usd"] = usage["cost_usd"]
            if usage["model"]:
                turn["reply"]["model"] = usage["model"]
        if turn["status"] == "running":
            turn["ended_at"] = None
        del turn["_open"], turn["_stopped"]
    return out


def find_call(messages: list[dict], call_id: str, root: Path | None = None) -> dict | None:
    """One tool call in full: arguments and output uncut."""
    found = None
    for m in messages:
        if m["role"] == "assistant":
            for i, part in enumerate(m["parts"]):
                if part["type"] == "tool" and part.get("call_id") == call_id:
                    found = tool_call(part, root, None)
                    found.update(id=f"{m['entry']}.{i}", at=m["at"])
        elif m["role"] == "result" and m.get("call_id") == call_id and found is not None:
            finish(found, m, None)
            found["ended_at"] = m["at"]
    return found


# The flat step list (older clients)


def steps(messages: list[dict], root: Path | None = None,
          limit: int | None = TEXT_LIMIT) -> list[dict]:
    """Messages as a flat list of steps: `user`, `text`, `thinking`, `tool`, `result` and
    `error`, each with `text`, an `id` (entry id and position) and `at`. Tool steps also carry
    `call_id`, `args`, `title` and `kind`; result steps `call_id`, `is_error`, `exit_code` and
    `duration_s`."""
    found, counts, clock = [], {}, None  # clock: when the next tool call started
    calls: dict[str, dict] = {}

    def add(m: dict, step: dict) -> None:
        if not step["text"].strip():
            return
        step["text"], truncated = cut(step["text"], limit)
        if truncated:
            step["truncated"] = True
        n = counts.get(m["entry"], 0)
        counts[m["entry"]] = n + 1
        step["id"] = f"{m['entry']}.{n}"
        if m["at"]:
            step["at"] = m["at"]
        found.append(step)

    for m in messages:
        role = m["role"]
        if role == "user":
            add(m, {"kind": "user", "text": m.get("text") or ""})
        elif role == "error":
            add(m, {"kind": "error", "text": m.get("text") or ""})
        elif role == "assistant":
            parts: list[dict] = []
            for part in m["parts"]:  # adjacent text parts are one step
                if part["type"] == "text" and parts and parts[-1]["type"] == "text":
                    parts[-1] = {"type": "text", "text": parts[-1]["text"] + part["text"]}
                else:
                    parts.append(part)
            for part in parts:
                if part["type"] in ("text", "thinking"):
                    add(m, {"kind": part["type"], "text": part["text"]})
                    continue
                call = tool_call(part, root)
                step = {"kind": "tool", "name": part.get("name"),
                        "text": json.dumps(call["args"], indent=2, ensure_ascii=False),
                        "call_id": call["call_id"], "args": call["args"],
                        "title": call["title"], "tool": call["kind"]}
                calls[call["call_id"] or ""] = call
                add(m, step)
            if m["stop"] == "error" and m.get("error"):
                add(m, {"kind": "error", "text": m["error"]})
        elif role == "result":
            call = calls.get(m.get("call_id") or "") or tool_call(
                {"call_id": m.get("call_id"), "name": m.get("name"), "args": {}}, root)
            done = finish(dict(call), m)
            step = {"kind": "result", "name": m.get("name") or call.get("name"),
                    "text": m.get("text") or "", "call_id": m.get("call_id"),
                    "is_error": done["status"] == "error"}
            if "exit_code" in done:
                step["exit_code"] = done["exit_code"]
            duration = done.get("duration_s", _span(clock, m["at"]))
            if duration is not None:
                step["duration_s"] = duration
            add(m, step)
        clock = m["at"]
    return found
