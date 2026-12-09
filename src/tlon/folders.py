"""Folder listings of an agent's folder, for `/dir`: the same rules as `/raw` (attachments.py),
applied to the folder and to each entry, so a listing never shows what `/raw` would refuse.

The folder is listed through the fd that was checked (`attachments.open_inside`), and each link
is checked by the fd of its target, so a folder or link changed meanwhile can't lead out."""

import heapq
import mimetypes
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from tlon import attachments

LIMIT = 1000  # entries per listing


def listing(root: Path, path: str = "", offset: int = 0, limit: int | None = None) -> dict:
    """The folder at `path` ("" for the agent's folder): folders first, then files, by name
    ignoring case, from entry `offset` on. `.git` is hidden, and links are listed only if they
    stay in the folder. Outside if `path` leads out, FileNotFoundError if it's missing or not a
    folder."""
    limit = LIMIT if limit is None else limit
    try:
        fd, real, real_root = attachments.open_inside(
            root, path, attachments.OPEN_FLAGS | os.O_DIRECTORY)
    except NotADirectoryError:
        raise FileNotFoundError(f"no folder {path!r} in the agent's folder") from None
    try:
        prefix = "/".join(real.relative_to(real_root).parts)
        with os.scandir(fd) as found:
            keys = [key for entry in found
                    if entry.name.casefold() != ".git"
                    and (key := _key(root, fd, real, real_root, entry))]
        page = heapq.nsmallest(offset + limit, keys, key=lambda k: k[:3])[offset:]
        entries = [item for key in page if (item := _entry(key, prefix))]
    finally:
        os.close(fd)
    return {"path": prefix, "entries": entries, "offset": offset, "total": len(keys),
            "truncated": len(keys) > offset + limit}


def _key(root: Path, fd: int, folder: Path, real_root: Path, entry: os.DirEntry):
    """(is a file, name ignoring case, name, entry, the link target's stat and real path) to
    sort by, from the entry's type alone (no stat) except for links, which are opened to learn
    where they lead. None to leave it out: a link out of the folder or into a .git, a broken
    link or loop, something that's neither file nor folder."""
    target = None
    try:
        if entry.is_symlink():
            target = _target(root, fd, folder, real_root, entry.name)
            if target is None:
                return None
            mode = target[0].st_mode
            is_dir, is_file = stat.S_ISDIR(mode), stat.S_ISREG(mode)
        else:
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = entry.is_file(follow_symlinks=False)
    except OSError:
        return None
    if not is_dir and not is_file:
        return None
    return not is_dir, entry.name.casefold(), entry.name, entry, target


def _target(root: Path, fd: int, folder: Path, real_root: Path, name: str):
    """A link's target, (stat, real path), if it's in the agent's folder: its name is checked,
    then the target is opened (only to look) and checked again by its fd."""
    try:
        attachments.inside(root, folder / name)
        target = os.open(name, attachments.PEEK_FLAGS, dir_fd=fd)
    except (OSError, RuntimeError):
        return None
    try:
        real = attachments.real_path(target)
        return (os.fstat(target), real) if attachments.within(real_root, real) else None
    finally:
        os.close(target)


def _entry(key, prefix: str) -> dict | None:
    """The entry as the API returns it: only entries on the page are stat'ed."""
    is_file, _, name, entry, target = key
    try:
        info, real = target or (entry.stat(follow_symlinks=False), Path(name))
    except OSError:  # gone since it was listed
        return None
    return {
        "name": name,
        "path": f"{prefix}/{name}" if prefix else name,
        "kind": "link" if target else "file" if is_file else "dir",
        "bytes": info.st_size if is_file else None,
        "modified": _iso(info.st_mtime),
        "type": mimetypes.guess_type(real.name)[0] if is_file else None,
    }


def _iso(timestamp: float) -> str | None:
    """A modification time in UTC; None if it's out of datetime's range (years 1 to 9999)."""
    try:
        return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")
    except (OverflowError, ValueError, OSError):
        return None
