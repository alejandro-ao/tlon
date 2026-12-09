"""Images from anywhere in the user's home folder, for `/image`: what an agent's markdown shows
with `![…](/Users/you/Downloads/chart.png)`, `file:///…` or `~/…`.

Only images are served, recognised by their first bytes, never by name; only from inside the
real home folder, and never from `.git`, `~/.ssh`, `~/.gnupg`, `~/Library` or a Photos library.
The file is opened once; everything after that (where it really is, what it is, its links, its
size, its type) is checked on that open file, which is also what's sent, so a file swapped for
a link in between can't be read.
"""

import os
import pwd
import re
import stat
import unicodedata
import zlib
from pathlib import Path
from typing import BinaryIO

from tlon.attachments import MISSING, OPEN_FLAGS, real_path

LIMIT = 20 * 1024 * 1024  # bytes
SNIFF = 8192  # bytes read to recognise the type; an SVG must start within them
PRIVATE = [".ssh", ".gnupg", "library"]  # folders right under home, any letter case
# Sizes of a BMP's DIB header: what tells a bitmap from text that starts with "BM".
BMP_HEADERS = {12, 16, 40, 52, 56, 64, 108, 124}
SPACE = b" \t\r\n"
# A cloud file (iCloud Drive, File Provider) whose bytes aren't on this Mac: reading it would
# download it.
DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


class Refused(Exception):
    """A path that isn't served: its status, a short reason for apps, and a message that never
    names an absolute path."""

    def __init__(self, code: int, reason: str, message: str):
        super().__init__(message)
        self.code = code
        self.reason = reason


def bad_path() -> Refused:
    return Refused(400, "bad_path", "pass an absolute path, or one that starts with ~/")


def outside() -> Refused:
    return Refused(403, "outside_home", "that file isn't in your home folder")


def private() -> Refused:
    return Refused(403, "private", "that file is in a private folder")


def missing() -> Refused:
    return Refused(404, "missing", "no file at that path")


def not_downloaded() -> Refused:
    return Refused(403, "not_downloaded", "that file is in the cloud and isn't downloaded")


def user_home() -> str:
    """The user's home folder, from the user database (not `HOME`). `TLON_IMAGE_HOME` replaces
    it, for tests: only whoever starts `tlon serve` sets its environment, not an agent."""
    override = os.environ.get("TLON_IMAGE_HOME")
    return override if override is not None else pwd.getpwuid(os.getuid()).pw_dir


def requested(path: str, home: str) -> Path:
    """The path asked for, absolute and normalised: `~/…` is in `home`, `~user` isn't
    allowed, nor is a relative path or a NUL byte."""
    if not path or "\x00" in path:
        raise bad_path()
    if path == "~" or path.startswith("~/"):
        path = home + path[1:]
    elif not path.startswith("/"):  # relative, or ~user
        raise bad_path()
    if any(key(part) == ".git" for part in Path(path).parts):  # before `..` is collapsed
        raise private()
    return Path(os.path.normpath(path))


def key(part: str) -> str:
    """A path part as macOS compares names: ignoring case and Unicode normalisation."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", part).casefold())


def _below(path: Path, home: Path, exact: bool) -> tuple[str, ...] | None:
    """`path`'s parts below `home`, or None if it isn't in it."""
    parts, top = path.parts, home.parts
    head = parts[:len(top)]
    same = head == top if exact else [key(p) for p in head] == [key(p) for p in top]
    return parts[len(top):] if len(parts) >= len(top) and same else None


def under(path: Path, homes: list[Path], exact: bool = False) -> tuple[str, ...]:
    """`path`'s parts below the home folder (given as any of its spellings), checked: Refused
    if it's outside it or in a private folder. Home is matched ignoring case and Unicode
    normalisation, unless `exact` (for real paths, spelled as they are on disk)."""
    for home in homes:
        rest = _below(path, home, exact)
        if rest is not None:
            break
    else:
        raise outside()
    keys = [key(p) for p in rest]
    if (".git" in keys or keys[:1] and keys[0] in PRIVATE
            or any(k.endswith(".photoslibrary") for k in keys)):
        raise private()
    return rest


def resolve(path: Path) -> Path:
    """`path` with its links resolved (a separate step, so tests can change files after it)."""
    return Path(os.path.realpath(path))


def kind(head: bytes) -> str | None:
    """The image type of a file that starts with `head`, by its magic bytes; None if it isn't
    one served (TIFF and HEIC aren't: browsers can't show them). Only the start is checked:
    a valid header followed by anything else still passes (served as that image type, which
    nosniff and the CSP keep from being run or read as anything else)."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):  # and a whole IHDR chunk, with its checksum
        ihdr = head[8:16] == b"\0\0\0\x0dIHDR"
        return "image/png" if ihdr and zlib.crc32(head[12:29]) == int.from_bytes(
            head[29:33], "big") else None
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:2] == b"BM" and int.from_bytes(head[14:18], "little") in BMP_HEADERS:
        return "image/bmp"
    if _avif(head):
        return "image/avif"
    if _svg(head):
        return "image/svg+xml"
    return None


