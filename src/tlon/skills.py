"""A skill's own files, for apps' editors: list, read and save any file of a skill's folder.

A skill is a folder of the agent's skills folder with a SKILL.md. It may be a link to a folder
elsewhere (the shared dreaming skill in the tlon home, a skill kept in another repository),
which other agents may link too. Every path here is confined to the skill's real folder by the
same rules as `/raw` and `/dir` (attachments.py): no `..` out of it, no link that leads out of
it, nothing in a `.git` folder, and what was opened is checked again by its fd. A save commits
only that file, in the repository that holds it (`context.save_file`), so other committers'
work in a shared repository is never staged.
"""

import os
from pathlib import Path
from typing import BinaryIO

from tlon import AgentError, attachments, context, folders, registry
from tlon.manifest import Agent


class NotFound(LookupError):
    pass


class Outside(PermissionError):
    """A path that leads out of the skill's folder (`reason` says how)."""

    def __init__(self, message: str, reason: str = "outside"):
        super().__init__(message)
        self.reason = reason


def folder(agent: Agent, skill: str) -> Path:
    """The skill's folder as the skills folder lists it (it may be a link)."""
    if not skill or skill.startswith(".") or "/" in skill or "\x00" in skill \
            or not agent.skills:
        raise NotFound(f"{agent.name} has no skill {skill!r}")
    found = agent.skills / skill
    try:
        if found.is_dir() and (found / "SKILL.md").is_file():
            return found
    except OSError:
        pass
    raise NotFound(f"{agent.name} has no skill {skill!r}")


def _real(found: Path) -> str | None:
    try:
        return os.path.realpath(found)
    except (OSError, ValueError):
        return None


def owners() -> dict[str, list[str]]:
    """Every agent's skills by their real folder: real path -> the agents that have it."""
    found: dict[str, set[str]] = {}
    for name in registry.load():
        try:
            agent = registry.get(name)
            listed = sorted(agent.skills.iterdir()) if agent.skills and agent.skills.is_dir() \
                else []
        except (AgentError, OSError):
            continue
        for item in listed:
            try:
                if not (item / "SKILL.md").is_file():
                    continue
            except OSError:
                continue
            real = _real(item)
            if real:
                found.setdefault(real, set()).add(name)
    return {real: sorted(names) for real, names in found.items()}


def shared_by(agent_name: str, found: Path, known: dict[str, list[str]] | None = None
              ) -> list[str]:
    """The other agents whose skills are the same real folder."""
    real = _real(found)
    known = owners() if known is None else known
    return [n for n in known.get(real or "", []) if n != agent_name]


def listing(agent: Agent, skill: str, path: str, offset: int = 0) -> dict:
    """GET /skills/<skill>/dir: a folder of the skill, as `/dir` lists the agent's."""
    return list_in(folder(agent, skill), skill, path, offset)


def list_in(root: Path, skill: str, path: str, offset: int = 0) -> dict:
    """A folder of the skill whose folder is `root`."""
    try:
        return {**folders.listing(root, path, offset), "skill": skill}
    except attachments.Outside:
        raise Outside(f"{path!r} isn't in the {skill} skill") from None
    except FileNotFoundError:
        raise NotFound(f"no folder {path!r} in the {skill} skill") from None


def open_file(agent: Agent, skill: str, path: str) -> tuple[BinaryIO, Path]:
    """A file of the skill opened for reading, and its real path, checked by its fd."""
    return open_in(folder(agent, skill), skill, path)


def open_in(root: Path, skill: str, path: str) -> tuple[BinaryIO, Path]:
    """A file of the skill whose folder is `root`, as `open_file`."""
    try:
        return attachments.open_file(root, path)
    except attachments.Linked:
        raise Outside(f"{path!r} has other hard links: tlon doesn't serve it",
                      "linked") from None
    except attachments.Outside:
        raise Outside(f"{path!r} isn't in the {skill} skill") from None
    except FileNotFoundError:
        raise NotFound(f"no file {path!r} in the {skill} skill") from None


def _relative(agent: Agent, skill: str, real: Path) -> str:
    return real.relative_to(Path(os.path.realpath(folder(agent, skill)))).as_posix()


def read(agent: Agent, skill: str, path: str) -> dict:
    """GET /skills/<skill>/files: a file's text, with its hash (what a save checks), whether it
    can be edited, and which other agents share the skill."""
    stream, real = open_file(agent, skill, path)
    with stream:
        data = stream.read(context.MAX_TEXT + 1)
    whole = len(data) <= context.MAX_TEXT  # else only its first MB is shown
    root = folder(agent, skill)
    repo = context._toplevel(real.parent)
    return {"skill": skill, "path": _relative(agent, skill, real),
            "text": data[:context.MAX_TEXT].decode("utf-8", "replace"),
            "hash": context._hash(data) if whole else None,
            "editable": whole and context._utf8(data),
            "link": str(Path(os.path.realpath(root))) if root.is_symlink() else None,
            "repo": context.tilde(str(repo)) if repo else None,
            "shared_by": shared_by(agent.name, root)}


def save(agent: Agent, skill: str, path: str, body: dict) -> dict:
    """PUT /skills/<skill>/files: write one file of the skill and commit only it, in the
    repository it's in, if it hasn't changed since `base` (as `context.save`)."""
    stream, real = open_file(agent, skill, path)
    with stream:
        data = stream.read(context.MAX_TEXT + 1)
    if not context._utf8(data):
        raise context.Invalid(f"{path} isn't UTF-8 text, so it can't be edited here; "
                              "use an editor")
    shown = f"skills/{skill}/{_relative(agent, skill, real)}"
    return {**context.save_file(agent, shown, real, context._toplevel(real.parent), body),
            "skill": skill, "path": _relative(agent, skill, real)}
