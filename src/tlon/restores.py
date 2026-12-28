"""Bringing backups back (`backups` makes them): which copies there are, looking inside one,
and restoring a database or the files that are missing.

Restoring never loses what's there now:

- A copy is fetched to a private temporary folder and checked first: its sha256 (or, for an
  encrypted one, its HMAC), then SQLite's `integrity_check`.
- The database in use is saved beside it as `<name>.before-restore.<ext>` (`-2`, `-3`… if
  that's taken), then the copy is written into it with SQLite's backup API: one transaction,
  safe with other connections open and with WAL, undone by SQLite if it's cut short. A
  database that's gone is put back by moving the copy into place.
- Files are only put back where there's none; one that differs is counted, never replaced.

An index in the place is data, not instructions: a copy only goes to a path that's a database
of the agent's, or under its `outputs/` or `data/`, through real folders (no links).
"""

import base64
import contextlib
import errno
import gzip
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from tlon import (
    AgentError,
    attachments,
    backups,
    databases,
    paths,
    places,
    recovery,
    registry,
    runs,
    status,
)
from tlon.backups import Busy, Error
from tlon.places import Failed, Place

LOOK_TIME = 30 * 60  # seconds a look stays open after it was last used
MAX_LOOKS = 8


def _agent(name: str):
    if name not in registry.load():
        raise Error(f"unknown agent {name!r}", "unknown_agent", 404)
    try:
        return registry.get(name)
    except AgentError:
        raise Error(f"{name}'s agent.toml has a problem; fix it first") from None


def _place(machine: str | None) -> tuple[Place, str]:
    place = backups.place_of(backups.read())
    machine = machine or place.machine
    if not places.MACHINE.fullmatch(machine):
        raise Error("a machine's name has lowercase letters, digits and hyphens")
    return place, machine


@contextlib.contextmanager
def _asked():
    """What goes wrong while asking a place, as the API answers it."""
    try:
        yield
    except recovery.WrongKey as exc:
        raise Error(str(exc), "key", 409) from None
    except recovery.Damaged as exc:
        raise Error(str(exc), "damaged", 422) from None
    except places.Manual as exc:
        raise Error(str(exc), "manual", 409) from None
    except Failed as exc:
        raise Error(str(exc), exc.kind, 502) from None
    except databases.Unreadable as exc:
        words = "this copy is damaged; try another one" if str(exc) == "is damaged" else str(exc)
        raise Error(words, "damaged", 422) from None
    except OSError as exc:
        failed = places.of_os(exc, "while restoring")
        raise Error(str(failed), failed.kind, 502) from None


def _keys(place: Place, machine: str) -> list[str]:
    """The keys that may open a machine's backups: this one's, and one typed for that one."""
    found = [recovery.get()]
    if machine != place.machine:
        found.append(recovery.get(machine))
    return [key for key in found if key]


# Which copies there are


def _index(place: Place, name: str, machine: str, work: Path):
    """(index, listing) of an agent's backup; copies the index doesn't know are added, with
    only their size."""
    listing = place.listing(name, machine)
    if listing is None and machine == place.machine \
            and not backups.local_index(name).is_file():
        index = backups.fetch_index(place, name, machine, work)
    else:
        index = backups.read_index(place, name, listing, work, machine)
    if listing is not None:
        for path, item in listing.items():
            match = re.fullmatch(r"databases/([a-z0-9-]+)/(\w+)\.sqlite3", path)
            if match and places.DATED.fullmatch(path):
                spec = index["databases"].setdefault(match[1], {"title": match[1], "copies": []})
                if all(c["id"] != match[2] for c in spec["copies"]):
                    spec["copies"].append({"id": match[2], "size": item.size, "sha256": None})
        for id_, spec in index["databases"].items():
            spec["copies"] = [c for c in spec["copies"]
                              if backups.database_path(id_, c["id"]) in listing]
        known = {c["id"] for c in index["private"]}
        index["private"] = [c for c in index["private"]
                            if backups.private_path(c["id"]) in listing]
        for path, item in listing.items():
            stamp = Path(path).name.removesuffix(".tlonbackup")
            if path.startswith("private/") and places.DATED.fullmatch(path) \
                    and stamp not in known:
                index["private"].append({"id": stamp, "size": item.size, "sha256": None})
    return index


