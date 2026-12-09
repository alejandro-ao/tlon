"""Files sent with chat messages: saved in the agent's folder under
`attachments/<YYYY-MM-DD>/<name>`, and files of that folder served back for previews.

Every path here is checked against the agent's real folder (symlinks resolved), so a name or
path can't reach outside it.
"""

import errno
import fcntl
import itertools
import mimetypes
import os
import stat
import unicodedata
from datetime import date
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from tlon.threads import IMAGE_TYPES

FOLDER = "attachments"
DEFAULT_LIMIT = 100 * 1024 * 1024  # bytes per file
# Errors that mean "no such file here": missing, a file used as a folder, a link loop, too long.
MISSING = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG}
# Opens without side effects: a FIFO or a terminal can't block or become the controlling one.
OPEN_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
# macOS can open a file only to look at it (no read permission needed); elsewhere, read-only.
PEEK_FLAGS = OPEN_FLAGS | getattr(os, "O_EVTONLY", 0)
MAX_NAME = 200  # bytes, below every file system's limit with room for "-N"
CHUNK = 1024 * 1024
UNSAFE = set('/\\:*?"<>|')
GITIGNORE = "# Files sent to the agent from tlon apps\n*\n"


class TooLarge(ValueError):
    pass


class Incomplete(ValueError):
    """The upload ended before the bytes it announced arrived."""


class Outside(PermissionError):
    """A path that isn't in the agent's folder (or is in its .git)."""


class Linked(PermissionError):
    """A file with other hard links (or none left): its fd's path is only the name it was
    opened by, so it could be a file outside the folder, or in a .git, under another name."""


def safe_name(name: str) -> str:
    """A file name that stays in its folder: the last path part, without control characters,
    characters some file systems reject, or leading dots; "file" if nothing is left."""
    name = unicodedata.normalize("NFC", name.replace("\\", "/").rsplit("/", 1)[-1])
    name = "".join("_" if c in UNSAFE or unicodedata.category(c).startswith("C") else c
                   for c in name)
    name = name.strip().lstrip(".").strip()
    suffix = PurePosixPath(name).suffix if name else ""
    if len(suffix) > 16 or suffix == name:
        suffix = ""
    stem = name[:len(name) - len(suffix)]
    while stem and len((stem + suffix).encode()) > MAX_NAME:
        stem = stem[:-1]
    return (stem.rstrip() or "file") + suffix


def inside(root: Path, path: Path) -> Path:
    """`path` resolved, if it's in `root` and not in a .git folder; else Outside. The .git check
    ignores case: on case-insensitive file systems (macOS's default) `.GIT` is the same folder."""
    real_root, real = root.resolve(), path.resolve()
    if not within(real_root, real):
        raise Outside(f"{path} isn't in the agent's folder")
    return real


def within(real_root: Path, real: Path) -> bool:
    """Whether a real (resolved) path is in the agent's real folder and not in a .git folder."""
    return real.is_relative_to(real_root) and not any(
        part.casefold() == ".git" for part in real.relative_to(real_root).parts)


def real_path(fd: int) -> Path:
    """The real path of what `fd` has open, in the case it has on disk: what was opened, which
    a check of the name before opening can't promise (the name may have changed since)."""
    if hasattr(fcntl, "F_GETPATH"):  # macOS
        buffer = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(buffer.split(b"\0", 1)[0]))
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


def _folder(root: Path, day: date) -> Path:
    """The day's attachments folder, made on first use. `attachments/` ignores itself in git, so
    uploads don't show as uncommitted files or get pushed with the agent."""
    base = inside(root, root / FOLDER)
    base.mkdir(exist_ok=True)  # uploads run at once: several may make it
    _ignore(base)
    folder = base / day.isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    return inside(root, folder)


