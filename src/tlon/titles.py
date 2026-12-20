"""Conversation titles: automatic, or one you set.

Titles you set are kept in `titles.json` in the tlon home, by session id. Like the run history
they're machine-local: the sessions they name live on this Mac.

An automatic title is, in order: the name the harness gave the session, as a chat heard it
(`Chat.say`; kept on the session's first run in the run history as `model_title`), the first
line of the first run's prompt, the name in the harness's session index (Tau's `title`, for a
conversation no chat heard named, unless its first message said `auto_title: false`), the first
line of its first message (a chat has no prompt), else the job or mode. A title you set always
wins over it.
"""

import json
import os
import threading

from tlon import harnesses, paths, runs, threads

MAX = 200  # characters of a title you set
AUTO = 80  # characters of an automatic title
_LOCK = threading.Lock()


def _file():
    return paths.home() / "titles.json"


def custom() -> dict[str, str]:
    """Titles you set, by session id."""
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str) and v} \
        if isinstance(data, dict) else {}


def clean(title) -> str:
    """A title as stored: one line, trimmed. Raises ValueError if it isn't text or is too
    long."""
    if title is None:
        return ""
    if not isinstance(title, str):
        raise ValueError("`title` must be a string (empty or null resets it)")
    title = " ".join(title.split())
    if len(title) > MAX:
        raise ValueError(f"`title` must be at most {MAX} characters")
    return title


def rename(session_id: str, title) -> str:
    """Set a conversation's title; an empty one goes back to the automatic title. Returns the
    stored title (`""` when reset)."""
    title = clean(title)
    with _LOCK:
        found = custom()
        if title:
            found[session_id] = title
        else:
            found.pop(session_id, None)
        file = _file()
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_name(f".titles.{os.getpid()}.{threading.get_ident()}.tmp")
        temp.write_text(json.dumps(found, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(temp, file)
    return title


def first_line(text: str | None, limit: int = AUTO) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0].strip()[:limit] if lines else ""


def opening(messages: list[dict]) -> str:
    """The first line of a session's first message (or its first attachment's name). A
    command tlon had the harness run (a model switch saved as `/model <id>`) isn't one."""
    for m in messages:
        if m["role"] == "user" and not m.get("control"):
            text, files = threads.split_attachments(m.get("text") or "")
            title = first_line(text) or (files[0]["name"] if files else "")
            if title:
                return title
    return ""


def automatic(first_run: dict, opening_text: str = "", named: str = "") -> str:
    """A conversation's automatic title: the harness's name for it as a chat heard it, else
    its first run's prompt, else the name in the harness's index (`named`, see `saved_name`),
    else its first message (a chat has no prompt), else the job or mode."""
    return model_title(first_run) or first_line(first_run.get("prompt")) or named \
        or opening_text or first_run.get("job") or first_run.get("mode") or "-"


def source(first_run: dict, opening_text: str = "", named: str = "") -> str:
    """Where `automatic` took the title from: `model` (the harness's name, which Tau's model
    gives), `prompt`, `message` or `job` (a job's or mode's name)."""
    if model_title(first_run):
        return "model"
    if first_line(first_run.get("prompt")):
        return "prompt"
    if named:
        return "model"
    return "message" if opening_text else "job"


def needs_name(first_run: dict) -> bool:
    """Whether the automatic title may come from the harness's session index."""
    return not (model_title(first_run) or first_line(first_run.get("prompt"))
                or first_run.get("auto_title") is False)


def needs_opening(first_run: dict, named: str = "") -> bool:
    """Whether the automatic title may come from the first message (so it must be read)."""
    return not (model_title(first_run) or first_line(first_run.get("prompt")) or named)


def saved_name(first_run: dict, session_id: str, file=None) -> str:
    """The name the harness keeps for the session in its index (Tau's), if the automatic
    title may come from it; `file` is the session's file, if already found."""
    if not needs_name(first_run):
        return ""
    harness = harnesses.ADAPTERS.get(first_run.get("harness") or "")
    if harness is None:
        return ""
    return first_line(harness.session_name(session_id, file) or "")


def model_title(first_run: dict) -> str:
    title = first_run.get("model_title")
    return title if isinstance(title, str) else ""


def set_model_title(session_id: str, title: str) -> bool:
    """Keep the harness's name for a conversation as its automatic title, unless it has one
    you set (checked under the lock `rename` holds, so a rename made meanwhile wins). False if
    not kept."""
    with _LOCK:
        if session_id in custom():
            return False
        return _note_first(session_id, model_title=title)


def decline(session_id: str) -> None:
    """The conversation's first message said `auto_title: false`: never take the harness's
    name for it."""
    with _LOCK:
        _note_first(session_id, auto_title=False)


def _note_first(session_id: str, **fields) -> bool:
    first = next((r for r in runs.history() if r.get("session_id") == session_id), None)
    if first is None:
        return False
    runs.note(first["run_id"], **fields)
    return True