def _details(copy: dict, keys: list[str]) -> dict:
    """What an encrypted copy holds, from its index entry's own encrypted part."""
    if not isinstance(copy.get("details"), str):
        return {"databases": [], "files": None}
    try:
        found = json.loads(recovery.unseal(keys, base64.b64decode(copy["details"])))
    except (recovery.Damaged, ValueError):
        return {"databases": [], "files": None}
    return found if isinstance(found, dict) else {"databases": [], "files": None}


def copies(name: str, machine: str | None = None) -> dict:
    """GET /backups/agents/<name>/copies."""
    _agent(name)
    place, machine = _place(machine)
    with _asked(), backups.workspace("copies-") as work, ThreadPoolExecutor(2) as pool:
        place.reach()
        others = pool.submit(place.machines, name)
        index = _index(place, name, machine, work)
        machines = others.result()
        keys = _keys(place, machine) if index["private"] else []
        if index["private"]:
            _unlock(index["private"], keys)
        stores: dict[str, dict] = {}
        for id_, spec in index["databases"].items():
            store = stores.setdefault(id_, {"id": id_, "title": spec["title"], "copies": []})
            store["copies"] += [_shown(c, False) for c in spec["copies"]]
        files = None
        if index["files"] and index["files"]["entries"]:
            entries = index["files"]["entries"].values()
            files = {"count": len(entries), "bytes": sum(e[0] for e in entries),
                     "at": index["files"]["at"]}
        with ThreadPoolExecutor(4) as openers:
            opened = list(openers.map(lambda c: _details(c, keys), index["private"]))
        newest = ""
        for copy, details in zip(index["private"], opened, strict=True):
            for held in details.get("databases") or []:
                store = stores.setdefault(held["id"], {"id": held["id"], "title": held["title"],
                                                       "copies": []})
                if copy["id"] > newest:
                    store["title"] = held["title"]
                store["copies"].append(_shown({**held, "id": copy["id"]}, True))
            if copy["id"] > newest and details.get("files"):
                newest = copy["id"]
                files = {**details["files"], "at": _at(copy["id"])}
    for store in stores.values():
        store["copies"].sort(key=lambda c: c["id"], reverse=True)
    return {"machine": machine, "machines": machines,
            "databases": sorted((s for s in stores.values() if s["copies"]),
                                key=lambda s: s["title"].casefold()),
            "files": files}


def _unlock(private: list[dict], keys: list[str]) -> None:
    """WrongKey if none of the keys opens the newest copy: better said than an empty list."""
    sealed = [c for c in private if isinstance(c.get("details"), str)]
    if not keys:
        raise recovery.WrongKey("this backup is locked; enter its recovery key")
    if sealed:
        newest = max(sealed, key=lambda c: c["id"])
        recovery.unseal(keys, base64.b64decode(newest["details"]))


def _shown(copy: dict, encrypted: bool) -> dict:
    return {"id": copy["id"], "at": _at(copy["id"]), "size": copy["size"],
            "tables": copy.get("tables"), "encrypted": encrypted}


def _at(stamp: str) -> str:
    when = backups.when_of(stamp) or datetime.fromtimestamp(0, UTC)
    return when.isoformat(timespec="seconds")


# Fetching one


