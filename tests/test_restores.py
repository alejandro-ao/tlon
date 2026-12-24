"""Restoring: what's there now is never lost, and an index from a place isn't trusted."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.test_backups import agent, connect, database, disk, rows, script
from tlon import backups, databases, recovery, registry, restores, runs


def newest(name="ledger", id_="ledger", machine=None) -> str:
    found = restores.copies(name, machine)
    return next(d for d in found["databases"] if d["id"] == id_)["copies"][0]["id"]


def restore(name="ledger", id_="ledger", machine=None):
    return restores.restore_database(name, id_, newest(name, id_, machine), machine)["kept"]


def refused(work, *args) -> str:
    with pytest.raises(backups.Error) as exc:
        work(*args)
    return exc.value.reason


@pytest.fixture(params=["folder", "hf", "command", "private"])
def saved(request, tmp_path):
    """An agent backed up to each kind of place, and once encrypted."""
    kind = "private" if request.param == "private" else "plain"
    root = agent(tmp_path, kind=kind)
    if kind == "private":
        recovery.ensure()
    connect({"folder": lambda: disk(tmp_path), "private": lambda: disk(tmp_path),
             "hf": lambda: {"kind": "hf", "to": ""},
             "command": lambda: script(tmp_path)}[request.param](), "ledger")
    assert backups.run() == {"ledger": None}
    return root


def test_a_round_trip(saved):
    file = saved / "data/ledger.sqlite3"
    when = (saved / "outputs/report.txt").stat().st_mtime
    database(file, 10)
    (saved / "outputs/report.txt").unlink()
    (saved / "data/notes.json").write_text("changed")
    found = restores.copies("ledger")
    assert found["files"]["count"] == 2 and found["databases"][0]["copies"][0]["tables"] == 1
    assert restore() == "data/ledger.before-restore.sqlite3"
    assert rows(file) == 3 and rows(saved / "data/ledger.before-restore.sqlite3") == 13
    assert restore() == "data/ledger.before-restore-2.sqlite3"
    assert restores.restore_files("ledger") == {"restored": 1, "different": 1}
    assert (saved / "outputs/report.txt").read_text() == "a report"
    assert abs((saved / "outputs/report.txt").stat().st_mtime - when) < 1
    assert (saved / "data/notes.json").read_text() == "changed"
    assert not [f for f in saved.rglob("*") if "tlon-restore" in f.name]


def test_everything_gone(saved):
    for file in ("data/ledger.sqlite3", "data/notes.json", "outputs/report.txt"):
        (saved / file).unlink()
    (saved / "data").rmdir()
    assert restore() is None
    assert rows(saved / "data/ledger.sqlite3") == 3
    assert restores.restore_files("ledger") == {"restored": 2, "different": 0}


@pytest.fixture
def ledger(tmp_path):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    return root


def test_with_a_connection_open_and_a_wal(tmp_path):
    root = agent(tmp_path)
    file = database(root / "data/live.sqlite3", 5, wal=True)
    connect(disk(tmp_path), "ledger")
    backups.run()
    app = sqlite3.connect(file)
    app.execute("INSERT INTO entries VALUES (1)")
    app.commit()  # in the -wal
    kept = restore(id_="live")
    assert app.execute("SELECT count(*) FROM entries").fetchone() == (5,)
    app.execute("INSERT INTO entries VALUES (1)")
    app.commit()
    app.close()
    assert rows(file) == 6 and rows(root / kept) == 6


def test_while_something_writes(tmp_path):
    root = agent(tmp_path)
    file = database(root / "data/live.sqlite3", 3000, wal=True)
    connect(disk(tmp_path), "ledger")
    backups.run()
    stop, errors = threading.Event(), []

    def write():
        conn = sqlite3.connect(file, timeout=30)
        while not stop.is_set():
            try:
                with conn:
                    conn.executemany("INSERT INTO entries VALUES (?)", [(1,), (1,)])
            except sqlite3.Error as exc:
                errors.append(exc)
            time.sleep(0.001)
        conn.close()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        kept = [restore(id_="live") for _ in range(3)]
    finally:
        stop.set()
        thread.join()
    assert not errors and rows(file) % 2 == 0
    assert all(rows(root / k) % 2 == 0 and rows(root / k) >= 3000 for k in kept)


def test_a_lock_that_stays_changes_nothing(ledger, monkeypatch):
    monkeypatch.setattr(databases, "BUSY_TIMEOUT", 0.05)
    file = database(ledger / "data/ledger.sqlite3", 4)
    app = sqlite3.connect(file)
    app.execute("BEGIN IMMEDIATE")
    copy = newest()
    assert refused(restores.restore_database, "ledger", "ledger", copy) == "busy"
    app.close()
    assert rows(file) == 7 and not list((ledger / "data").glob("*before*"))


@pytest.mark.parametrize("open_too", [False, True])
def test_another_page_size(ledger, monkeypatch, open_too):
    monkeypatch.setattr(databases, "BUSY_TIMEOUT", 0.05)
    file = ledger / "data/ledger.sqlite3"
    copy = newest()
    file.unlink()
    conn = sqlite3.connect(file)
    conn.execute("PRAGMA page_size=8192")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE entries (n)")
    conn.execute("INSERT INTO entries VALUES (1)")
    conn.commit()
    if open_too:
        assert refused(restores.restore_database, "ledger", "ledger", copy) == "busy"
        assert conn.execute("SELECT count(*) FROM entries").fetchone() == (1,)
        conn.close()
        assert not list((ledger / "data").glob("*before*"))
        return
    conn.close()
    kept = restores.restore_database("ledger", "ledger", copy)["kept"]
    assert rows(file) == 3 and rows(ledger / kept) == 1


def test_a_damaged_database_is_kept_as_it_is(ledger):
    file = ledger / "data/ledger.sqlite3"
    broken = databases.HEADER + b"\xff" * 5000
    for content in (broken, b"not a database at all"):
        file.write_bytes(content)
        Path(f"{file}-wal").write_bytes(b"old log")
        kept = restore()
        assert (ledger / kept).read_bytes() == content
        assert Path(f"{ledger / kept}-wal").read_bytes() == b"old log"
        assert rows(file) == 3


def test_old_logs_arent_played_into_a_restored_database(ledger):
    file = ledger / "data/ledger.sqlite3"
    file.unlink()
    Path(f"{file}-wal").write_bytes(b"old log")
    assert restore() is None
    assert rows(file) == 3
    assert (ledger / "data/ledger.before-restore.sqlite3-wal").read_bytes() == b"old log"


def test_a_changed_copy_is_refused(ledger, tmp_path):
    copy = newest()
    held = next((tmp_path / "disk").rglob("*.sqlite3"))
    before = (ledger / "data/ledger.sqlite3").read_bytes()
    data = bytearray(held.read_bytes())
    data[-10] ^= 1
    held.write_bytes(data)
    assert refused(restores.restore_database, "ledger", "ledger", copy) == "damaged"
    held.unlink()
    assert refused(restores.restore_database, "ledger", "ledger", copy) == "missing"
    assert (ledger / "data/ledger.sqlite3").read_bytes() == before
    assert not list((ledger / "data").glob("*before*"))


KILL = """
import os, signal, sys
from tlon import restores, databases
source = restores.sqlite3.connect
class Slow(restores.sqlite3.Connection):
    def backup(self, target, **k):
        def die(status, left, total):
            if left < total / 2:
                os.kill(os.getpid(), signal.SIGKILL)
        super().backup(target, pages=5, progress=die)
restores.sqlite3 = type(sys)("sqlite3")
restores.sqlite3.__dict__.update(__import__("sqlite3").__dict__)
restores.sqlite3.connect = lambda *a, **k: source(*a, **{"factory": Slow, **k})
restores.restore_database("ledger", "live", sys.argv[1])
"""


@pytest.mark.parametrize("wal", [True, False])
def test_killed_halfway(tmp_path, wal):
    root = agent(tmp_path)
    file = database(root / "data/live.sqlite3", 50_000, wal=wal)
    connect(disk(tmp_path), "ledger")
    backups.run()
    database(file, 7)
    proc = subprocess.run([sys.executable, "-c", KILL, newest(id_="live")], timeout=60)
    assert proc.returncode == -9
    assert rows(file) == 50_007  # SQLite undoes what was half written
    assert rows(root / "data/live.before-restore.sqlite3") == 50_007
    restore(id_="live")
    assert rows(file) == 50_000


def test_not_while_the_agent_works(ledger):
    copy = newest()
    run = runs.new_id()
    runs.start(run, agent="ledger", harness="pi", session_id=run, mode="chat")
    assert refused(restores.restore_database, "ledger", "ledger", copy) == "busy"
    assert refused(restores.restore_files, "ledger") == "busy"
    runs.end(run, 0)
    assert restores.restore_database("ledger", "ledger", copy)["kept"]


# An index is data


def poison(tmp_path, change) -> None:
    file = next((tmp_path / "disk").rglob("index.json"))
    index = json.loads(file.read_text())
    change(index)
    file.write_text(json.dumps(index))


@pytest.mark.parametrize("path", ["../../x.sqlite3", "/tmp/x.sqlite3", "agent.toml", ".git/x",
                                  "data/../agent.toml", "data/.env", "outputs", None, 5])
def test_a_copy_goes_only_where_data_goes(ledger, tmp_path, path):
    (ledger / "data/ledger.sqlite3").unlink()
    poison(tmp_path, lambda i: i["databases"]["ledger"]["copies"][0].update(path=path))
    toml = (ledger / "agent.toml").read_text()
    assert refused(restores.restore_database, "ledger", "ledger", newest()) == "outside"
    assert (ledger / "agent.toml").read_text() == toml


def test_files_go_only_where_data_goes(ledger, tmp_path):
    (ledger / "outputs/report.txt").unlink()
    outside = tmp_path / "outside"
    outside.mkdir()

    def change(index):
        entry = index["files"]["entries"]["outputs/report.txt"]
        for path in ("../../../outside/x", "AGENTS.md", "outputs/../x.md", "/etc/x",
                     "data/.git/x", "data/.env"):
            index["files"]["entries"][path] = entry

    poison(tmp_path, change)
    before = {f for f in tmp_path.rglob("*") if "home" not in f.parts}
    assert restores.restore_files("ledger")["restored"] == 1
    assert {f for f in tmp_path.rglob("*") if "home" not in f.parts} - before \
        == {ledger / "outputs/report.txt"}
    (ledger / "outputs/report.txt").unlink()
    (ledger / "outputs").rmdir()
    (ledger / "outputs").symlink_to(outside)
    assert refused(restores.restore_files, "ledger") == "outside"
    assert list(outside.iterdir()) == []


def test_without_an_index(ledger, tmp_path):
    next((tmp_path / "disk").rglob("index.json")).unlink()
    found = restores.copies("ledger")["databases"][0]
    assert found["copies"][0]["tables"] is None
    assert restore() and rows(ledger / "data/ledger.sqlite3") == 3


def test_a_declared_database_goes_where_its_declared_now(tmp_path):
    root = agent(tmp_path)
    toml = root / "agent.toml"
    declared = '[data.ledger]\npath = "{}"\n'
    before = toml.read_text()
    toml.write_text(before + declared.format("data/ledger.sqlite3"))
    connect(disk(tmp_path), "ledger")
    backups.run()
    toml.write_text(before + declared.format("store/main.db"))
    assert restore() is None
    assert rows(root / "store/main.db") == 3


# Other machines, keys, and places that can't give copies back


def new_machine(tmp_path, monkeypatch, name="new-mac"):
    """The same agents on another machine: no settings, no keys."""
    monkeypatch.setattr(backups, "machine_name", lambda: name)
    backups.paths.backups_file().unlink()
    (tmp_path / "keychain/items.json").unlink(missing_ok=True)


def test_from_another_machine(tmp_path, monkeypatch):
    monkeypatch.setattr(backups, "machine_name", lambda: "old-mac")
    root = agent(tmp_path, kind="private")
    key = recovery.ensure()
    connect(disk(tmp_path), "ledger")
    backups.run()
    new_machine(tmp_path, monkeypatch)
    recovery._KEPT.clear()
    connect(disk(tmp_path))
    (root / "data/ledger.sqlite3").unlink()
    assert restores.copies("ledger")["machines"] == ["new-mac", "old-mac"]
    assert restores.copies("ledger")["databases"] == []
    assert refused(restores.copies, "ledger", "old-mac") == "key"
    recovery.ensure()  # this machine's own is another one
    assert refused(restores.copies, "ledger", "old-mac") == "key"
    recovery.remember(key, "old-mac")
    assert restore(machine="old-mac") is None and rows(root / "data/ledger.sqlite3") == 3
    for bad in ("../x", "", "A"):
        if bad:
            assert refused(restores.copies, "ledger", bad) == "bad_args"


def test_a_command_with_no_way_back(tmp_path):
    agent(tmp_path)
    place = {**script(tmp_path), "restore_command": None}
    connect(place, "ledger")
    backups.run()
    with pytest.raises(backups.Error, match="where") as exc:
        restores.copies("ledger")
    assert (exc.value.reason, exc.value.code) == ("manual", 409)


def test_a_bucket_that_became_public_can_still_be_restored(tmp_path, hf):
    root = agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    backups.run()
    hf.set(private=False)
    database(root / "data/ledger.sqlite3", 1)
    assert restore() and rows(root / "data/ledger.sqlite3") == 3


# Looking inside


def test_a_look(saved):
    looks = restores.Looks()
    database(saved / "data/ledger.sqlite3", 5)
    key = looks.open("ledger", "ledger", newest())["look"]
    copy = looks.agent(key)
    assert copy.path.stat().st_mode & 0o777 == 0o700
    assert databases.tables(copy, "copy")["tables"][0]["rows"] == 3
    assert databases.query(copy, "copy", "SELECT count(*) FROM entries")["rows"] == [[3]]
    with pytest.raises(databases.Refused):
        databases.query(copy, "copy", "DELETE FROM entries")
    looks.close(key)
    assert not copy.path.exists() and refused(looks.agent, key) == "ended"


def test_looks_are_cleared(ledger, monkeypatch):
    looks = restores.Looks()
    keys = [looks.open("ledger", "ledger", newest())["look"] for _ in range(2)]
    monkeypatch.setattr(restores, "MAX_LOOKS", 1)
    looks.clear()
    assert refused(looks.agent, keys[0]) == "ended" and looks.agent(keys[1])
    left = looks._folder() / f"{os.getpid()}-left"
    dead = looks._folder() / "99999999-left"
    dead.mkdir()
    left.mkdir()
    looks.clear(everything=True)
    restores.Looks().forget_others()
    assert list(looks._folder().iterdir()) == []


def test_an_agent_registered_elsewhere_is_untouched(ledger, tmp_path):
    other = agent(tmp_path, "diary")
    before = {f: f.read_bytes() for f in other.rglob("*") if f.is_file()}
    restore()
    restores.restore_files("ledger")
    assert {f: f.read_bytes() for f in other.rglob("*") if f.is_file()} == before
    assert "diary" in registry.load()
