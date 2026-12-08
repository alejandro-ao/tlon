"""Conversation titles: automatic (the first line of the first message), or one you set.

Titles you set are kept in `titles.json` in the tlon home, by session id. Like the run history
they're machine-local: the sessions they name live on this Mac.
"""

import json
import os
import threading

from tlon import paths, threads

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
    """A conversation's automatic title: its first run's prompt, else its first message (a
    chat has no prompt), else the job or mode."""
    return first_line(first_run.get("prompt")) or opening_text or first_run.get("job") \
        or first_run.get("mode") or "-"