def _fetched(place: Place, name: str, machine: str, id_: str, stamp: str,
             work: Path) -> tuple[Path, dict]:
    """A database's copy, fetched to `work` and checked, and its `path` and `title`."""
    if not databases.NAME.match(id_) or backups.when_of(stamp) is None:
        raise Error("pass a `database` and a `copy` from the list of copies")
    place.reach()
    index = _index(place, name, machine, work)
    into = work / "fetched"
    into.mkdir()
    file = work / "restore.sqlite3"
    copy = next((c for c in index["databases"].get(id_, {}).get("copies", [])
                 if c["id"] == stamp), None)
    if copy is not None:
        path = backups.database_path(id_, stamp)
        place.fetch(name, [path], into, machine)
        if not (into / path).is_file():
            raise Failed("missing", "that copy isn't there anymore")
        shutil.move(into / path, file)
        found = {"path": copy.get("path"), "title": index["databases"][id_]["title"]}
        digest = copy["sha256"]
    else:
        copy = next((c for c in index["private"] if c["id"] == stamp), None)
        if copy is None:
            raise Error("there's no such copy", "missing", 404)
        found, digest = None, None
        with _archive(place, name, machine, stamp, into) as tar:
            for member in tar:
                if member.name == "manifest.json" and member.isfile():
                    held = json.loads(tar.extractfile(member).read()).get("databases", [])
                    found = next((h for h in held if h["id"] == id_), None)
                elif member.name == f"databases/{id_}.sqlite3" and member.isfile() and found:
                    with tar.extractfile(member) as source, file.open("xb") as out:
                        shutil.copyfileobj(source, out, backups.CHUNK)
                    digest = found["sha256"]
                    break
        if digest is None:
            raise Error(f"that copy has no database {id_!r}", "missing", 404)
    if digest is not None and backups.sha256(file) != digest:
        raise databases.Unreadable("is damaged")
    backups.inspect(file)
    return file, found


@contextlib.contextmanager
def _archive(place: Place, name: str, machine: str, stamp: str, into: Path):
    """An encrypted copy, fetched, checked and opened, to be read from start to end."""
    path = backups.private_path(stamp)
    place.fetch(name, [path], into, machine)
    if not (into / path).is_file():
        raise Failed("missing", "that copy isn't there anymore")
    try:
        with (into / path).open("rb") as sealed, \
                recovery.opening(sealed, _keys(place, machine)) as stream, \
                gzip.GzipFile(fileobj=stream) as packed, \
                tarfile.open(fileobj=packed, mode="r|") as tar:
            yield tar
    except (tarfile.TarError, EOFError, gzip.BadGzipFile):
        raise recovery.Damaged("this backup is damaged") from None
    finally:
        (into / path).unlink(missing_ok=True)


# Restoring


def _idle(name: str) -> None:
    """Busy while the agent runs or chats, whoever started it."""
    now = datetime.now(UTC)
    for run in runs.history(ideas=True):  # one that only asks for ideas may read them too
        if run.get("agent") != name:
            continue
        summary = status.run_summary(run, now, read_log=False)
        if summary["status"] == "running" or summary["retrying"]:
            raise Busy(f"{name} is working; stop it, or wait until it's done")


def _inside(root: Path, path: str, make: bool = False) -> Path:
    """`path` in the agent's folder, reached through real folders only (made if `make`);
    Error if it isn't."""
    try:
        rel = Path(attachments.relative(root, path))
    except (attachments.Outside, FileNotFoundError):
        rel = Path(".")
    if rel == Path(".") or rel.is_absolute():
        raise Error("that copy's path isn't in the agent's folder", "outside", 403)
    folder = root.resolve()
    for part in rel.parent.parts:
        folder = folder / part
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                raise Error("something that isn't a folder is in the way", "outside", 403)
            continue
        if make:
            folder.mkdir(exist_ok=True)
    return folder / rel.name


def _is_data(path: str) -> bool:
    """Whether a backup may put a file here: under `outputs/` or `data/`, and nothing a backup
    leaves out."""
    parts = Path(path).parts
    return len(parts) > 1 and parts[0] in backups.FOLDERS and ".." not in parts and not any(
        p.casefold() in backups.SKIPPED or p.casefold().startswith(".env") for p in parts)


