"""Where a conversation's export goes: a new file in ~/Downloads, named after its title.

tlon picks the path, never the app or the agent: a safe file name, a new file (never one that
exists), and nothing created outside Downloads.
"""

import os
import unicodedata
from pathlib import Path

NAME_BYTES = 120  # of the name before " 2.html"; file systems allow 255
UNSAFE = set('/\\:*?"<>|')
TRIES = 999


class NoDownloads(Exception):
    """There's no ~/Downloads folder (tlon doesn't create one)."""


def downloads() -> Path:
    return Path.home() / "Downloads"


def file_name(title: str, fallback: str) -> str:
    """A file name (without extension) from a title: one line, no path separators or
    characters Finder and other systems refuse, no leading dot, at most NAME_BYTES bytes."""
    for text in (title, fallback, "conversation"):
        text = unicodedata.normalize("NFC", text or "")
        text = "".join(" " if c in UNSAFE or unicodedata.category(c)[0] == "C" else c
                       for c in text)
        text = " ".join(text.split()).lstrip(". ").rstrip(". ")
        while len(text.encode()) > NAME_BYTES:
            text = text[:-1]
        text = text.rstrip(". ")
        if text:
            return text
    return "conversation"


def reserve(name: str, suffix: str = ".html") -> Path:
    """Create a new, empty file `<name><suffix>` in Downloads (`<name> 2<suffix>`, `… 3`, …
    if taken) and return its path; the export then writes into it, so two exports at once
    never pick the same file."""
    folder = downloads()
    if not folder.is_dir():
        raise NoDownloads("there's no Downloads folder in your home folder")
    for n in range(1, TRIES + 1):
        path = folder / f"{name}{f' {n}' if n > 1 else ''}{suffix}"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        except FileExistsError:
            continue
        os.close(fd)
        return path
    raise FileExistsError(f"{name}{suffix} and {TRIES - 1} numbered copies exist in Downloads")


def discard(path: Path) -> None:
    """Remove a reserved file that the export didn't write (still empty)."""
    try:
        if path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass
