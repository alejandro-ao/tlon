"""What an agent reads at start besides its own context files and skills: tlon's workspace
note and, for Tau, the files Tau loads by itself. A chat lists them (`context_auto`), and
`/context/auto` reads them and saves the ones in ~/.agents.

What Tau loads (its `context.py`, `resources.py` and `skills.py`), for a folder it trusts:
- SYSTEM.md, the agent folder's `.tau/` one or else Tau's own; and APPEND_SYSTEM.md, both.
  `--append-system-prompt`, which tlon passes, adds to them.
- AGENTS.md in Tau's folder, in ~/.agents, in every folder from the project's root (the
  nearest one up with a marker) down to the agent's, and in the agent's `.tau/`, `.agents/`.
- `skills/` in the same four places; a later one hides an earlier one of the same name.

The routes are an allowlist: a path must be a listed item, or be in a listed skill's folder,
where the same rules as `/skills/<skill>` apply. Only files really in ~/.agents are written,
never Tau's folder, and never through git.
"""

import os
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from tlon import attachments, context, harnesses, skills
from tlon.manifest import Agent

MAX_SKILLS = 500  # per skills folder
# What Tau takes for a project's root.
MARKERS = (".git", "pyproject.toml", "uv.lock", "setup.py", "package.json")


@dataclass(frozen=True)
class Item:
    path: str  # its key: `workspace.md`, `~/…`, or absolute outside the home folder
    source: str  # tlon | global
    file: Path  # what the agent reads at start (a skill's SKILL.md)
    base: Path  # the folder it's looked up from: links under it lead elsewhere
    skill: str | None = None

    @property
    def unit(self) -> Path:
        """The file, or the skill's folder."""
        return self.file.parent if self.skill else self.file


class ReadOnly(context.Refused):
    code = 403

    def __init__(self, message: str):
        super().__init__(message, reason="read_only")


def agents_home() -> Path:
    """The folder Tau shares with other harnesses: always in the home folder."""
    return Path.home() / ".agents"


def _shown(path: Path) -> str:
    """`~/…` in the home folder, else absolute."""
    for home in (Path.home(), Path.home().resolve()):  # (an agent's folder is resolved)
        if path.is_relative_to(home):
            return f"~/{path.relative_to(home).as_posix()}"
    return str(path)


def _is_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except (OSError, ValueError):
        return False


def items(agent: Agent) -> list[Item]:
    """The tlon note, then global files in the order they're read, then global skills by
    name. A file that's one of the agent's own, or listed already, is left out."""
    found = []
    note = harnesses.workspace_prompt(agent)
    if note:
        found.append(Item(note.name, "tlon", note, note.parent))
    if agent.harness == "tau":
        found += _tau(agent)
    return found


def _tau(agent: Agent) -> list[Item]:
    tau, shared = harnesses.tau_home(), agents_home()
    own_tau, own_agents = agent.path / ".tau", agent.path / ".agents"

    system = next((f for f in (own_tau / "SYSTEM.md", tau / "SYSTEM.md") if _is_file(f)), None)
    files = [system] if system else []
    files += [tau / "APPEND_SYSTEM.md", own_tau / "APPEND_SYSTEM.md",
              tau / "AGENTS.md", shared / "AGENTS.md",
              *(folder / "AGENTS.md" for folder in _project(agent.path)),
              own_tau / "AGENTS.md", own_agents / "AGENTS.md"]
    winners: dict[str, Path] = {}  # a skill's name -> its folder
    for folder in (tau / "skills", shared / "skills", own_tau / "skills", own_agents / "skills"):
        winners.update(_skills(folder))

    own = [*agent.loaded, *(f / "SKILL.md" for f in _skills(agent.skills).values())]
    seen = {os.path.realpath(f) for f in own}
    found: dict[str, Item] = {}  # by real path: one file is listed once
    for file, skill in [*((f, None) for f in files if _is_file(f)),
                        *((winners[name] / "SKILL.md", name) for name in sorted(winners))]:
        real = os.path.realpath(file)
        if real in seen:
            continue
        base = next((b for b in (tau, shared) if file.is_relative_to(b)),
                    agent.path if file.is_relative_to(agent.path) else file.parent)
        item = Item(_shown(file.parent if skill else file), "global", file, base, skill)
        # The same file under two names: the name that isn't a link, which may be editable.
        if real not in found or (_linked(found[real]) and not _linked(item)):
            found[real] = item
    return list(found.values())


def _skills(folder: Path | None) -> dict[str, Path]:
    """The skills in a skills folder, by name: its folders with a SKILL.md."""
    try:
        listed = sorted(folder.iterdir())[:MAX_SKILLS] if folder else []
    except OSError:
        return {}
    return {f.name: f for f in listed if _is_file(f / "SKILL.md")}


def _project(cwd: Path) -> list[Path]:
    """The folders from the project's root down to `cwd`."""
    for n, folder in enumerate((cwd, *cwd.parents)):
        if any(os.path.exists(folder / marker) for marker in MARKERS):
            return [*reversed(cwd.parents[:n]), cwd]
    return [cwd]


def _linked(item: Item) -> bool:
    """Whether a link under its base leads to it."""
    path = item.unit
    while path != item.base and path != path.parent:
        if path.is_symlink():
            return True
        path = path.parent
    return False


# The routes


def _find(agent: Agent, path: str) -> tuple[Item, str]:
    """The listed item `path` names, and the path inside it (a skill's folder)."""
    listed = items(agent)
    for item in listed:
        if path == item.path:
            return item, ""
    for item in listed:
        if item.skill and path.startswith(f"{item.path}/"):
            return item, path[len(item.path) + 1:]
    raise skills.NotFound(f"{path!r} isn't something {agent.name} reads automatically")


def _open(item: Item, inner: str) -> tuple[BinaryIO, Path, str]:
    """The file opened for reading, its real path (by its fd) and its path as the API names
    it. A skill's own path means its SKILL.md."""
    if item.skill:
        stream, real = skills.open_in(item.unit, item.skill, inner or "SKILL.md")
        inside = os.path.relpath(real, _true(item.unit) or os.path.realpath(item.unit))
        return stream, real, f"{item.path}/{inside}"
    try:
        fd = os.open(item.file, attachments.OPEN_FLAGS)
    except OSError as exc:
        if exc.errno in attachments.MISSING:
            raise skills.NotFound(f"no file {item.path!r}") from None
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise skills.NotFound(f"no file {item.path!r}")
        real = attachments.real_path(fd)
        return os.fdopen(fd, "rb"), real, item.path
    except BaseException:
        os.close(fd)
        raise


def _true(folder: Path) -> Path | None:
    """A folder's real path as the disk spells it, like `attachments.real_path`'s."""
    try:
        fd = os.open(folder, attachments.PEEK_FLAGS | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        return attachments.real_path(fd)
    finally:
        os.close(fd)


def _writable(real: Path) -> bool:
    """Whether a real path is in ~/.agents (which may itself be a link) and not in Tau's
    folder."""
    shared, tau = _true(agents_home()), _true(harnesses.tau_home())
    return shared is not None and attachments.within(shared, real) \
        and not (tau and real.is_relative_to(tau))


def _load(item: Item, inner: str) -> tuple[bytes, os.stat_result, Path, str, bool]:
    """A file's bytes (one more than MAX_TEXT at most), stat, real path, API path, and
    whether it can be edited."""
    stream, real, shown = _open(item, inner)
    with stream:
        info = os.fstat(stream.fileno())
        data = stream.read(context.MAX_TEXT + 1)
    editable = item.source == "global" and info.st_nlink == 1 \
        and len(data) <= context.MAX_TEXT and context._utf8(data) and _writable(real)
    return data, info, real, shown, editable


def read(agent: Agent, path: str) -> dict:
    """GET /context/auto"""
    item, inner = _find(agent, path)
    data, _, _, shown, editable = _load(item, inner)
    whole = len(data) <= context.MAX_TEXT  # else only its first MB is shown
    return {"path": shown, "source": item.source,
            "file": str(item.unit) + shown[len(item.path):],
            "text": data[:context.MAX_TEXT].decode("utf-8", "replace"),
            "hash": context._hash(data) if whole else None, "editable": editable,
            "link": os.path.realpath(item.unit) if _linked(item) else None}


def listing(agent: Agent, path: str, offset: int = 0) -> dict:
    """GET /context/auto/dir: a folder of a listed skill, as `/dir`, with every path as these
    routes take it."""
    item, inner = _find(agent, path)
    if not item.skill:
        raise skills.NotFound(f"{path!r} is a file, not a folder")
    found = skills.list_in(item.unit, item.skill, inner, offset)
    return {**found, "path": f"{item.path}/{found['path']}".rstrip("/"),
            "entries": [{**e, "path": f"{item.path}/{e['path']}"} for e in found["entries"]]}


def save(agent: Agent, path: str, body: dict) -> dict:
    """PUT /context/auto: write one file of ~/.agents if it hasn't changed since `base`. No
    commit is made, even if a git repository holds it."""
    text, base = context._text(body, "text"), context._text(body, "base")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise context.Invalid("`text` isn't valid Unicode text") from None
    if len(data) > context.MAX_TEXT:
        raise context.Invalid(f"`text` is over the {context.MAX_TEXT // (1024 * 1024)} MB limit")
    item, inner = _find(agent, path)
    with context.WRITING:
        current, info, real, shown, editable = _load(item, inner)
        if not editable:
            raise ReadOnly(f"{shown} is read-only here: only text files in ~/.agents can be "
                           "edited")
        now = context._hash(current)
        if now != base:
            raise _changed(shown, now)
        if data != current:
            _replace(real, data, info, shown)
    return {"path": shown, "hash": context._hash(data), "commit": None}


def _changed(shown: str, now: str | None = None) -> context.Conflict:
    return context.Conflict(f"{shown} changed since you opened it", reason="changed", hash=now,
                            changed_by=None)


def _replace(real: Path, data: bytes, info: os.stat_result, shown: str) -> None:
    """Replace the file that was read (`info`) atomically, keeping its mode. Everything goes
    through its folder's fd, checked once open, so a folder swapped for a link meanwhile can't
    send the write elsewhere."""
    folder = os.open(real.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    tmp = f".tlon-write-{uuid.uuid4().hex}"
    try:
        if attachments.real_path(folder) != real.parent:
            raise _changed(shown)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600,
                     dir_fd=folder)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            if not _same(real.name, folder, info):
                raise _changed(shown)
            os.replace(tmp, real.name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            os.unlink(tmp, dir_fd=folder)
            raise
    finally:
        os.close(folder)


def _same(name: str, folder: int, info: os.stat_result) -> bool:
    """Whether `name` is still the file that was read, unchanged."""
    try:
        now = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return False
    return (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns) == \
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
