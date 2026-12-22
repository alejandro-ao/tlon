"""What an agent's harness reads into its context when it starts, fingerprinted: its context
files and each skill's SKILL.md (the rest of a skill's folder is read only when the agent
uses the skill). A chat compares them with what its process started with (`/reload` reads
them again).

Paths are relative to the agent's folder when inside it; a skill is listed by its folder.
Only regular files are read (never a FIFO or a device), and at most BIG bytes of one: a
larger file counts by its size and time. Links are followed, as the harness follows them:
context files and skills shared between agents are links to files outside the folder.
Fingerprinting never fails: what can't be read is unknown (`changed: null`).

What the agent reads automatically besides those (`autocontext`) is kept in a snapshot of its
own (`auto_snapshot`), so it never shows among the agent's own files.
"""

import functools
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from tlon import autocontext
from tlon.manifest import Agent

BIG = 1024 * 1024
MAX_SKILLS = 500


@dataclass(frozen=True)
class Seen:
    signature: tuple | None  # (device, inode, size, mtime_ns); None: unreadable
    digest: str | None  # of the content; None: unknown
    skill: str | None = None  # the skill's name, for a skill
    source: str | None = None  # tlon | global, for what's read automatically


def _name(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name


def entries(agent: Agent) -> list[tuple[str, Path, str | None]]:
    """`(name, file, skill)`: each context file, then each skill's SKILL.md (as the agent's
    skills list shows them: folders with a SKILL.md)."""
    found = [(_name(agent.path, f), f, None) for f in agent.loaded]
    if agent.skills:
        try:
            folders = sorted(agent.skills.iterdir())[:MAX_SKILLS]
        except OSError:
            folders = []
        for folder in folders:
            skill_md = folder / "SKILL.md"
            if _regular(skill_md):
                found.append((_name(agent.path, folder), skill_md, folder.name))
    return found


def _regular(path: Path) -> os.stat_result | None:
    try:
        info = path.stat()
    except (OSError, ValueError):
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _signature(path: Path) -> tuple | None:
    info = _regular(path)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) if info else None


@functools.lru_cache(maxsize=1024)
def _digest(path: str, signature: tuple) -> str | None:
    """Cached per signature: a file is read again only when it changes."""
    sha = hashlib.sha256(f"{signature[2]}\0".encode())
    if signature[2] >= BIG:
        sha.update(str(signature[3]).encode())
        return sha.hexdigest()
    try:  # non-blocking: a file swapped for a FIFO since the stat can't hang
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        sha.update(os.read(fd, BIG))
    except OSError:
        return None
    finally:
        os.close(fd)
    return sha.hexdigest()


def _seen(path: Path, skill: str | None, source: str | None = None) -> Seen:
    signature = _signature(path)
    return Seen(signature, _digest(str(path), signature) if signature else None, skill, source)


def snapshot(agent: Agent) -> dict[str, Seen] | None:
    """The agent's context files and skills as they are now; None if they can't be listed."""
    try:
        return {name: _seen(path, skill) for name, path, skill in entries(agent)}
    except Exception:  # never fail opening or reloading a chat over this
        return None


def auto_snapshot(agent: Agent) -> dict[str, Seen] | None:
    """What the agent reads automatically, as it is now; None if it can't be listed."""
    try:
        return {i.path: _seen(i.file, i.skill, i.source) for i in autocontext.items(agent)}
    except Exception:  # as `snapshot`
        return None


def compare(before: dict[str, Seen] | None, after: dict[str, Seen] | None) -> list[dict]:
    """Each entry of `after`: `changed` if it's new or its content differs from `before`
    (`null` if either is unknown); then those gone since, with `removed: true`."""
    out = []
    for name, seen in (after or {}).items():
        old = (before or {}).get(name)
        if before is None or seen.digest is None or (old is not None and old.digest is None):
            changed = None
        else:
            changed = old is None or old.digest != seen.digest
        out.append({"path": name, "changed": changed,
                    **({"skill": seen.skill} if seen.skill else {})})
    if before is not None and after is not None:
        for name, seen in before.items():
            if name not in after:
                out.append({"path": name, "changed": True, "removed": True,
                            **({"skill": seen.skill} if seen.skill else {})})
    return out


def changed(agent: Agent, before: dict[str, Seen] | None,
            now: dict[str, Seen] | None = None) -> list[str] | None:
    """Paths of the entries that changed, appeared or went away since `before` (to `now`,
    else as they are now); None if that's unknown."""
    if before is None:
        return None
    now = now if now is not None else snapshot(agent)
    return [e["path"] for e in compare(before, now) if e["changed"]]


def read(before: dict[str, Seen] | None, now: dict[str, Seen] | None) -> list[dict] | None:
    """What a process read when it started (`before`), in the order it read it, each marked
    as `compare` marks it against `now` (`changed: null` if `now` is unknown); None if
    `before` is unknown."""
    if before is None:
        return None
    marked = {e["path"]: e for e in compare(before, now)}
    return [marked.get(name) or {"path": name, "changed": None,
                                 **({"skill": seen.skill} if seen.skill else {})}
            for name, seen in before.items()]


def auto(before: dict[str, Seen] | None, now: dict[str, Seen] | None) -> list[dict] | None:
    """What a process read automatically when it started, marked as `read` marks it, and what
    it would read as well if it started now (`added: true`): the tlon note, files, then skills
    by name. None if `before` is unknown."""
    if before is None:
        return None
    found = [{**e, "source": before[e["path"]].source} for e in read(before, now)]
    found += [{"path": name, "source": seen.source, "changed": True, "added": True,
               **({"skill": seen.skill} if seen.skill else {})}
              for name, seen in (now or {}).items() if name not in before]
    return sorted(found, key=lambda e: (e["source"] != "tlon", e.get("skill") or ""))
