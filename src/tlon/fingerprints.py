"""What an agent reads when its harness starts: its context files and its skills, fingerprinted,
so a chat can tell which of them changed since its process started (`/reload` reads them
again).

Paths are relative to the agent's folder when inside it. A skill is one entry: its folder,
with every file in it.
"""

import functools
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from tlon.manifest import Agent

MAX_FILES = 500  # files of one skill that count; a bigger folder counts only these
BIG = 5 * 1024 * 1024  # a file this size or larger counts by its size and time, not content


@dataclass(frozen=True)
class Seen:
    signature: tuple  # (name, mtime_ns, size) of each file: cheap to compare
    digest: str  # of the contents
    skill: str | None = None  # the skill's name, for a skill's folder


def _name(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def entries(agent: Agent) -> list[tuple[str, Path, str | None]]:
    """`(name, path, skill)` for each context file, then each skill (as the agent's skills
    list shows them: folders with a SKILL.md)."""
    found = [(_name(agent.path, f), f, None) for f in agent.loaded]
    if agent.skills and agent.skills.is_dir():
        for folder in sorted(agent.skills.iterdir()):
            if (folder / "SKILL.md").is_file():
                found.append((_name(agent.path, folder), folder, folder.name))
    return found


def _files(path: Path) -> list[tuple[str, Path]]:
    if path.is_file():
        return [(path.name, path)]
    found = []
    # A linked skill folder is followed; linked folders inside it aren't.
    for folder, dirs, files in os.walk(path):
        dirs.sort()
        for file in sorted(files):
            full = Path(folder, file)
            found.append((full.relative_to(path).as_posix(), full))
            if len(found) >= MAX_FILES:
                return found
    return found


def _signature(path: Path) -> tuple:
    found = []
    for name, file in _files(path):
        try:
            stat = file.stat()
        except OSError:
            continue
        found.append((name, stat.st_mtime_ns, stat.st_size))
    return tuple(found)


@functools.lru_cache(maxsize=512)
def _digest(path: str, signature: tuple) -> str:
    """Cached per signature: files are read again only when they change."""
    root, sha = Path(path), hashlib.sha256()
    for name, mtime, size in signature:
        sha.update(f"{name}\0{size}\0".encode())
        file = root if root.is_file() else root / name
        if size >= BIG:
            sha.update(str(mtime).encode())
            continue
        try:
            sha.update(file.read_bytes())
        except OSError:
            sha.update(b"\0unreadable")
    return sha.hexdigest()


def snapshot(agent: Agent) -> dict[str, Seen]:
    """The agent's context files and skills as they are now."""
    found = {}
    for name, path, skill in entries(agent):
        signature = _signature(path)
        found[name] = Seen(signature, _digest(str(path), signature), skill)
    return found


def compare(before: dict[str, Seen], after: dict[str, Seen]) -> list[dict]:
    """Each entry of `after`, `changed` if it's new or its content differs from `before`;
    then those gone since, with `removed: true`."""
    out = []
    for name, seen in after.items():
        old = before.get(name)
        out.append({"path": name, "changed": old is None or old.digest != seen.digest,
                    **({"skill": seen.skill} if seen.skill else {})})
    for name, seen in before.items():
        if name not in after:
            out.append({"path": name, "changed": True, "removed": True,
                        **({"skill": seen.skill} if seen.skill else {})})
    return out


def changed(agent: Agent, before: dict[str, Seen]) -> list[str]:
    """Paths of the entries that changed, appeared or went away since `before`."""
    if not before:
        return []
    return [e["path"] for e in compare(before, snapshot(agent)) if e["changed"]]