def _home_of(agent, id_: str, path) -> dict:
    """Where a copy goes: the database agent.toml declares with this id now, else where the
    copy was made from."""
    if id_ in agent.data and not agent.data[id_]["path"]:
        raise Error(f"[data.{id_}] in agent.toml is on a server now, and that copy is of a "
                    "file", "outside", 409)
    if id_ in agent.data:
        return {"id": id_, "path": agent.data[id_]["path"]}
    if path is None:  # a copy the index doesn't know
        path = next((e["path"] for e in backups.scan(agent).databases if e["id"] == id_), None)
    if not isinstance(path, str) or not _is_data(path):
        raise Error("tlon can't tell where that copy goes; declare its database in agent.toml "
                    f"as [data.{id_}] first", "outside", 409)
    return {"id": id_, "path": path}


def restore_database(name: str, id_: str, stamp: str, machine: str | None = None) -> dict:
    """POST /backups/agents/<name>/restore: put a copy where the database is; what's there now
    is kept beside it (`kept`, None if there was nothing)."""
    agent = _agent(name)
    place, machine = _place(machine)
    _idle(name)
    with _asked(), backups.workspace("restore-") as work:
        file, found = _fetched(place, name, machine, id_, stamp, work)
        entry = _home_of(agent, id_, found["path"])
        _idle(name)  # it may have started while the copy was fetched
        return {"kept": _put_database(agent, entry, file)}


def _put_database(agent, entry: dict, copy: Path) -> str | None:
    try:
        real, _, head = databases._checked(agent, entry)
    except databases.Missing:
        target = _inside(agent.path, entry["path"], make=True)
        if os.path.lexists(target):
            raise Error(f"something that isn't a file is at {entry['path']}", "outside",
                        409) from None
        _set_aside_logs(target)
        _put_new(copy, target)
        return None
    except databases.Error as exc:  # outside the folder, or linked
        raise Error(str(exc), exc.extra.get("reason", "outside"), exc.code) from None
    kept = _kept_name(real)
    readable = head.startswith(databases.HEADER)
    if readable:
        try:
            databases.copy_to(agent, entry, kept)
        except databases.Error:  # damaged: that may be why you're here
            kept.unlink(missing_ok=True)
            readable = False
        except BaseException:
            kept.unlink(missing_ok=True)
            raise
        else:
            shutil.copymode(real, kept)
    if readable:
        try:
            _write_into(copy, real)
            return _named(agent, kept)
        except sqlite3.DatabaseError as exc:
            code = databases._code(exc)
            if code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                kept.unlink(missing_ok=True)  # nothing changed
                if code == sqlite3.SQLITE_FULL:
                    raise OSError(errno.ENOSPC, "the disk is full") from None
                raise Busy("the database is in use and couldn't be replaced; close what uses "
                           "it and try again") from None
            kept.unlink(missing_ok=True)
    # The file in use isn't one SQLite can write into: keep it as it is, with its logs, and put
    # the copy in its place.
    beside = real.with_name(f".{real.name}.{secrets.token_hex(4)}.tlon-restore")
    try:
        shutil.copyfile(copy, beside)
        os.chmod(beside, real.stat().st_mode & 0o777)
        _sync(beside)
        if not _put_new(real, kept):
            raise Busy("something else is changing that folder; try again")
        _set_aside_logs(real, kept)
        os.replace(beside, real)
    finally:
        beside.unlink(missing_ok=True)
    return _named(agent, kept)


def _named(agent, file: Path) -> str:
    return file.relative_to(agent.path.resolve()).as_posix()


def _kept_name(real: Path) -> Path:
    for n in range(1, 10_000):
        name = f"{real.stem}.before-restore{'' if n == 1 else f'-{n}'}{real.suffix}"
        if not any(os.path.lexists(real.with_name(name + side))
                   for side in ("", *databases.SIDE_FILES)):
            return real.with_name(name)
    raise Error("there are too many kept databases beside it; delete some", "outside", 409)


