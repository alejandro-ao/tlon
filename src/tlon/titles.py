"""Conversation titles: automatic, or one you set.

Titles you set are kept in `titles.json` in the tlon home, by session id. Like the run history
they're machine-local: the sessions they name live on this Mac.

An automatic title is, in order: the one the chat's model gave it (`autotitle`; kept on the
session's first run in the run history as `model_title`), the first line of the first run's
prompt, the first line of its first message (a chat has no prompt), else the job or mode. A
title you set always wins over it.
"""

import json
import os
import threading

from tlon import paths, runs, threads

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
    """The first line of a session's first message (or its first attachment's name)."""
    for m in messages:
        if m["role"] == "user":
            text, files = threads.split_attachments(m.get("text") or "")
            title = first_line(text) or (files[0]["name"] if files else "")
            if title:
                return title
    return ""


def automatic(first_run: dict, opening_text: str = "") -> str:
    """A conversation's automatic title: the one its model gave it, else its first run's
    prompt, else its first message (a chat has no prompt), else the job or mode."""
    return model_title(first_run) or first_line(first_run.get("prompt")) or opening_text \
        or first_run.get("job") or first_run.get("mode") or "-"


def source(first_run: dict, opening_text: str = "") -> str:
    """Where `automatic` took the title from: `model`, `prompt`, `message` or `job` (a job's
    or mode's name)."""
    if model_title(first_run):
        return "model"
    if first_line(first_run.get("prompt")):
        return "prompt"
    return "message" if opening_text else "job"


def needs_opening(first_run: dict) -> bool:
    """Whether the automatic title may come from the first message (so it must be read)."""
    return not (model_title(first_run) or first_line(first_run.get("prompt")))


def model_title(first_run: dict) -> str:
    title = first_run.get("model_title")
    return title if isinstance(title, str) else ""


def set_model_title(session_id: str, title: str) -> bool:
    """Keep the title a model gave a conversation, unless it has one you set (checked under
    the lock `rename` holds, so a rename made meanwhile wins). False if not kept."""
    with _LOCK:
        if session_id in custom():
            return False
        first = next((r for r in runs.history() if r.get("session_id") == session_id), None)
        if first is None:
            return False
        runs.note(first["run_id"], model_title=title)
    return True
