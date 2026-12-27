"""Backups of what git doesn't keep: agents' databases, and the files in their `outputs/` and
`data/` folders. This module holds the settings and makes the copies; `places` is where they
go, `recovery` encrypts them, `restores` brings them back.

**Settings and results** are in `backups.json` in the tlon home (0600, machine-local, not in
git, no secrets): the place, each agent's switch and its last result. `tlon serve` and CLI
processes change it, one at a time (`_update`).

**A run** (`run`) holds one lock for the whole machine (`_running`), so there's one at a time.
For each agent that's on:

1. Its `agent.toml` is loaded. If it doesn't load, tlon can't tell whether the agent is
   private, so nothing is copied.
2. Its databases are copied with SQLite's backup API (`databases.copy_to`) and checked
   (`PRAGMA integrity_check`): a damaged one is an error, and its earlier copies all stay.
3. Files that changed since the index in the place are copied out of its folder, a batch at a
   time. The agent's own files are only ever read, and never linked.
4. Just before each upload, tlon looks again: still connected, still on, still not private.
5. What arrived is listed and checked, the index is written, and only then are dated copies
   older than the `keep` newest days with a good copy deleted.

A private agent's databases and files go into one encrypted archive instead. Without a
recovery key it's left out.

Killed at any point, a run leaves earlier copies as they were: copies have new names, an
index is replaced whole, and deleting comes last.
"""

import base64
import contextlib
import fcntl
import functools
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import (
    AgentError,
    attachments,
    catchup,
    databases,
    manifest,
    paths,
    places,
    recovery,
    registry,
    runs,
    schedule,
    scheduler,
)
from tlon.places import INDEX, Failed, Item, Place, nfc

TIME = "03:00"
SPEC = f"daily {TIME}"
KEEP, KEEP_MAX = 7, 365  # days of dated copies: the default and the most
STALE = timedelta(hours=36)  # with no good copy for longer, an agent's backup is failing
FOLDERS = ("outputs", "data")
SKIPPED = {".git", "node_modules", ".venv", "__pycache__", ".ds_store"}  # compared casefolded
STAMP = "%Y%m%dT%H%M%SZ"
CHUNK = 1024 * 1024
BATCH_FILES = 2000
NETWORK_TRIES, NETWORK_WAIT = 5, 60.0  # a scheduled run just after waking may have no network
LOCK_WAIT = 2.0  # seconds to wait for another run's lock before saying it's busy


class Error(AgentError):
    """A request that can't be done, as the API answers it."""

    def __init__(self, message: str, reason: str = "bad_args", code: int = 400):
        super().__init__(message)
        self.reason, self.code = reason, code


class Busy(Error):
    def __init__(self, message: str = "a backup is running; try again when it ends"):
        super().__init__(message, "busy", 409)


class NoPlace(Error):
    def __init__(self):
        super().__init__("backups aren't set up; run `tlon backup connect`", "off", 409)


class Stopped(Exception):
    """This agent (or every agent) is no longer to be copied: disconnected, turned off or made
    private while the run was going."""


# Settings and results


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(when: datetime | None = None) -> str:
    return (when or _now()).isoformat(timespec="seconds")


def _when(stamp) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None


def read() -> dict:
    """`backups.json`, or its defaults if there's none. One that can't be read is an error: a
    guess could copy an agent you turned off."""
    try:
        data = json.loads(paths.backups_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        raise Error("backups.json can't be read; fix it, or delete it and connect again",
                    "failed", 500) from None
    if not isinstance(data, dict) or not isinstance(data.get("agents", {}), dict):
        raise Error("backups.json isn't what tlon writes; delete it and connect again",
                    "failed", 500)
    keep = data.get("keep")
    return {"place": data.get("place") or None,
            "connection": data.get("connection"),
            "install": data.get("install"),
            "keep": keep if isinstance(keep, int) and 1 <= keep <= KEEP_MAX else KEEP,
            "new_agents": data.get("new_agents") is not False,
            "last_run": data.get("last_run"),
            "agents": {name: entry for name, entry in data.get("agents", {}).items()
                       if isinstance(entry, dict)}}


@contextlib.contextmanager
def _update():
    """Change the settings: yields them, and writes them back whole."""
    from tlon import jobs

    with jobs._locked("backups"):
        data = read()
        yield data
        file = paths.backups_file()
        fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".backups.", suffix=".tmp")  # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(data, out, indent=2, sort_keys=True)
                out.write("\n")
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, file)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def place_of(config: dict) -> Place:
    given = config["place"]
    if not given:
        raise NoPlace()
    return places.make(given.get("kind"), given.get("to"), given.get("command"),
                       given.get("restore_command"), given.get("machine", ""))


