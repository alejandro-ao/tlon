"""Folder listings of an agent's folder, for `/dir`: the same rules as `/raw` (attachments.py),
applied to the folder and to each entry, so a listing never shows what `/raw` would refuse."""

import mimetypes
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

from tlon import attachments

LIMIT = 1000  # entries per listing


def listing(root: Path, path: str = "", limit: int | None = None) -> dict:
    """The folder at `path` ("" for the agent's folder): folders first, then files, by name
    ignoring case. `.git` is hidden, and links are listed only if they stay in the folder.
    Outside if `path` leads out, FileNotFoundError if it's missing or not a folder."""
    limit = LIMIT if limit is None else limit
    folder = attachments.locate(root, path)
    if not folder.is_dir():
        raise FileNotFoundError(f"no folder {path!r} in the agent's folder")
    real_root = root.resolve()
    prefix = "/".join(folder.relative_to(real_root).parts)
    found = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.casefold() == ".git":
                continue
            item = _entry(root, entry, prefix)
            if item:
                found.append(item)
    found.sort(key=lambda e: (e[0], e[1]["name"].casefold(), e[1]["name"]))
    return {"path": prefix, "entries": [e for _, e in found[:limit]],
            "truncated": len(found) > limit}


def _entry(root: Path, entry: os.DirEntry, prefix: str) -> tuple[bool, dict] | None:
    """(is a file, the entry as the API returns it), or None to leave it out: a link out of
    the folder or into a .git, a broken link, something that's neither file nor folder."""
    link = entry.is_symlink()
    try:
        target = attachments.inside(root, Path(entry.path)) if link else Path(entry.path)
        info = target.stat() if link else entry.stat(follow_symlinks=False)
    except (attachments.Outside, OSError):
        return None
    folder = stat.S_ISDIR(info.st_mode)
    if not folder and not stat.S_ISREG(info.st_mode):
        return None
    return not folder, {
        "name": entry.name,
        "path": f"{prefix}/{entry.name}" if prefix else entry.name,
        "kind": "link" if link else "dir" if folder else "file",
        "bytes": None if folder else info.st_size,
        "modified": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds"),
        "type": None if folder else mimetypes.guess_type(target.name)[0],
    }
