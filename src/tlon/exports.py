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
ZWJ = "\u200d"  # zero-width joiner: keeps 👨‍👩‍👧 one emoji


class NoDownloads(Exception):
    """There's no ~/Downloads folder (tlon doesn't create one)."""


class Taken(Exception):
    """Every name tlon tries is taken."""


def downloads() -> Path:
    return Path.home() / "Downloads"


def _clusters(text: str) -> list[str]:
    """Characters as people see them, roughly: a character with the marks and variation
    selectors after it, and emoji joined by zero-width joiners (a family) as one."""
    found: list[str] = []
    for c in text:
        if found and (unicodedata.category(c).startswith("M") or c == ZWJ
                      or found[-1].endswith(ZWJ)):
            found[-1] += c
        else:
            found.append(c)
    return found


def _safe(c: str) -> bool:
    if c in UNSAFE:
        return False
    return c == ZWJ or not unicodedata.category(c).startswith(("C", "Z")) or c == " "


def file_name(title: str, fallback: str) -> str:
    """A file name (without extension) from a title: one line, no path separators or
    characters Finder and other systems refuse, no control or invisible characters (but
    emoji sequences stay whole), no leading dot, at most NAME_BYTES bytes."""
    for text in (title, fallback, "conversation"):
        text = unicodedata.normalize("NFC", text or "")
        text = "".join(c if _safe(c) else " " for c in text)
        clusters = [c.strip(ZWJ) or " " for c in _clusters(" ".join(text.split()))]
        text = "".join(clusters).strip().lstrip(". ")
        clusters = _clusters(text)
        while clusters and len("".join(clusters).encode()) > NAME_BYTES:
            clusters.pop()
        text = "".join(clusters).rstrip(". ")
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
        except FileExistsError:  # also a link someone left there: never followed
            continue
        os.close(fd)
        return path
    raise Taken(f"{name}{suffix} and {TRIES - 1} numbered copies are in Downloads already")


def same(reported, path: Path) -> bool:
    """Whether the path the harness says it wrote is the one tlon reserved."""
    try:
        return isinstance(reported, str) and bool(reported) \
            and os.path.realpath(reported) == os.path.realpath(path)
    except (OSError, ValueError):
        return False


def discard(path: Path) -> None:
    """Remove a reserved file that the export didn't write (still empty)."""
    try:
        if path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass
