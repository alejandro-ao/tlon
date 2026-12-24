"""The three places a backup can go (`backups`): a private Hugging Face bucket, a folder, or
wherever your own command puts it.

Each keeps the same layout, and every method speaks in paths below `<machine>/<agent>/`:

    databases/<id>/<UTC time>.sqlite3     dated copies
    files/…                               a mirror of the agent's outputs/ and data/
    private/<UTC time>.tlonbackup         a private agent's encrypted copies
    index.json                            what's there

What goes to a place is staged first, in the folder `staging` gives, then `upload`ed. Only
`remove` and `remove_plain` ever delete there, and only this machine's copies.

- **hf** runs the `hf` command, never a shell, and never sees its token. `upload` asks the
  bucket whether it's private every time, and sends nothing unless it says so.
- **folder** renames staged files into place, so a copy is there whole or not at all. A folder
  that's gone (an unplugged disk) is an error; it's never made.
- **command** runs yours, without a shell, on the staged folder. It can't list or delete.
"""

import contextlib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from tlon import AgentError

PREFIX = "hf://buckets/"
BUCKET = re.compile(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", re.ASCII)
DEFAULT_BUCKET = "tlon-backups"
MACHINE = re.compile(r"[a-z0-9][a-z0-9-]*")
INDEX = "index.json"
PARTIAL = ".tlon-partial-"
# What tlon names itself, below an agent's folder: the only paths `remove` accepts.
DATED = re.compile(r"(databases/[a-z0-9][a-z0-9-]*/\d{8}T\d{6}Z\.sqlite3"
                   r"|private/\d{8}T\d{6}Z\.tlonbackup)")
INSTALL = "uv tool install huggingface_hub"
LOGIN = "hf auth login"
ASK, SEND = 120, 6 * 3600  # seconds an hf command may take: to answer, to copy
BATCH = 512 * 1024 * 1024  # bytes staged before they're sent, so staging needs little disk


class Failed(AgentError):
    """A place that can't take (or give) a copy now. `kind`: auth, missing, public, space,
    network or other."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class Manual(AgentError):
    """tlon can't fetch copies from here: the place is a command with no way back."""


def of_os(exc: OSError, doing: str) -> Failed:
    """A file system's error as a place's, without paths."""
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return Failed("space", f"there's no space left on the disk {doing}")
    if exc.errno in (errno.ENOENT, errno.ENODEV, errno.ENXIO, errno.EIO, errno.ENOTDIR,
                     errno.ESTALE):
        return Failed("missing", f"the disk or folder went away {doing}")
    return Failed("other", f"{exc.strerror or type(exc).__name__} {doing}")


def nfc(path: str) -> str:
    """Names as compared: some disks change how accents are stored."""
    return unicodedata.normalize("NFC", path)


def _environ() -> dict:
    return {k: v for k, v in os.environ.items() if k != "TLON_SERVE_TOKEN"}


class Place:
    kind = ""
    can_prune = True
    batch: float = BATCH

    def __init__(self, to: str, machine: str = ""):
        self.to, self.machine = to, machine

    @property
    def url(self) -> str | None:
        return None

    def prepare(self) -> None:
        """Check a place about to be connected (and make its bucket)."""

    def taken(self, machine: str, ours: str) -> bool:
        """Whether another machine (or an earlier install) already keeps copies under this
        name. `ours` is this install's id, which its indexes carry."""
        return False

    def check(self) -> None:
        """Failed if the place can't be used now."""

    def reach(self) -> None:
        """Failed if copies can't be fetched from the place now."""

    def staging(self, work: Path) -> Path:
        return Path(tempfile.mkdtemp(prefix="stage-", dir=work))

    def clean(self) -> None:
        """Clear what an interrupted backup left half-copied."""

    def upload(self, stage: Path, agent: str, known: dict[str, "Item"] | None = None) -> None:
        raise NotImplementedError

    def listing(self, agent: str, machine: str | None = None) -> dict[str, "Item"] | None:
        """What's there for an agent; None if the place can't say."""
        raise NotImplementedError

    def verified(self, agent: str, path: str, sha256: str) -> bool:
        """Whether a listed copy reads back as it was sent, where that's cheap to ask."""
        return True

    def fetch(self, agent: str, paths: Iterable[str], into: Path,
              machine: str | None = None) -> None:
        """Copy these into the folder `into`, at the same paths. One that isn't there is
        skipped."""
        raise NotImplementedError

    def machines(self, agent: str) -> list[str]:
        """The machines with copies of this agent."""
        return [self.machine]

    def remove(self, agent: str, paths: list[str]) -> None:
        """Delete these dated copies of this machine's."""
        for path in paths:
            if not DATED.fullmatch(path):
                raise ValueError("only tlon's own dated copies are ever deleted")
            self._remove(agent, path)

    def _remove(self, agent: str, path: str) -> None:
        raise NotImplementedError

    def remove_plain(self, agent: str) -> None:
        """Delete this machine's unencrypted copies of the agent (`databases/`, `files/`)."""
        raise NotImplementedError

    def _base(self, agent: str, machine: str | None = None) -> str:
        machine = machine or self.machine
        if not MACHINE.fullmatch(machine) or not MACHINE.fullmatch(agent):
            raise ValueError("a machine or agent name can't be a path")
        return f"{machine}/{agent}"


class Item:
    """A file in a place: its size and, if known, when it was last changed (seconds)."""

    __slots__ = ("size", "mtime")

    def __init__(self, size: int, mtime: float | None = None):
        self.size, self.mtime = size, mtime


def staged(stage: Path) -> list[tuple[str, Path]]:
    """The files under a staged folder, as (path below it, file)."""
    found = []
    for folder, _, names in os.walk(stage):
        for name in names:
            file = Path(folder) / name
            found.append((file.relative_to(stage).as_posix(), file))
    return sorted(found)


# Hugging Face


def hf_command() -> str | None:
    """The `hf` command: on PATH, else where uv puts it (an app may start tlon without your
    shell's PATH)."""
    local = Path.home() / ".local/bin/hf"
    return shutil.which("hf") or (str(local) if os.access(local, os.X_OK) else None)


_HF_ERRORS = (  # the first whose words are in hf's error, ignoring case
    ("missing", ("no such command", "no such option"),
     "this `hf` is too old for buckets; update it with `hf update`"),
    ("network", ("connecterror", "connectionerror", "connection error", "connection refused",
                 "connection reset", "max retries", "timed out", "timeout",
                 "name resolution", "name or service", "nodename nor servname",
                 "network is unreachable", "offline", "502 ", "503 ", "504 ", "500 server",
                 "ssl"),
     "Hugging Face couldn't be reached"),
    ("space", ("storage limit", "quota", "storage space", "out of storage", "payment required",
               "402 ", "507 ", "413 ", "no space left"),
     "there's no space left in your Hugging Face storage"),
    ("auth", ("not logged in", "401", "403", "unauthorized", "forbidden", "invalid token",
              "invalid user token", "expired", "access denied", "permission"),
     "Hugging Face refused the sign-in; sign in again with `hf auth login`, with a token that "
     "can write"),
    ("missing", ("not found", "404"), "the bucket isn't there anymore"),
)


def _hf_failure(text: str) -> Failed:
    low = text.lower()
    for kind, words, message in _HF_ERRORS:
        if any(word in low for word in words):
            return Failed(kind, message)
    return Failed("other", _last_words(text, "the hf command"))


def _last_words(text: str, who: str) -> str:
    """A failed command's last line, without tokens or paths."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return f"{who} failed without saying why"
    line = re.sub(r"\bhf_\w+", "…", lines[-1])
    line = re.sub(r"(?<![\w.~:/])/[^\s'\"]+", "…", line)
    return f"{who} failed: {line[:300]}"


def hf(*args: str, timeout: float = ASK) -> str:
    """Run `hf …` and return what it printed; Failed if it can't."""
    command = hf_command()
    if command is None:
        raise Failed("missing", "the `hf` command isn't on this machine; install it with "
                     f"`{INSTALL}`")
    env = {**_environ(), "NO_COLOR": "1", "HF_HUB_DISABLE_PROGRESS_BARS": "1"}
    try:
        result = subprocess.run([command, *args], capture_output=True, text=True, env=env,
                                errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Failed("network", "Hugging Face took too long to answer") from None
    except OSError as exc:
        raise Failed("other", f"couldn't run `hf`: {exc.strerror}") from None
    if result.returncode:
        raise _hf_failure(result.stderr.strip() or result.stdout)
    return result.stdout


def _json(text: str, empty):
    """hf's JSON. It prints nothing for an empty bucket."""
    if not text.strip():
        return empty
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if not isinstance(found, type(empty)):
        raise Failed("other", "the hf command answered something tlon doesn't understand")
    return found


def hf_user() -> str:
    """Who `hf` is signed in as; Failed if nobody."""
    user = _json(hf("auth", "whoami", "--json"), {}).get("user")
    if not isinstance(user, str) or not user:
        raise Failed("auth", f"hf isn't signed in; run `{LOGIN}`")
    return user


def hf_status() -> dict:
    """GET /backups/hf."""
    found = {"installed": hf_command() is not None, "signed_in": False, "user": None,
             "install": INSTALL, "login": LOGIN}
    if found["installed"]:
        with contextlib.suppress(Failed):
            found["user"] = hf_user()
            found["signed_in"] = True
    return found


class Hf(Place):
    kind = "hf"

    def __init__(self, to: str, machine: str = ""):
        bucket = to.strip().removeprefix(PREFIX).strip("/")
        if bucket and not BUCKET.fullmatch(bucket):
            raise Failed("other", "a bucket is `you/name`, with letters, numbers, `-`, `_` "
                         "and `.`")
        self.bucket = bucket
        super().__init__(PREFIX + bucket, machine)

    @property
    def url(self) -> str:
        return f"https://huggingface.co/buckets/{self.bucket}"

    def prepare(self) -> None:
        user = hf_user()
        if not self.bucket:
            self.bucket = f"{user}/{DEFAULT_BUCKET}"
            self.to = PREFIX + self.bucket
        hf("buckets", "create", self.bucket, "--private", "--exist-ok")
        self.check()

    def check(self) -> None:
        """The bucket is there and says it's private: nothing else counts as private."""
        info = _json(hf("buckets", "info", self.bucket, "--json"), {})
        if info.get("id") != self.bucket or info.get("private") is not True:
            raise Failed("public", "the bucket isn't private, so nothing was sent; make it "
                         f"private with `hf buckets settings {self.bucket} --private`")

    def taken(self, machine: str, ours: str) -> bool:
        entries = self._list(machine, recursive=True)
        if not entries:
            return False
        index = next((p for p in entries
                      if re.fullmatch(rf"{machine}/[a-z0-9-]+/{re.escape(INDEX)}", p)), None)
        if index is None:
            return True
        with tempfile.TemporaryDirectory(prefix="tlon-backup-") as folder:
            file = Path(folder) / INDEX
            hf("buckets", "cp", f"{self.to}/{index}", str(file), "--quiet")
            return _owner(file) != ours

    def upload(self, stage: Path, agent: str, known: dict[str, Item] | None = None) -> None:
        files = staged(stage)
        if not files:
            return
        base = f"{self.to}/{self._base(agent)}"
        self.check()  # before every upload
        if len(files) == 1 and re.fullmatch(r"[\w./-]+", files[0][0], re.ASCII):
            path, file = files[0]
            hf("buckets", "cp", str(file), f"{base}/{path}", "--quiet", timeout=SEND)
            return
        for path, file in files:  # `sync` skips a file of the same size that isn't newer
            there = (known or {}).get(nfc(path))
            if there and there.mtime and there.mtime + 5 > file.stat().st_mtime:
                os.utime(file, (there.mtime + 5, there.mtime + 5))
        hf("buckets", "sync", str(stage), base, "--no-delete", "--quiet", timeout=SEND)

    def _list(self, prefix: str, recursive: bool = False) -> dict[str, dict]:
        where = f"{self.to}/{prefix}" if prefix else self.to
        entries = _json(hf("buckets", "list", where, *(["-R"] if recursive else []), "--json",
                           timeout=ASK * 5), [])
        found = {}
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                found[entry["path"]] = entry
        return found

    def listing(self, agent: str, machine: str | None = None) -> dict[str, Item]:
        base = self._base(agent, machine) + "/"
        found = {}
        for path, entry in self._list(base.rstrip("/"), recursive=True).items():
            if path.startswith(base) and entry.get("type") == "file" \
                    and isinstance(entry.get("size"), int):
                found[nfc(path.removeprefix(base))] = Item(entry["size"],
                                                           _seconds(entry.get("mtime")))
        return found

    def fetch(self, agent: str, paths: Iterable[str], into: Path,
              machine: str | None = None) -> None:
        base = f"{self.to}/{self._base(agent, machine)}"
        paths = list(paths)
        if len(paths) == 1 and re.fullmatch(r"[\w./-]+", paths[0], re.ASCII):
            target = into / paths[0]
            target.parent.mkdir(parents=True, exist_ok=True)
            hf("buckets", "cp", f"{base}/{paths[0]}", str(target), "--quiet", timeout=SEND)
            return
        with tempfile.TemporaryDirectory(prefix="tlon-backup-") as folder:
            rules = []
            if all(p == p.strip() and p.isprintable() for p in paths):
                only = Path(folder) / "only"
                only.write_text("".join(f"+ {_literally(p)}\n" for p in paths) + "- *\n",
                                encoding="utf-8")
                rules = ["--filter-from", str(only)]
            hf("buckets", "sync", base, str(into), "--no-delete", *rules, "--quiet",
               timeout=SEND)

    def machines(self, agent: str) -> list[str]:
        found = []
        for path, entry in self._list("").items():
            if entry.get("type") == "directory" and MACHINE.fullmatch(path.rstrip("/")):
                machine = path.rstrip("/")
                if machine == self.machine or self._list(self._base(agent, machine)):
                    found.append(machine)
        return sorted(set(found) | {self.machine})

    def _remove(self, agent: str, path: str) -> None:
        hf("buckets", "remove", f"{self.to}/{self._base(agent)}/{path}", "--yes", "--quiet")

    def remove_plain(self, agent: str) -> None:
        there = self.listing(agent)
        for part in ("databases", "files"):  # whole folders tlon made, at your request
            if any(path.startswith(f"{part}/") for path in there):
                hf("buckets", "remove", f"{self.to}/{self._base(agent)}/{part}", "--recursive",
                   "--yes", "--quiet", timeout=SEND)


def _literally(path: str) -> str:
    """A path as an hf filter pattern that matches only itself."""
    return re.sub(r"([*?[])", r"[\1]", path)


def _seconds(stamp) -> float | None:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return None


def _owner(index: Path) -> str | None:
    """The install an index was written by."""
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("by") if isinstance(data, dict) else None


# A folder


class Folder(Place):
    kind = "folder"

    def __init__(self, to: str, machine: str = ""):
        path = Path(to).expanduser()
        if not to.strip() or "\x00" in to or not path.is_absolute():
            raise Failed("other", "the folder must be a full path, such as "
                         "/Volumes/Backup/tlon")
        super().__init__(os.path.normpath(path), machine)
        self.root = Path(self.to)

    def prepare(self) -> None:
        if not self.root.is_dir():
            raise Failed("missing", "that folder isn't there; make it first (tlon never "
                         "does, so an unplugged disk is noticed)")
        try:
            with tempfile.TemporaryDirectory(prefix=PARTIAL, dir=self.root):
                pass
        except OSError as exc:
            raise Failed("other", "tlon can't write to that folder "
                         f"({exc.strerror or 'no permission'})") from None

    def begin(self) -> None:
        """Make this machine's folder, once, on connecting: `check` misses it when the disk
        isn't the one that was connected."""
        (self.root / self.machine).mkdir(exist_ok=True, mode=0o700)

    def check(self) -> None:
        if not (self.root / self.machine).is_dir():
            raise Failed("missing", "the backup folder isn't there; is its disk plugged in?")

    reach = check

    def taken(self, machine: str, ours: str) -> bool:
        folder = self.root / machine
        if not folder.exists():
            return False
        owners = {_owner(f) for f in folder.glob(f"*/{INDEX}")}
        return owners != {ours} if owners else any(folder.iterdir())

    def staging(self, work: Path) -> Path:
        """On the same disk, so moving into place is a rename."""
        self.check()
        return Path(tempfile.mkdtemp(prefix=PARTIAL, dir=self.root / self.machine))

    def clean(self) -> None:
        for left in (self.root / self.machine).glob(f"{PARTIAL}*"):
            shutil.rmtree(left, ignore_errors=True)

    def _folder(self, agent: str, machine: str | None = None) -> Path:
        return self.root / self._base(agent, machine)

    def upload(self, stage: Path, agent: str, known: dict[str, Item] | None = None) -> None:
        self.check()
        folder = self._folder(agent)
        for path, file in staged(stage):
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.parent.resolve().is_relative_to(self.root.resolve()):
                raise Failed("other", "a link in the backup folder leads out of it")
            with file.open("rb") as written:
                os.fsync(written.fileno())  # on the disk before it has its name
            os.replace(file, target)

    def listing(self, agent: str, machine: str | None = None) -> dict[str, Item]:
        folder = self._folder(agent, machine)
        found = {}
        for path, file in staged(folder):
            with contextlib.suppress(FileNotFoundError):
                info = file.stat(follow_symlinks=False)
                found[nfc(path)] = Item(info.st_size, info.st_mtime)
        return found

    def verified(self, agent: str, path: str, sha256: str) -> bool:
        with (self._folder(agent) / path).open("rb") as copy:
            return hashlib.file_digest(copy, "sha256").hexdigest() == sha256

    def fetch(self, agent: str, paths: Iterable[str], into: Path,
              machine: str | None = None) -> None:
        folder = self._folder(agent, machine)
        for path in paths:
            target = into / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(FileNotFoundError):
                shutil.copyfile(folder / path, target, follow_symlinks=False)

    def machines(self, agent: str) -> list[str]:
        found = {f.name for f in self.root.iterdir()
                 if MACHINE.fullmatch(f.name) and (f / agent).is_dir()}
        return sorted(found | {self.machine})

    def _remove(self, agent: str, path: str) -> None:
        file = self._folder(agent) / path
        if file.parent.resolve().is_relative_to(self.root.resolve()):
            file.unlink(missing_ok=True)

    def remove_plain(self, agent: str) -> None:
        for part in ("databases", "files"):
            folder = self._folder(agent) / part
            if folder.is_dir() and not folder.is_symlink() \
                    and folder.resolve().is_relative_to(self.root.resolve()):
                shutil.rmtree(folder)


# Your command


class Command(Place):
    kind = "command"
    can_prune = False
    batch = float("inf")  # one run of the command per agent, with everything new

    def __init__(self, command: str, restore: str | None = None, machine: str = ""):
        self.command = self._words(command, "command")
        self.restore = self._words(restore, "restore command") if restore else None
        self._fetched: dict[tuple[str, str], Path] = {}
        super().__init__(command.strip(), machine)

    @staticmethod
    def _words(text: str, what: str) -> list[str]:
        try:
            words = shlex.split(text)
        except ValueError:
            raise Failed("other", f"the {what} has an unclosed quote") from None
        if not words:
            raise Failed("other", f"the {what} is empty")
        if not any("{folder}" in word for word in words[1:]):
            raise Failed("other", f"the {what} needs {{folder}}, where tlon puts the folder "
                         "to copy")
        return words

    def prepare(self) -> None:
        for words in filter(None, (self.command, self.restore)):
            if not shutil.which(os.path.expanduser(words[0])):
                raise Failed("missing", f"`{Path(words[0]).name}` isn't on this machine")

    def _run(self, words: list[str], folder: Path, agent: str, machine: str) -> None:
        # In one pass, so a value that looks like `{agent}` is never filled in again.
        values = {"{folder}": str(folder), "{agent}": agent, "{machine}": machine}
        filled = [re.sub(r"\{(?:folder|agent|machine)\}", lambda m: values[m.group()], word)
                  for word in words]
        filled[0] = os.path.expanduser(filled[0])
        try:
            result = subprocess.run(filled, capture_output=True, text=True, errors="replace",
                                    env=_environ(), stdin=subprocess.DEVNULL, timeout=SEND)
        except subprocess.TimeoutExpired:
            raise Failed("other", "your backup command took over 6 hours, so it was "
                         "stopped") from None
        except OSError as exc:
            raise Failed("missing" if isinstance(exc, FileNotFoundError) else "other",
                         f"couldn't run your backup command: {exc.strerror}") from None
        if result.returncode:
            raise Failed("other", _last_words(result.stderr.strip() or result.stdout,
                                              "your backup command"))

    def reach(self) -> None:
        if self.restore is None:
            raise Manual("tlon can't fetch copies made by your own command; they're where "
                         f"`{self.to}` put them, each under this agent's name (or add a "
                         "command that copies them back)")

    def upload(self, stage: Path, agent: str, known: dict[str, Item] | None = None) -> None:
        self._base(agent)
        self._run(self.command, stage, agent, self.machine)

    def listing(self, agent: str, machine: str | None = None) -> None:
        return None

    def fetch(self, agent: str, paths: Iterable[str], into: Path,
              machine: str | None = None) -> None:
        self._base(agent, machine)
        self.reach()
        key = (machine or self.machine, agent)
        if key not in self._fetched:
            folder = Path(tempfile.mkdtemp(prefix="fetched-", dir=into.parent))
            self._run(self.restore, folder, agent, key[0])
            self._fetched[key] = folder
        for path in paths:
            source, target = self._fetched[key] / path, into / path
            if source.is_file() and not source.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)


def make(kind, to=None, command=None, restore_command=None, machine: str = "") -> Place:
    """A place from its settings, checked by its text alone; Failed if they can't be one."""
    for value in (to, command, restore_command):
        if value is not None and not isinstance(value, str):
            raise Failed("other", "`to`, `command` and `restore_command` must be text")
    if kind == "hf":
        return Hf(to or "", machine)
    if kind == "folder":
        return Folder(to or "", machine)
    if kind == "command":
        return Command(command or "", restore_command, machine)
    raise Failed("other", "`kind` must be hf, folder or command")