def is_private(name: str, folder: Path) -> bool | None:
    """Whether agent.toml says it's private; None if that can't be told."""
    try:
        return manifest.load(folder).private
    except (AgentError, OSError, ValueError):
        pass
    try:
        data = tomllib.loads((folder / "agent.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("private", False) is not False


def _on(entry: dict, private: bool | None, new_agents: bool) -> bool:
    """An agent's switch: yours, or for one made since, the setting for new agents. A private
    one is only ever turned on by you."""
    if isinstance(entry.get("on"), bool):
        return entry["on"]
    return new_agents and private is False


# What an agent has


@dataclass
class Found:
    """What a backup of an agent holds."""

    databases: list[dict] = field(default_factory=list)  # `databases` entries
    files: list[tuple[str, int, int]] = field(default_factory=list)  # path, size, mtime_ns
    linked: int = 0  # files left out because they have other hard links
    linked_databases: int = 0  # databases among them
    bytes: int = 0


def scan(agent) -> Found:
    """The agent's databases (the ones `databases` lists, and any other SQLite file in
    `outputs/` or `data/`) and its other files there, by looking only at names, sizes and
    first bytes. Links, secrets (`.env*`) and rebuildable folders are left out."""
    root = agent.path
    found = Found()
    known = {}
    for entry in databases._entries(agent):
        if entry.get("url"):  # on a server: not something tlon can copy yet
            continue
        with contextlib.suppress(OSError):  # declared, but not there
            info = os.stat(root / entry["path"])
            if stat.S_ISREG(info.st_mode):
                known[(info.st_dev, info.st_ino)] = entry["path"]
                found.databases.append(entry)
                found.bytes += info.st_size
    ids = {entry["id"] for entry in found.databases}
    stores = {entry["path"] for entry in found.databases}
    files = []
    for path, info in _walk(root):
        if (info.st_dev, info.st_ino) in known:
            stores.add(path)
        elif info.st_nlink != 1:
            found.linked += 1
            found.linked_databases += _is_database(str(root / path), info.st_ino,
                                                   info.st_mtime_ns, info.st_size)
        elif info.st_size >= 100 and _is_database(str(root / path), info.st_ino,
                                                  info.st_mtime_ns, info.st_size):
            stem = Path(path).stem
            digest = hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()
            id_ = next(i for n in range(6, 65)
                       if (i := f"{databases.slug(stem)[:80]}-{digest[:n]}") not in ids)
            ids.add(id_)
            stores.add(path)
            found.databases.append({"id": id_, "title": stem, "description": "", "path": path,
                                    "origin": "found"})
            found.bytes += info.st_size
        else:
            files.append((path, info.st_size, info.st_mtime_ns))
    for path, size, mtime in files:
        side = next((s for s in databases.SIDE_FILES if path.endswith(s)), None)
        if side and path.removesuffix(side) in stores:
            continue  # SQLite's own; what's in it is in the database's copy
        found.files.append((path, size, mtime))
        found.bytes += size
    return found


def _walk(root: Path):
    """Regular files under the agent's `outputs/` and `data/`, as (path, stat); links are
    never followed."""
    waiting = list(FOLDERS)
    while waiting:
        folder = waiting.pop()
        try:
            if stat.S_ISLNK(os.lstat(root / folder).st_mode):
                continue
            with os.scandir(root / folder) as listing:
                entries = sorted(listing, key=lambda e: e.name)
        except OSError:  # none, or gone since
            continue
        for entry in entries:
            low = entry.name.casefold()
            if low in SKIPPED or low.startswith(".env"):
                continue
            with contextlib.suppress(OSError):
                if entry.is_dir(follow_symlinks=False):
                    waiting.append(f"{folder}/{entry.name}")
                elif entry.is_file(follow_symlinks=False):
                    yield f"{folder}/{entry.name}", entry.stat(follow_symlinks=False)


@functools.lru_cache(maxsize=50_000)
def _is_database(path: str, ino: int, mtime_ns: int, size: int) -> bool:
    """Whether a file starts as SQLite's do; asked once per version of the file."""
    try:
        fd = os.open(path, attachments.OPEN_FLAGS | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        return os.pread(fd, 16, 0) == databases.HEADER
    finally:
        os.close(fd)


class Unread(Exception):
    """One of the agent's files can't be read (its permissions)."""


def snapshot(root: Path, path: str, target: Path) -> str | None:
    """Copy one of the agent's files to the new file `target`; its sha256. None if it's gone,
    or is no longer a plain file of the agent's (`/raw`'s rules, and no links at all)."""
    try:
        fd, real, real_root = attachments.open_inside(
            root, path, attachments.OPEN_FLAGS | os.O_NOFOLLOW)
    except (attachments.Outside, FileNotFoundError):
        return None
    except OSError as exc:
        if exc.errno in attachments.MISSING:  # a link now, or gone
            return None
        raise Unread from None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or real != real_root / path:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with target.open("xb") as out:
            while chunk := source.read(CHUNK):
                digest.update(chunk)
                out.write(chunk)
    return digest.hexdigest()


def inspect(file: Path) -> int:
    """How many tables a copied database has, after SQLite's own check of the whole file;
    databases.Unreadable if it's damaged."""
    conn = None
    try:
        conn = sqlite3.connect(f"{file.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check(1)").fetchone()
        except sqlite3.OperationalError as exc:
            # A collation or a module of the program that uses it, which SQLite here lacks:
            # the check can't run, so read every table instead.
            if not str(exc).startswith("no such "):
                raise
            result = _readable(conn)
        if not result or result[0] != "ok":
            raise databases.Unreadable("is damaged")
        return len(databases._schema(conn))
    except sqlite3.Error:
        raise databases.Unreadable("is damaged") from None
    finally:
        if conn is not None:
            conn.close()


def _readable(conn: sqlite3.Connection) -> tuple[str]:
    for name, kind in databases._schema(conn).items():
        if kind == "table":
            try:
                for _ in conn.execute(f"SELECT * FROM {databases._quote(name)}"):
                    pass
            except sqlite3.OperationalError as exc:
                if not str(exc).startswith("no such "):
                    raise
    return ("ok",)


def sha256(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


# One run at a time


def _progress_file() -> Path:
    return paths.backups_work() / "running.json"


def progress() -> tuple[str, dict]:
    """(`running`, `interrupted` or `idle`, what the run wrote): `interrupted` if the process
    that wrote it is gone."""
    try:
        data = json.loads(_progress_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "idle", {}
    if not isinstance(data, dict):
        return "idle", {}
    alive = isinstance(data.get("pid"), int) and runs.alive(data["pid"], data.get("pid_start"))
    return ("running" if alive else "interrupted"), data


def _note(**fields) -> None:
    file = _progress_file()
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(fields), encoding="utf-8")
    os.replace(tmp, file)


@contextlib.contextmanager
def running():
    """Hold the machine's backup lock; Busy if a backup, or a change to its place, has it. It
    goes with the process, however that ends."""
    lock = paths.cache_dir() / "backup.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        end = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise Busy() from None
                time.sleep(0.05)
        yield


@contextlib.contextmanager
def workspace(prefix: str = "work-"):
    """A private folder for copies on their way, gone after; also clears what killed processes
    left. Folders are named `<what>-<pid>-<random>`."""
    base = paths.backups_work()
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    for left in base.glob("*-*-*"):
        pid = left.name.split("-")[1]
        if pid.isdigit() and not runs.alive(int(pid)):
            shutil.rmtree(left, ignore_errors=True)
    folder = Path(tempfile.mkdtemp(prefix=f"{prefix}{os.getpid()}-", dir=base))  # 0700
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def run(names: list[str] | None = None, scheduled: bool = False,
        say: Callable[[str], None] = lambda line: None) -> dict[str, dict | None]:
    """Back up these agents, or every one that's on: each one's error, or None. `say` gets a
    line per agent (never a file's name, or anything of a private agent's)."""
    with running():
        config = read()
        if scheduled and not config["place"]:
            return {}  # disconnected, but its schedule couldn't be removed
        place = place_of(config)
        if scheduled:
            due = catchup.check_backup(SPEC, _when(config["last_run"]))
            if due.message:
                say(due.message)
            if not due.run:
                return {}
        chosen = _choose(names)
        with workspace() as work:
            pid = {"pid": os.getpid(), "pid_start": runs.process_start(os.getpid()),
                   "since": _iso()}
            _note(**pid, agents=chosen, agent=None)
            results: dict[str, dict | None] = {}
            blocked = _reach(place, scheduled, say)
            tried = set()
            while name := next((n for n in chosen + _asked() if n not in tried), None):
                tried.add(name)
                _note(**pid, agents=[name, *(n for n in chosen if n not in tried)], agent=name)
                started = _iso()
                try:
                    if blocked:
                        raise blocked
                    results[name] = _one(place, config["connection"], name, work, started, say)
                except Stopped:
                    continue
                except Failed as exc:
                    results[name] = _failed(config["connection"], name, started, exc.kind,
                                            str(exc), say)
                    if exc.kind in ("auth", "public", "missing"):
                        blocked = exc  # it would only fail the same way for the others
            _progress_file().unlink(missing_ok=True)
        if names is None:
            with _update() as data:
                data["last_run"] = pid["since"]
        return results


def _asked() -> list[str]:
    """Agents turned on that haven't had their first backup, maybe since this run started."""
    return [name for name, entry in sorted(read()["agents"].items())
            if entry.get("on") and entry.get("asked")]


def _choose(names: list[str] | None) -> list[str]:
    """The agents to copy now, their switches written down: an agent made since the last run
    stays on (or off) whatever the setting for new agents becomes."""
    known = registry.load()
    with _update() as data:
        chosen = _pin(data, known)
    if names is None:
        return chosen
    for name in names:
        if name not in known:
            raise Error(f"unknown agent {name!r}", "unknown_agent", 404)
        if name not in chosen:
            raise Error(f"{name}'s backup is off; turn it on first", "off", 409)
    return [name for name in chosen if name in names]


def _pin(data: dict, known: dict[str, Path]) -> list[str]:
    chosen = []
    for name, folder in sorted(known.items()):
        entry = data["agents"].setdefault(name, {})
        private = is_private(name, folder)
        if not isinstance(entry.get("on"), bool):
            if private is None:
                continue  # its agent.toml doesn't load: decide once it does
            entry["on"] = _on(entry, private, data["new_agents"])
            entry["on_since"] = _iso()
        if private is not None:
            entry["private"] = private
        if entry["on"]:
            chosen.append(name)
    return chosen


def _reach(place: Place, patient: bool, say) -> Failed | None:
    """Check the place, waiting for the network a while if nobody is watching."""
    for attempt in range(NETWORK_TRIES if patient else 1):
        if attempt:
            say(f"backup: no network yet; trying again in {NETWORK_WAIT:g}s")
            time.sleep(NETWORK_WAIT)
        try:
            place.check()
            place.clean()
            return None
        except Failed as exc:
            failed = exc
        except OSError as exc:
            failed = places.of_os(exc, "in the backup folder")
        if failed.kind != "network":
            break
    return failed


def _failed(connection, name: str, started: str, kind: str, message: str, say) -> dict:
    error = {"kind": kind, "message": message, "since": started}
    with _update() as data:
        entry = data["agents"].get(name)
        if data["connection"] == connection and entry is not None:
            if isinstance(entry.get("error"), dict) and entry["error"].get("since"):
                error["since"] = entry["error"]["since"]
            entry.update(last_try=started, error=error, asked=False)
    say(f"{name}: not backed up: {message}")
    return error


def _one(place: Place, connection, name: str, work: Path, started: str, say) -> dict | None:
    """Back up one agent and record how it went."""
    if read()["connection"] != connection:
        raise Stopped
    try:
        agent = registry.get(name)
    except AgentError:
        raise Failed("other", "its agent.toml has a problem, so tlon can't tell whether it's "
                     "private") from None
    key = None
    if agent.private:
        try:
            key = recovery.get()
        except AgentError as exc:
            raise Failed("other", str(exc)) from None
        if key is None:
            with _update() as data:
                data["agents"].setdefault(name, {})["asked"] = False
            say(f"{name}: private, and there's no recovery key yet, so it was left out")
            return None

    def still() -> None:
        data = read()
        if data["connection"] != connection or not data["agents"].get(name, {}).get("on"):
            raise Stopped
        if not agent.private and is_private(name, agent.path) is not False:
            raise Stopped

    folder = Path(tempfile.mkdtemp(prefix="agent-", dir=work))
    try:
        result = _Copy(place, agent, key, folder, still, read()).make()
    except OSError as exc:
        raise places.of_os(exc, "while copying") from None
    except (Failed, Stopped):
        raise
    except AgentError as exc:
        raise Failed("other", str(exc)) from None
    except Exception as exc:  # a bug: it mustn't stop the other agents, or say what it saw
        raise Failed("other", f"tlon failed: {type(exc).__name__}") from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    with _update() as data:
        entry = data["agents"].get(name)
        if data["connection"] == connection and entry is not None:
            entry.update(last_try=started, last_ok=_iso(), error=None, asked=False,
                         encrypted=agent.private, plain=result["plain"])
    say(f"{name}: backed up {result['said']}")
    return None


# One agent's copy


def empty_index(agent: str, machine: str) -> dict:
    return {"tlon_backup": 1, "machine": machine, "agent": agent, "by": None, "updated": None,
            "databases": {}, "files": None, "private": []}


def clean_index(data, agent: str, machine: str) -> dict:
    """An index as read from a place, with only the parts that are what tlon writes."""
    index = empty_index(agent, machine)
    if not isinstance(data, dict):
        return index
    index["by"] = data.get("by")
    for id_, spec in (data.get("databases") or {}).items() \
            if isinstance(data.get("databases"), dict) else ():
        if databases.NAME.match(id_) and isinstance(spec, dict) \
                and isinstance(spec.get("copies"), list):
            copies = [c for c in spec["copies"] if _good_copy(c)]
            index["databases"][id_] = {"title": str(spec.get("title") or id_), "copies": copies}
    files = data.get("files")
    if isinstance(files, dict) and isinstance(files.get("entries"), dict):
        entries = {p: e for p, e in files["entries"].items()
                   if isinstance(e, list) and len(e) == 3 and isinstance(e[0], int)
                   and isinstance(e[1], int) and isinstance(e[2], str)}
        index["files"] = {"at": files.get("at"), "entries": entries}
    index["private"] = [c for c in data.get("private") or [] if _good_copy(c)] \
        if isinstance(data.get("private"), list) else []
    return index


def _good_copy(copy) -> bool:
    return isinstance(copy, dict) and isinstance(copy.get("sha256"), str) \
        and isinstance(copy.get("size"), int) and when_of(copy.get("id")) is not None


def when_of(stamp) -> datetime | None:
    try:
        return datetime.strptime(stamp, STAMP).replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def database_path(id_: str, stamp: str) -> str:
    return f"databases/{id_}/{stamp}.sqlite3"


def private_path(stamp: str) -> str:
    return f"private/{stamp}.tlonbackup"


def expired(names: list[str], good: set[str], keep: int) -> list[str]:
    """Of the copies there (their stamps), the ones to delete: those with at least `keep`
    newer days that each have a good copy. So the newest good one always stays, a gap in the
    backups deletes nothing, and a copy the index doesn't know never pushes a good one out."""
    days = sorted({stamp[:8] for stamp in good & set(names)}, reverse=True)
    if len(days) < keep:
        return []
    return sorted(stamp for stamp in names if stamp[:8] < days[keep - 1])


def read_index(place: Place, agent: str, listing: dict[str, Item] | None, work: Path,
               machine: str | None = None) -> dict:
    """The index in the place, or an empty one. A place that can't list has its own machine's
    index here (`local_index`)."""
    owner = machine or place.machine
    if listing is None and owner == place.machine:
        try:
            data = json.loads(local_index(agent).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        return clean_index(data, agent, owner)
    if listing is not None and INDEX not in listing:
        return empty_index(agent, owner)
    return fetch_index(place, agent, owner, work)


def fetch_index(place: Place, agent: str, machine: str, work: Path) -> dict:
    folder = Path(tempfile.mkdtemp(prefix="index-", dir=work))
    place.fetch(agent, [INDEX], folder, machine)
    try:
        data = json.loads((folder / INDEX).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    return clean_index(data, agent, machine)


def local_index(agent: str) -> Path:
    return paths.backups_work() / "index" / f"{agent}.json"


class _Copy:
    """One agent's backup, from its folder to the place."""

    def __init__(self, place: Place, agent, key: str | None, work: Path,
                 still: Callable[[], None], config: dict):
        self.place, self.agent, self.key, self.work = place, agent, key, work
        self.still, self.keep, self.install = still, config["keep"], config["install"]
        self.listing = place.listing(agent.name)
        self.index = read_index(place, agent.name, self.listing, work)
        self.stage: Path | None = None
        self.staged_bytes = self.staged_files = 0
        self.sent: dict[str, tuple[int, str]] = {}  # path: size, sha256
        self.unread = 0  # files that couldn't be read
        self.stamp = self._new_stamp()

    def _new_stamp(self) -> str:
        """Now, or just after the newest copy if the clock went back: names never repeat."""
        stamps = [c["id"] for spec in self.index["databases"].values() for c in spec["copies"]]
        stamps += [c["id"] for c in self.index["private"]]
        stamps += [Path(p).name.split(".")[0] for p in self.listing or {}
                   if places.DATED.fullmatch(p)]
        now = _now().strftime(STAMP)
        newest = max((s for s in stamps if when_of(s)), default="")
        return now if now > newest else \
            (when_of(newest) + timedelta(seconds=1)).strftime(STAMP)

    def make(self) -> dict:
        found = scan(self.agent)
        try:
            said = self._private(found) if self.key else self._plain(found)
        finally:
            if self.stage is not None:
                shutil.rmtree(self.stage, ignore_errors=True)
        files = self.index["files"]
        plain = sum(len(s["copies"]) for s in self.index["databases"].values()) \
            + (len(files["entries"]) if files else 0)
        if self.unread:
            raise Failed("other", f"{count(self.unread, 'file')} couldn't be read (check "
                         "permissions); the rest is backed up")
        if found.linked_databases:
            raise Failed("other", f"{count(found.linked_databases, 'database')} with other "
                         "hard links can't be copied safely; the rest is backed up")
        if found.linked:
            said += f"; {count(found.linked, 'file')} with other hard links left out"
        return {"said": said, "plain": plain}

    # Staging and sending

    def _target(self, path: str) -> Path:
        if self.stage is None:
            self.stage = self.place.staging(self.work)
        target = self.stage / path
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _staged(self, path: str, digest: str) -> None:
        """Count a file put at `_target(path)`; send the batch once it's big enough."""
        size = (self.stage / path).stat().st_size
        self.sent[path] = (size, digest)
        self.staged_bytes += size
        self.staged_files += 1
        if self.staged_bytes >= self.place.batch or (
                self.staged_files >= BATCH_FILES and self.place.batch != float("inf")):
            self._send()

    def _send(self) -> None:
        if self.stage is None or not self.staged_files:
            return
        self.still()
        self.place.upload(self.stage, self.agent.name, self.listing)
        shutil.rmtree(self.stage, ignore_errors=True)
        self.stage, self.staged_bytes, self.staged_files = None, 0, 0

    def _arrived(self) -> set[str]:
        """The sent paths that are in the place, whole."""
        if not self.sent:
            return set()
        after = self.place.listing(self.agent.name)
        if after is None:  # the command said it worked: that's all there is to go by
            return set(self.sent)
        self.listing = after
        return {path for path, (size, digest) in self.sent.items()
                if (item := after.get(nfc(path))) and item.size == size
                and (not places.DATED.fullmatch(path)
                     or self.place.verified(self.agent.name, path, digest))}

    def _write_index(self, now: str) -> None:
        self.index.update(machine=self.place.machine, agent=self.agent.name, by=self.install,
                          updated=now)
        text = json.dumps(self.index, ensure_ascii=False, sort_keys=True)
        self._target(INDEX).write_text(text, encoding="utf-8")
        self.staged_files += 1

    # An agent that isn't private

    def _plain(self, found: Found) -> str:
        now = _iso()
        failure: Exception | None = None
        copies: dict[str, dict] = {}
        broken: list[str] = []
        changed: dict[str, list] = {}
        try:
            for entry in found.databases:
                try:
                    copies[entry["id"]] = self._database(entry)
                except databases.Missing:
                    continue  # gone since the scan
                except databases.Error as exc:
                    broken.append(self._broken(entry, exc))
            if self.place.can_prune:
                self._send()  # databases first: trouble with a file can't hold them back
            changed = self._files(found)
            if not self.place.can_prune:  # one run of the command, with the index in it
                self._remember(copies, changed, set(self.sent), now)
                if self.sent:
                    self._write_index(now)
            self._send()
        except (Failed, OSError) as exc:
            failure = exc
        if (self.sent or self.index["files"]) and not (failure and not self.place.can_prune):
            try:
                self._settle(copies, changed, now, failure)
            except (Failed, OSError):
                if failure is None:
                    raise
        if failure:
            raise failure
        if broken:
            raise Failed("other", "; ".join(broken))
        new = len(changed)
        return f"{count(len(copies), 'database')} and {count(len(found.files), 'file')} " \
               f"({new or 'none'} new or changed)"

    def _broken(self, entry: dict, exc: Exception) -> str:
        words = str(exc)
        if words == "is damaged":
            return f"the database {entry['id']} is damaged; its earlier copies are kept"
        return f"the database {entry['id']} couldn't be copied ({words})"

    def _database(self, entry: dict) -> dict:
        """Copy a database here, check it, and stage it."""
        copy = self.work / "copy.sqlite3"
        databases.copy_to(self.agent, entry, copy)
        tables = inspect(copy)
        digest, size = sha256(copy), copy.stat().st_size
        path = database_path(entry["id"], self.stamp)
        shutil.move(copy, self._target(path))
        self._staged(path, digest)
        return {"id": self.stamp, "size": size, "tables": tables, "sha256": digest,
                "path": entry["path"], "title": entry["title"]}

    def _files(self, found: Found) -> dict[str, list]:
        """Stage the files that aren't in the place as they are here now."""
        known = (self.index["files"] or {}).get("entries", {})
        changed = {}
        for path, size, mtime in found.files:
            before = known.get(path)
            there = None if self.listing is None else self.listing.get(nfc(f"files/{path}"))
            if before and before[:2] == [size, mtime] \
                    and (self.listing is None or (there and there.size == size)):
                continue
            if not _utf8(path):
                self.unread += 1
                continue
            try:
                digest = snapshot(self.agent.path, path, self._target(f"files/{path}"))
            except Unread:
                self.unread += 1
                continue
            if digest is None:
                continue
            size = (self.stage / "files" / path).stat().st_size
            changed[path] = [size, mtime, digest]
            self._staged(f"files/{path}", digest)
        return changed

    def _remember(self, copies: dict, changed: dict, arrived: set[str], now: str) -> None:
        """Put what arrived in the index, and drop what's gone from the place."""
        stores = self.index["databases"]
        for id_, copy in copies.items():
            if database_path(id_, self.stamp) in arrived:
                spec = stores.setdefault(id_, {"title": "", "copies": []})
                spec["title"] = copy["title"]
                spec["copies"].append({k: v for k, v in copy.items() if k != "title"})
        files = self.index["files"] or {"at": None, "entries": {}}
        files["entries"].update({p: e for p, e in changed.items() if f"files/{p}" in arrived})
        files["at"] = now
        if files["entries"]:
            self.index["files"] = files
        if self.listing is not None:
            for id_, spec in stores.items():
                spec["copies"] = [c for c in spec["copies"]
                                  if database_path(id_, c["id"]) in self.listing]
            files["entries"] = {p: e for p, e in files["entries"].items()
                                if nfc(f"files/{p}") in self.listing}
        self.index["databases"] = {i: spec for i, spec in stores.items() if spec["copies"]}

    def _settle(self, copies: dict, changed: dict, now: str, failure) -> None:
        """After sending: check what arrived, write the index, then prune."""
        if not self.place.can_prune:
            self._keep_local()
            return
        arrived = self._arrived()
        self._remember(copies, changed, arrived, now)
        old = []
        for id_ in copies:
            if database_path(id_, self.stamp) not in arrived:
                continue
            spec = self.index["databases"][id_]
            there = [m[1] for p in self.listing
                     if (m := re.fullmatch(rf"databases/{re.escape(id_)}/(\w+)\.sqlite3", p))
                     and when_of(m[1])]
            gone = set(expired(there, {c["id"] for c in spec["copies"]}, self.keep))
            spec["copies"] = [c for c in spec["copies"] if c["id"] not in gone]
            old += [database_path(id_, stamp) for stamp in sorted(gone)]
        self._write_index(now)
        self._send()
        if failure is None and arrived != set(self.sent):
            raise Failed("other", "some copies didn't arrive whole; the next backup sends "
                         "them again")
        self._prune(old)

    def _prune(self, old: list[str]) -> None:
        if old:
            with contextlib.suppress(Failed, OSError):  # the next run deletes them
                self.place.remove(self.agent.name, old)

    def _keep_local(self) -> None:
        file = local_index(self.agent.name)
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.index, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, file)

    # A private agent

    def _private(self, found: Found) -> str:
        """Everything in one encrypted archive: `manifest.json`, `databases/<id>.sqlite3` and
        `files/…`. Nothing is sent, or left in the place, that isn't encrypted."""
        now = _iso()
        stores, copies = [], []
        for entry in found.databases:
            copy = self.work / f"{entry['id']}.sqlite3"
            try:
                databases.copy_to(self.agent, entry, copy)
                tables = inspect(copy)
            except databases.Missing:
                continue
            except databases.Error:
                # Which one is the agent's business: the error only counts.
                raise Failed("other", "one of its databases is damaged or can't be read; its "
                             "earlier copies are kept") from None
            stores.append({"id": entry["id"], "title": entry["title"], "path": entry["path"],
                           "size": copy.stat().st_size, "tables": tables,
                           "sha256": sha256(copy)})
            copies.append(copy)
        details = {"databases": stores,
                   "files": {"count": len(found.files),
                             "bytes": sum(size for _, size, _ in found.files)}}
        path = private_path(self.stamp)
        target = self._target(path)
        with target.open("xb") as out:
            with recovery.sealing(self.key, out) as stream, \
                    gzip.GzipFile("", "wb", 6, stream, mtime=0) as packed, \
                    tarfile.open(fileobj=packed, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                self._pack(tar, found, copies, details)
            out.flush()
            os.fsync(out.fileno())
        digest = sha256(target)
        copy = {"id": self.stamp, "size": target.stat().st_size, "sha256": digest,
                "details": _sealed(self.key, details)}
        self.index["private"].append(copy)
        self.sent[path] = (copy["size"], digest)
        self.staged_files += 1
        if not self.place.can_prune:
            self._write_index(now)
            self._send()
            self._keep_local()
            return _said(copy, found)
        self._send()
        if path not in self._arrived():
            raise Failed("other", "the copy didn't arrive whole; the next backup sends it again")
        there = [m[1] for p in self.listing
                 if (m := re.fullmatch(r"private/(\w+)\.tlonbackup", p)) and when_of(m[1])]
        good = {c["id"] for c in self.index["private"]} & set(there)
        gone = set(expired(there, good, self.keep))
        self.index["private"] = [c for c in self.index["private"]
                                 if c["id"] in good and c["id"] not in gone]
        self._write_index(now)
        self._send()
        self._prune([private_path(stamp) for stamp in sorted(gone)])
        return _said(copy, found)

    def _pack(self, tar: tarfile.TarFile, found: Found, copies: list[Path],
              details: dict) -> None:
        manifest = self.work / "manifest.json"
        manifest.write_text(json.dumps(details), encoding="utf-8")
        _add(tar, manifest, "manifest.json")
        for copy in copies:
            _add(tar, copy, f"databases/{copy.name}")
            copy.unlink()
        one = self.work / "file"
        for path, _, mtime in found.files:  # each copied first: it may change while it's read
            try:
                if snapshot(self.agent.path, path, one) is not None:
                    _add(tar, one, f"files/{path}", mtime / 1e9)
            except Unread:
                self.unread += 1
            one.unlink(missing_ok=True)


def _add(tar: tarfile.TarFile, file: Path, name: str, mtime: float = 0) -> None:
    info = tarfile.TarInfo(name)  # no owner or user names
    info.size, info.mtime, info.mode = file.stat().st_size, mtime, 0o600
    with file.open("rb") as source:
        tar.addfile(info, source)


def _sealed(key: str, details: dict) -> str:
    return base64.b64encode(recovery.seal(key, json.dumps(details).encode())).decode()


def _said(copy: dict, found: Found) -> str:
    return f"{count(len(found.databases), 'database')} and " \
           f"{count(len(found.files), 'file')}, encrypted ({size_text(copy['size'])})"


def count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


def size_text(n: int) -> str:
    for unit in ("bytes", "KB", "MB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit == "bytes" or n >= 10 else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} GB"


def _utf8(path: str) -> bool:
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


# Connecting and changing settings


def machine_name() -> str:
    """This machine's name as a folder: its hostname, in lowercase letters, digits and `-`."""
    host = socket.gethostname().split(".")[0].lower()
    return re.sub(r"[^a-z0-9]+", "-", host).strip("-")[:60] or "machine"


def _free_name(place: Place, install: str) -> str:
    """The machine's folder in the place: another machine's of the same name isn't touched."""
    base = machine_name()
    for n in range(1, 100):
        name = base if n == 1 else f"{base}-{n}"
        if not place.taken(name, install):
            return name
    raise Failed("other", "too many machines with this name back up there")


FIELDS = {"place", "agents", "keep", "new_agents"}
PLACE_FIELDS = {"kind", "to", "command", "restore_command"}


def configure(body: dict) -> str | None:
    """PUT /backups, and the CLI's `connect`, `on` and `off`; a warning, or None. The place is
    checked, and its bucket made, before anything is saved. Only agents sent as true, or
    already on, are on after; those turned on wait for their first backup (`asked`), which the
    caller starts (`start_asked`)."""
    _check_body(body)
    known = registry.load()
    wanted = body.get("agents", {})
    for name, on in wanted.items():
        if name not in known:
            raise Error(f"unknown agent {name!r}", "unknown_agent", 404)
        if on:
            private = is_private(name, known[name])
            if private is None:
                raise Error(f"{name}'s agent.toml has a problem; fix it first")
            if private and recovery.get() is None:
                raise Error(f"{name} is private: its backup needs a recovery key first; "
                            "`tlon backup key` makes one", "key",
                            409)
    if body.get("place") is None:
        _save(body, known, None)
        return None
    with running():  # never in the middle of a run
        current = read()
        given = body["place"]
        place = places.make(given.get("kind"), given.get("to"), given.get("command"),
                            given.get("restore_command"))
        _outside_agents(place, known)
        place.prepare()
        install = current["install"] or uuid.uuid4().hex
        old = current["place"]
        if old and (old["kind"], old["to"]) == (place.kind, place.to):
            place.machine = old["machine"]
        else:
            place.machine = _free_name(place, install)
        if isinstance(place, places.Folder):
            try:
                place.begin()
            except OSError as exc:
                raise places.of_os(exc, "in that folder") from None
        saved = {"kind": place.kind, "to": place.to, "machine": place.machine,
                 "url": place.url,
                 "command": given.get("command") if place.kind == "command" else None,
                 "restore_command": (given.get("restore_command") or None)
                 if place.kind == "command" else None}
        _save({**body, "place": saved}, known, install)
    warning = None
    try:
        # Loading it starts it at once; times before now must not count (`catchup`).
        catchup.mark_backup(SPEC)
        scheduler.install_backup(SPEC)
    except (AgentError, OSError) as exc:
        warning = f"backups won't run by themselves every day: {exc}"
    return warning


def _check_body(body: dict) -> None:
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise Error(f"unknown field `{unknown[0]}`; send place, agents, keep or new_agents")
    given = body.get("place")
    if given is not None and (not isinstance(given, dict) or set(given) - PLACE_FIELDS):
        raise Error("`place` has `kind`, `to`, `command` and `restore_command`")
    agents = body.get("agents", {})
    if not isinstance(agents, dict) or not all(isinstance(v, bool) for v in agents.values()):
        raise Error("`agents` must map agents' names to true or false")
    keep = body.get("keep", KEEP)
    if isinstance(keep, bool) or not isinstance(keep, int) or not 1 <= keep <= KEEP_MAX:
        raise Error(f"`keep` must be a whole number of days, from 1 to {KEEP_MAX}")
    if not isinstance(body.get("new_agents", True), bool):
        raise Error("`new_agents` must be true or false")


def _outside_agents(place: Place, known: dict[str, Path]) -> None:
    """A backup folder can't be in an agent's folder (it would back itself up) or in the tlon
    home (it would go into git, and be lost with the Mac)."""
    if not isinstance(place, places.Folder):
        return
    real = Path(os.path.realpath(place.root))
    for folder in [paths.home(), *known.values()]:
        for parent in (real, *real.parents):
            with contextlib.suppress(OSError):
                if parent.samefile(folder):
                    raise Error("the backup folder can't be inside your tlon home or an "
                                "agent's folder")


def _save(body: dict, known: dict[str, Path], install: str | None) -> None:
    now = _iso()
    with _update() as data:
        place = body.get("place")
        if place is not None:
            old = data["place"]
            moved = not old or any(old.get(k) != place[k] for k in ("kind", "to", "machine"))
            data.update(place=place, install=install)
            if moved:
                data.update(connection=uuid.uuid4().hex, last_run=None)
                shutil.rmtree(paths.backups_work() / "index", ignore_errors=True)
                for entry in data["agents"].values():  # results of another place
                    for key in ("last_ok", "last_try", "error", "encrypted", "plain", "asked"):
                        entry.pop(key, None)
        if data["place"]:
            # Everything known now is decided now: never an agent this request didn't name.
            for name, folder in known.items():
                entry = data["agents"].setdefault(name, {})
                if not isinstance(entry.get("on"), bool):
                    private = is_private(name, folder)
                    entry["on"] = place is None and old_on(entry, private, data)
                    entry["on_since"] = now
        for name, on in body.get("agents", {}).items():
            entry = data["agents"].setdefault(name, {})
            if entry.get("on") is not on:
                entry.update(on=on, on_since=now, error=None, asked=on)
            elif place is not None and on:
                entry.update(on_since=now, asked=True)
        data["keep"] = body.get("keep", data["keep"])
        data["new_agents"] = body.get("new_agents", data["new_agents"])


def old_on(entry: dict, private: bool | None, data: dict) -> bool:
    """What an agent made since the last run was until now, before the setting changes."""
    return _on(entry, private, data["new_agents"])


def disconnect() -> None:
    """Stop backing up. Copies stay where they are; a run that's going stops at its next
    step."""
    with _update() as data:
        data.update(place=None, connection=None, last_run=None)
        data["agents"] = {}
    shutil.rmtree(paths.backups_work() / "index", ignore_errors=True)
    if progress()[0] == "interrupted":
        _progress_file().unlink(missing_ok=True)
    scheduler.remove_backup()


def delete_plain(name: str) -> None:
    """Delete this machine's unencrypted copies of a private agent, at your request."""
    known = registry.load()
    if name not in known:
        raise Error(f"unknown agent {name!r}", "unknown_agent", 404)
    if is_private(name, known[name]) is not True:
        raise Error(f"{name} isn't private: these are its only copies", "not_private", 409)
    with running():
        config = read()
        place = place_of(config)
        if not place.can_prune:
            raise Error("your own command made those copies; delete them where it put them",
                        "manual", 409)
        try:
            place.check()
            place.remove_plain(name)
            with workspace() as work:
                index = read_index(place, name, place.listing(name), work)
                index.update(databases={}, files=None, by=config["install"], updated=_iso())
                stage = place.staging(work)
                try:
                    (stage / INDEX).write_text(json.dumps(index), encoding="utf-8")
                    place.upload(stage, name)
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
        except OSError as exc:
            raise places.of_os(exc, "in the backup folder") from None
        with _update() as data:
            data["agents"].setdefault(name, {})["plain"] = 0


# What apps and `tlon status` show


def overview() -> dict:
    """GET /backups: from this machine alone, never asking the place."""
    data = read()
    doing, seen = progress()
    has_key = recovery.exists()
    connected = data["place"] is not None
    agents = []
    for name, folder in sorted(registry.load().items()):
        entry = data["agents"].get(name, {})
        private = is_private(name, folder)
        if private is None:
            private = entry.get("private") is True
        on = _on(entry, private, data["new_agents"]) if connected else not private
        if connected and private and not has_key:
            on = False  # left out until there's a key
        item = {"name": name, "title": name, "on": on, "private": private, "databases": 0,
                "files": 0, "bytes": 0, "encrypted": entry.get("encrypted") is True,
                "plain_copies": int(entry.get("plain") or 0) if private else 0,
                "last_ok": entry.get("last_ok"), "last_try": entry.get("last_try"),
                "error": entry["error"] if on and isinstance(entry.get("error"), dict)
                else None,
                "running": connected and doing == "running" and seen.get("agent") == name}
        try:
            agent = registry.get(name)
            found = scan(agent)
            item.update(title=agent.title, databases=len(found.databases),
                        files=len(found.files), bytes=found.bytes)
        except AgentError:
            pass
        if on and connected and item["error"] is None and doing == "interrupted" \
                and name in (seen.get("agents") or []):
            item["error"] = {"kind": "other", "since": seen.get("since"),
                             "message": "the last backup stopped before it finished"}
        if item["error"]:
            item["error"] = {**item["error"], "message": sentences(item["error"]["message"])}
        agents.append(item)
    error = _worst([a for a in agents if a["error"]]) if connected else None
    state = "off" if not connected else "running" if doing == "running" \
        else "failing" if error else "ok"
    place = None
    if connected:
        place = {k: data["place"].get(k)
                 for k in ("kind", "to", "command", "restore_command", "url", "machine")}
    upcoming = None
    if connected and scheduler.backup_installed():
        upcoming = schedule.parse(SPEC).next_run(datetime.now()).astimezone() \
            .isoformat(timespec="seconds")
    return {"place": place, "state": state, "bytes": sum(a["bytes"] for a in agents if a["on"]),
            "error": error, "keep": data["keep"], "new_agents": data["new_agents"],
            "time": TIME, "next": upcoming, "has_key": has_key, "agents": agents}


def _worst(failing: list[dict]) -> dict | None:
    """One error for all: the longest going. One agent's own trouble names the agent."""
    if not failing:
        return None
    first = min(failing, key=lambda a: a["error"].get("since") or "")
    error = dict(first["error"])
    if error["kind"] == "other":
        words = error["message"]
        error["message"] = f"{first['title']}: {words[:1].lower()}{words[1:]}"
    return error


def sentences(message: str) -> str:
    """An error as an app shows it: whole sentences, the first saying what's wrong."""
    parts = [p[:1].upper() + p[1:] for p in message.strip().rstrip(".").split("; ") if p]
    return " ".join(p if p.endswith("?") else f"{p}." for p in parts)


def agent_state(name: str, private: bool, data: dict | None = None,
                now: datetime | None = None) -> dict | None:
    """An agent's `backup` in its status: None if it isn't backed up; `failing` once it has
    had no good copy for `STALE`, `since` when that began."""
    try:
        data = data or read()
    except AgentError:
        return None
    entry = data["agents"].get(name, {})
    if not data["place"] or not _on(entry, private, data["new_agents"]):
        return None
    if private and not recovery.exists():
        return None
    good = _when(entry.get("last_ok")) or _when(entry.get("on_since"))
    doing, seen = progress()
    if good is None or (now or _now()) - good <= STALE \
            or (doing == "running" and name in (seen.get("agents") or [])):
        return {"failing": False, "since": None}
    error = entry.get("error") if isinstance(entry.get("error"), dict) else {}
    return {"failing": True, "since": error.get("since") or _iso(good)}


def start_asked() -> None:
    """Start the first backup of the agents just turned on; a run that's going takes them."""
    waiting = _asked()
    if waiting and read()["place"]:
        with contextlib.suppress(Busy):
            start(waiting)


def start(names: list[str] | None = None) -> None:
    """Start `tlon backup` in a process of its own, so it outlives this one, and return once
    it's running; Busy if one is."""
    if not read()["place"]:
        raise NoPlace()
    if names is not None:
        _choose(names)  # unknown, or off: say so now
    with _STARTING:
        if progress()[0] == "running":
            raise Busy()
        paths.logs_dir().mkdir(parents=True, exist_ok=True)
        args = [arg for name in names or [] for arg in ("--agent", name)]
        with (paths.logs_dir() / "backup.err.log").open("a", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, "-P", "-m", "tlon.cli", "backup", *args], env=places._environ(),
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        end = time.monotonic() + 15
        while proc.poll() is None and time.monotonic() < end:
            doing, seen = progress()
            if doing == "running" and seen.get("pid") == proc.pid:
                break
            time.sleep(0.05)
        threading.Thread(target=proc.wait, daemon=True).start()  # reap it when it ends


_STARTING = threading.Lock()