def _ignore(base: Path) -> None:
    """Write `attachments/.gitignore` if it's missing (the folder may predate tlon, or the file
    may have been deleted); created exclusively, so it's written once and never clobbered."""
    try:
        fd = os.open(base / ".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return
    with os.fdopen(fd, "w") as out:
        out.write(GITIGNORE)


def _reserve(folder: Path, name: str) -> tuple[Path, int]:
    """Create `name` in `folder`, or `name-2`, `name-3`… if it's taken; the file and its fd."""
    suffix = PurePosixPath(name).suffix
    stem = name[:len(name) - len(suffix)]
    for n in itertools.count(1):
        file = folder / (name if n == 1 else f"{stem}-{n}{suffix}")
        try:
            return file, os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
    raise AssertionError("unreachable")


def save(root: Path, name: str, stream: BinaryIO, length: int,
         limit: int = DEFAULT_LIMIT, day: date | None = None) -> dict:
    """Write `length` bytes from `stream` to `<root>/attachments/<day>/<safe name>`."""
    if length > limit:
        raise TooLarge(f"the file is {length} bytes; the limit is {limit}")
    file, fd = _reserve(_folder(root, day or date.today()), safe_name(name))
    try:
        with os.fdopen(fd, "wb") as out:
            left = length
            while left:
                chunk = stream.read(min(CHUNK, left))
                if not chunk:
                    raise Incomplete(f"the upload stopped after {length - left} of {length} bytes")
                out.write(chunk)
                left -= len(chunk)
    except BaseException:
        file.unlink(missing_ok=True)
        raise
    return describe(root, file)


def copy(source: BinaryIO, out: BinaryIO, size: int) -> int:
    """Copy the first `size` bytes, or fewer if `source` ends first; the count copied. A file
    that grows while it's sent (a log, an output being written) can't overrun the
    Content-Length."""
    left = size
    while left:
        chunk = source.read(min(CHUNK, left))
        if not chunk:
            break
        out.write(chunk)
        left -= len(chunk)
    return size - left


def mime(path: Path | str) -> str:
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


def describe(root: Path, file: Path) -> dict:
    """An attachment as the API returns it; `path` is relative to the agent's folder."""
    return {
        "path": file.resolve().relative_to(root.resolve()).as_posix(),
        "name": file.name,
        "size": file.stat().st_size,
        "mime": mime(file),
        "kind": "image" if file.suffix.lower() in IMAGE_TYPES else "file",
    }


def relative(root: Path, path: str) -> str:
    """`path` (relative to the agent's folder, or absolute inside it) as a normalised path
    relative to the folder, "." for the folder itself; checked by its text alone, before the
    disk is touched, so a request can't learn what lies outside through `..` (`a/../..` leaves
    even if `a` is a link). Outside if it leaves the folder or names a .git folder;
    FileNotFoundError for a NUL byte. `~` is a name like any other, not the home folder."""
    if "\x00" in path:
        raise FileNotFoundError(f"no file {path!r} in the agent's folder")
    norm = os.path.normpath(path or ".")
    if os.path.isabs(norm):
        bases = {root.resolve(), Path(os.path.normpath(root.absolute()))}
        base = next((b for b in bases if Path(norm).is_relative_to(b)), None)
        if base is None:
            raise Outside(f"{path!r} isn't in the agent's folder")
        norm = os.path.relpath(norm, base)
    parts = Path(norm).parts
    if parts[:1] == (os.pardir,) or any(part.casefold() == ".git" for part in parts):
        raise Outside(f"{path!r} isn't in the agent's folder")
    return norm


def open_inside(root: Path, path: str, flags: int = OPEN_FLAGS) -> tuple[int, Path, Path]:
    """Open `path` in the agent's folder; its fd, its real path and the folder's real path. The
    name is checked first (`relative`, then its links resolved), and what was opened is checked
    again by its fd, so a folder swapped for a link out in between can't lead out. Outside if
    it isn't in the folder; FileNotFoundError if it's missing (or a link loop)."""
    rel = relative(root, path)
    try:
        inside(root, root / rel)
    except Outside:
        raise
    except (OSError, RuntimeError):
        raise FileNotFoundError(f"no file {path!r} in the agent's folder") from None
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        real_root = real_path(root_fd)
        fd = os.open(rel, flags, dir_fd=root_fd)
    except OSError as exc:
        if exc.errno in MISSING:
            raise FileNotFoundError(f"no file {path!r} in the agent's folder") from None
        raise
    finally:
        os.close(root_fd)
    try:
        real = real_path(fd)
        if not within(real_root, real):
            raise Outside(f"{path!r} isn't in the agent's folder")
    except BaseException:
        os.close(fd)
        raise
    return fd, real, real_root


def open_file(root: Path, path: str) -> tuple[BinaryIO, Path]:
    """A file of the agent's folder opened for reading, and its real path (see `open_inside`):
    FileNotFoundError if there's no such file, Outside if it isn't in the folder, Linked if it
    has other hard links."""
    if not path:
        raise FileNotFoundError("pass a file's path")
    fd, real, _ = open_inside(root, path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError(f"no file {path!r} in the agent's folder")
        if info.st_nlink != 1:
            raise Linked(f"{path!r} has other hard links")
        return os.fdopen(fd, "rb"), real
    except BaseException:
        os.close(fd)
        raise


def resolve(root: Path, path: str) -> Path:
    """A file in the agent's folder, from a path relative to it or an absolute one inside it,
    checked by name (for paths a message names): FileNotFoundError if there's no such file,
    Outside if it isn't in the folder."""
    if not path:
        raise FileNotFoundError("pass a file's path")
    try:
        real = inside(root, root / relative(root, path))
    except Outside:
        raise
    except (OSError, RuntimeError):
        raise FileNotFoundError(f"no file {path!r} in the agent's folder") from None
    if not real.is_file():
        raise FileNotFoundError(f"no file {path!r} in the agent's folder")
    return real


def message_paths(root: Path, given) -> list[str]:
    """The attachment paths a message names, checked and made relative to the agent's folder."""
    if not isinstance(given, list) or not all(isinstance(p, str) for p in given):
        raise ValueError("`attachments` must be a list of paths")
    real_root = root.resolve()
    return [resolve(root, p).relative_to(real_root).as_posix() for p in given]