def _avif(head: bytes) -> bool:
    """An ISO media file whose `ftyp` box names the AVIF brand (HEIC's brands don't)."""
    if head[4:8] != b"ftyp":
        return False
    end = min(int.from_bytes(head[:4], "big"), len(head))
    brands = [head[8:12]] + [head[i:i + 4] for i in range(16, end - 3, 4)]
    return any(brand in (b"avif", b"avis") for brand in brands)


def _svg(head: bytes) -> bool:
    """Text whose first element is `<svg`, after a BOM, whitespace, an XML declaration,
    comments and an SVG doctype (as matplotlib writes; one with its own entities is refused)."""
    text = head.removeprefix(b"\xef\xbb\xbf")
    i = 0
    while True:
        while i < len(text) and text[i] in SPACE:
            i += 1
        rest = text[i:i + 64]
        if re.match(rb"<\?xml\s", rest):
            end, skip = text.find(b"?>", i), 2
        elif rest.startswith(b"<!--"):
            end, skip = text.find(b"-->", i + 4), 3
        elif re.match(rb"<!DOCTYPE\s+svg[\s>]", rest):
            end, skip = _doctype_end(text, i), 1
        else:
            return re.match(rb"<svg[\s/>]", rest) is not None
        if end < 0:
            return False
        i = end + skip


def _doctype_end(text: bytes, i: int) -> int:
    """Where the doctype at `i` ends (its `>` outside quotes); -1 if it doesn't within `text`
    or defines its own entities (a `[`)."""
    quote = None
    for j in range(i, len(text)):
        c = text[j]
        if quote is not None:
            quote = None if c == quote else quote
        elif c in b"\"'":
            quote = c
        elif c == ord("["):
            return -1
        elif c == ord(">"):
            return j
    return -1


def open_image(path: str) -> tuple[BinaryIO, str, int]:
    """An image under the home folder, opened: its stream, type and size. Refused if it isn't
    served; OSError if it can't be read."""
    home = user_home()
    if not os.path.isabs(home):
        raise Refused(403, "outside_home", "tlon can't tell where your home folder is")
    asked = requested(path, home)
    home_fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        real_home = real_path(home_fd)
    finally:
        os.close(home_fd)
    homes = [Path(os.path.normpath(home)), Path(os.path.realpath(home)), real_home]
    if Path("/") in homes:  # everything would be "in" it
        raise Refused(403, "outside_home", "tlon can't tell where your home folder is")
    under(asked, homes)  # by its text, before the disk is touched
    resolved = resolve(asked)
    under(resolved, homes)  # where its links lead, so a link out is refused even if dangling
    try:
        # A cloud file is refused before it's opened, which may already download it.
        if getattr(os.lstat(resolved), "st_flags", 0) & DATALESS:
            raise not_downloaded()
        # The last part isn't a link once resolved: if it's one now, it was swapped in.
        fd = os.open(resolved, OPEN_FLAGS | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in MISSING:
            raise missing() from None
        raise
    try:
        under(real_path(fd), [real_home], exact=True)  # what was opened, wherever it leads now
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):  # a folder, a FIFO, a device: opened without waiting
            raise missing()
        if info.st_nlink != 1:  # its path is only the name it was opened by: it may be private
            raise Refused(403, "linked", "that file has other hard links")
        if getattr(info, "st_flags", 0) & DATALESS:
            raise not_downloaded()
        if info.st_size > LIMIT:
            raise Refused(413, "too_large", f"the image is over the {LIMIT // 2**20} MB limit")
        mime = kind(os.pread(fd, SNIFF, 0))
        if mime is None:
            raise Refused(403, "not_image",
                          "that file isn't a PNG, JPEG, GIF, WebP, BMP, AVIF or SVG image")
        return os.fdopen(fd, "rb"), mime, info.st_size
    except BaseException:
        os.close(fd)
        raise