def _set_aside_logs(real: Path, kept: Path | None = None) -> None:
    """Move a database's `-wal` and `-journal` along with it: SQLite would play an old one
    into the restored database."""
    for side in databases.SIDE_FILES:
        log = Path(f"{real}{side}")
        if os.path.lexists(log):
            kept = kept or _kept_name(real)
            os.replace(log, Path(f"{kept}{side}"))


def _write_into(copy: Path, real: Path) -> None:
    """Replace the live database's contents with the copy's, in one transaction."""
    source = sqlite3.connect(f"{copy.as_uri()}?mode=ro&immutable=1", uri=True)
    live = sqlite3.connect(f"{real.as_uri()}?mode=rw", uri=True, isolation_level=None,
                           timeout=databases.BUSY_TIMEOUT * 5)
    try:
        sizes = [c.execute("PRAGMA page_size").fetchone()[0] for c in (source, live)]
        if sizes[0] != sizes[1] and \
                live.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            # SQLite can't change a WAL database's page size: leave WAL first (which needs
            # nobody else to have it open), then the copy brings its own mode.
            if live.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise sqlite3.OperationalError("database is locked")
        end = time.monotonic() + databases.BUSY_TIMEOUT * 5

        def patient(code, remaining, total) -> None:
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) \
                    and time.monotonic() > end:
                raise sqlite3.OperationalError("database is locked")

        source.backup(live, progress=patient)
    finally:
        live.close()
        source.close()


def _sync(file: Path) -> None:
    with file.open("rb") as written:
        os.fsync(written.fileno())


def _put_new(source: Path, target: Path, mtime_ns: int | None = None) -> bool:
    """Copy `source` to `target`, whole or not at all, and never over anything: False if
    something is there."""
    beside = target.with_name(f".{target.name[:100]}.{secrets.token_hex(4)}.tlon-restore")
    try:
        shutil.copyfile(source, beside)
        if mtime_ns is not None:
            os.utime(beside, ns=(mtime_ns, mtime_ns))
        _sync(beside)
        try:
            os.link(beside, target)  # fails if there's something, unlike a rename
        except FileExistsError:
            return False
        except OSError:  # a disk without hard links
            if os.path.lexists(target):
                return False
            os.rename(beside, target)
        return True
    finally:
        beside.unlink(missing_ok=True)


def restore_files(name: str, machine: str | None = None, copy: str | None = None) -> dict:
    """Put back the files that aren't here: how many (`restored`), and how many are here but
    not the same (`different`, left alone)."""
    agent = _agent(name)
    place, machine = _place(machine)
    _idle(name)
    with _asked(), backups.workspace("restore-") as work:
        place.reach()
        index = _index(place, name, machine, work)
        into = work / "fetched"
        into.mkdir()
        entries = (index["files"] or {}).get("entries") or {}
        newest = max((c["id"] for c in index["private"]), default="")
        if index["private"] and (copy or not entries
                                 or newest >= _stamp(index["files"].get("at"))):
            return _files_from_archive(agent, place, name, machine, copy or newest, into)
        restored = different = 0
        missing = {}
        for path, (size, mtime, digest) in sorted(entries.items()):
            if not _is_data(path):
                continue
            here = _here(agent.path, path)
            if here is None:
                missing[path] = (mtime, digest)
            elif not _same(here, size, digest):
                different += 1
        if missing:
            place.fetch(name, [f"files/{path}" for path in missing], into, machine)
        damaged = 0
        for path, (mtime, digest) in missing.items():
            fetched = into / "files" / path
            if not fetched.is_file() or backups.sha256(fetched) != digest:
                damaged += 1
                continue
            restored += _put_new(fetched, _inside(agent.path, path, make=True), mtime)
        if damaged:
            raise Error(f"{restored} files were put back, but {damaged} couldn't be: their "
                        "copies are gone or damaged", "damaged", 422)
        return {"restored": restored, "different": different}


def _stamp(iso) -> str:
    when = backups._when(iso)
    return when.astimezone(UTC).strftime(backups.STAMP) if when else ""


def _files_from_archive(agent, place: Place, name: str, machine: str, stamp: str,
                        into: Path) -> dict:
    if backups.when_of(stamp) is None:
        raise Error("pass a `copy` from the list of copies")
    restored = different = 0
    one = into / "file"
    with _archive(place, name, machine, stamp, into) as tar:
        for member in tar:
            path = member.name.removeprefix("files/")
            if path == member.name or not member.isfile() or not _is_data(path):
                continue
            here = _here(agent.path, path)
            if here is not None and here.is_file() and here.stat().st_size != member.size:
                different += 1
                continue
            with tar.extractfile(member) as source, one.open("wb") as out:
                shutil.copyfileobj(source, out, backups.CHUNK)
            if here is None:
                restored += _put_new(one, _inside(agent.path, path, make=True),
                                     int(member.mtime * 1e9))
            elif not _same(here, member.size, backups.sha256(one)):
                different += 1
    return {"restored": restored, "different": different}


def _here(root: Path, path: str) -> Path | None:
    """What's at `path` in the agent's folder (anything counts, a link too), or None."""
    file = root.resolve() / path
    try:
        return file if os.path.lexists(file) else None
    except OSError:
        return file


def _same(here: Path, size: int, digest: str) -> bool:
    try:
        info = os.lstat(here)
        return stat.S_ISREG(info.st_mode) and info.st_size == size \
            and backups.sha256(here) == digest
    except OSError:
        return False


# Looking inside a copy


class Looks:
    """Copies opened to look at, each in a folder only you can read; gone `LOOK_TIME` after
    its last use, when `tlon serve` ends, or when newer ones need the room."""

    def __init__(self):
        self._open: dict[str, tuple[Path, float]] = {}
        self._lock = threading.Lock()

    def _folder(self) -> Path:
        return paths.backups_work() / "looks"

    def clear(self, everything: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            old = [k for k, (_, used) in self._open.items()
                   if everything or now - used > LOOK_TIME]
            by_age = sorted((k for k in self._open if k not in old),
                            key=lambda k: self._open[k][1])
            old += by_age[:max(0, len(by_age) - MAX_LOOKS)]
            for key in old:
                shutil.rmtree(self._open.pop(key)[0], ignore_errors=True)

    def forget_others(self) -> None:
        """At start: what a server that was killed left."""
        for folder in self._folder().glob("*"):
            pid = folder.name.split("-")[0]
            if not pid.isdigit() or int(pid) == os.getpid() or not runs.alive(int(pid)):
                shutil.rmtree(folder, ignore_errors=True)

    def open(self, name: str, id_: str, stamp: str, machine: str | None = None) -> dict:
        _agent(name)
        place, machine = _place(machine)
        with _asked(), backups.workspace("look-") as work:
            file, found = _fetched(place, name, machine, id_, stamp, work)
            key = secrets.token_urlsafe(16)
            folder = self._folder() / f"{os.getpid()}-{secrets.token_hex(8)}"
            folder.mkdir(parents=True, mode=0o700)
            os.chmod(file, 0o600)
            shutil.move(file, folder / "copy.sqlite3")
        with self._lock:
            self._open[key] = (folder, time.monotonic())
        timer = threading.Timer(LOOK_TIME + 5, self.clear)
        timer.daemon = True
        timer.start()
        self.clear()
        return {"look": key}

    def close(self, key: str) -> None:
        with self._lock:
            found = self._open.pop(key, None)
        if found is None:
            raise Error("that look has ended", "ended", 404)
        shutil.rmtree(found[0], ignore_errors=True)

    def agent(self, key: str) -> SimpleNamespace:
        """The copy as `databases` reads one: a folder with a database called `copy`."""
        self.clear()
        with self._lock:
            if key not in self._open:
                raise Error("that look has ended; open the copy again", "ended", 404)
            folder = self._open[key][0]
            self._open[key] = (folder, time.monotonic())
        spec = {"path": "copy.sqlite3", "title": "copy", "description": ""}
        return SimpleNamespace(name="copy", path=folder, data={"copy": spec})


LOOKS = Looks()
