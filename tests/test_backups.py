"""Backing up: what's copied, where, and what a cut-short, refused or crowded run leaves."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_cli import make_agent
from tlon import AgentError, backups, databases, paths, places, recovery, registry

KIND = {"private": "private = true\n", "plain": ""}


def agent(tmp_path, name="ledger", kind="plain") -> Path:
    """A registered agent with a database of three rows and two files."""
    root = make_agent(tmp_path / "agents" / name,
                      f'name = "{name}"\n{KIND[kind]}harness = "pi"\n')
    registry.add(root)
    (root / "outputs").mkdir()
    (root / "outputs/report.txt").write_text("a report")
    database(root / "data" / f"{name}.sqlite3")
    (root / "data/notes.json").write_text("{}")
    return root


def database(file: Path, rows=3, wal=False) -> Path:
    file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(file) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS entries (n)")
        conn.executemany("INSERT INTO entries VALUES (?)", [(i,) for i in range(rows)])
    conn.close()
    return file


def rows(file: Path) -> int:
    conn = sqlite3.connect(file)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return conn.execute("SELECT count(*) FROM entries").fetchone()[0]
    finally:
        conn.close()


def connect(place: dict, *names: str, **settings) -> None:
    backups.configure({"place": place, "agents": dict.fromkeys(names, True), **settings})


def disk(tmp_path) -> dict:
    (tmp_path / "disk").mkdir(exist_ok=True)
    return {"kind": "folder", "to": str(tmp_path / "disk")}


def kept(root: Path) -> set[str]:
    """Every file under a machine's folder in a place, dated names as `<time>`."""
    base = root / backups.read()["place"]["machine"]
    return {places.re.sub(r"\d{8}T\d{6}Z", "<time>", f.relative_to(base).as_posix())
            for f in base.rglob("*") if f.is_file()}


@pytest.fixture
def day(monkeypatch):
    """A clock for copies' names that moves a day at a time."""
    now = [datetime(2026, 12, 1, 3, 0, tzinfo=UTC)]
    monkeypatch.setattr(backups, "_now", lambda: now[0])

    def later(days=1):
        now[0] += timedelta(days=days)
    return later


LEDGER = {"ledger/databases/ledger/<time>.sqlite3", "ledger/files/outputs/report.txt",
          "ledger/files/data/notes.json", "ledger/index.json"}


# What's copied


def test_a_folder_gets_databases_and_files(tmp_path):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    assert backups.run() == {"ledger": None}
    assert kept(tmp_path / "disk") == LEDGER
    copy = next((tmp_path / "disk").rglob("*.sqlite3"))
    assert rows(copy) == 3
    index = json.loads(next((tmp_path / "disk").rglob("index.json")).read_text())
    held = index["databases"]["ledger"]["copies"][0]
    assert held["sha256"] == backups.sha256(copy) and held["tables"] == 1
    assert index["files"]["entries"]["outputs/report.txt"][0] == len("a report")
    assert (root / "outputs/report.txt").stat().st_nlink == 1  # the agent's file isn't linked


def test_left_out(tmp_path):
    root = agent(tmp_path)
    for path in ("data/.env", "data/.env.local", "outputs/node_modules/x.js", "outputs/.git/x",
                 "outputs/.venv/x", "outputs/__pycache__/x", "outputs/.DS_Store", "notes.md"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("x")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/secret.txt").write_text("x")
    (root / "outputs/link.txt").symlink_to(tmp_path / "elsewhere/secret.txt")
    (root / "outputs/folder").symlink_to(tmp_path / "elsewhere")
    os.link(tmp_path / "elsewhere/secret.txt", root / "outputs/hard.txt")
    connect(disk(tmp_path), "ledger")
    said = []
    backups.run(say=said.append)
    assert kept(tmp_path / "disk") == LEDGER
    assert "1 file with other hard links left out" in said[0]


def test_a_database_found_in_outputs_is_copied_as_one(tmp_path):
    root = agent(tmp_path)
    database(root / "outputs/deep/er/log.db", 5)
    connect(disk(tmp_path), "ledger")
    backups.run()
    found = [f for f in kept(tmp_path / "disk") if "databases/log-" in f]
    assert len(found) == 1 and not any("log.db" in f for f in kept(tmp_path / "disk"))


def test_writes_in_the_wal_are_in_the_copy(tmp_path):
    root = agent(tmp_path)
    file = database(root / "data/live.sqlite3", 1, wal=True)
    writer = sqlite3.connect(file)
    writer.execute("INSERT INTO entries VALUES (9)")
    writer.commit()  # only in the -wal while `writer` is open
    connect(disk(tmp_path), "ledger")
    backups.run()
    writer.close()
    assert rows(next((tmp_path / "disk").rglob("databases/live/*.sqlite3"))) == 2


def test_an_agent_that_keeps_writing_gets_whole_copies(tmp_path):
    root = agent(tmp_path)
    file = database(root / "data/live.sqlite3", 2000, wal=True)
    stop = threading.Event()

    def write():
        while not stop.is_set():  # a new connection each time: the -wal comes and goes
            conn = sqlite3.connect(file, timeout=30)
            with conn:
                conn.executemany("INSERT INTO entries VALUES (?)", [(1,), (1,)])
            conn.close()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        connect(disk(tmp_path), "ledger")
        for _ in range(3):
            assert backups.run() == {"ledger": None}
    finally:
        stop.set()
        thread.join()
    copies = list((tmp_path / "disk").rglob("databases/live/*.sqlite3"))
    assert len(copies) == 3
    assert all(rows(c) % 2 == 0 for c in copies)  # each of its writes whole, or not at all


def test_unchanged_files_arent_sent_again(tmp_path, monkeypatch):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    read = []
    real = backups.snapshot
    monkeypatch.setattr(backups, "snapshot", lambda *a: read.append(a[1]) or real(*a))
    backups.run()
    assert read == []
    (root / "outputs/report.txt").write_text("a longer report")
    (root / "outputs/new.txt").write_text("new")
    backups.run()
    assert sorted(read) == ["outputs/new.txt", "outputs/report.txt"]
    mirror = next((tmp_path / "disk").rglob("report.txt"))
    assert mirror.read_text() == "a longer report"


def test_deleted_files_stay_in_the_mirror(tmp_path):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    (root / "outputs/report.txt").unlink()
    backups.run()
    assert next((tmp_path / "disk").rglob("report.txt")).read_text() == "a report"


def test_odd_names(tmp_path, hf):
    root = agent(tmp_path)
    for name in ("*.txt", "[a] b?.txt", "- *", "é\u0301.txt", " lead"):
        (root / "outputs" / name).write_text(name)
    for place in (disk(tmp_path), {"kind": "hf", "to": ""}):
        connect(place, "ledger")
        assert backups.run() == {"ledger": None}
        index = backups.read_index(backups.place_of(backups.read()), "ledger",
                                   backups.place_of(backups.read()).listing("ledger"), tmp_path)
        assert len(index["files"]["entries"]) == 7


# Which agents


def test_only_agents_the_request_named(tmp_path):
    agent(tmp_path)
    agent(tmp_path, "diary")
    connect(disk(tmp_path), "ledger")
    backups.run()
    backups.run()
    assert {f.split("/")[0] for f in kept(tmp_path / "disk")} == {"ledger"}
    agent(tmp_path, "later")  # made after: `new_agents` is on
    agent(tmp_path, "secret", "private")
    recovery.ensure()
    backups.run()
    assert {f.split("/")[0] for f in kept(tmp_path / "disk")} == {"ledger", "later"}
    backups.configure({"new_agents": False})
    agent(tmp_path, "latest")
    backups.run()
    assert {f.split("/")[0] for f in kept(tmp_path / "disk")} == {"ledger", "later"}


def test_running_one_agent_leaves_the_others(tmp_path):
    agent(tmp_path)
    agent(tmp_path, "diary")
    connect(disk(tmp_path), "ledger", "diary")
    with backups._update() as data:
        for entry in data["agents"].values():
            entry["asked"] = False
    assert backups.run(["diary"]) == {"diary": None}
    assert {f.split("/")[0] for f in kept(tmp_path / "disk")} == {"diary"}
    with pytest.raises(backups.Error, match="unknown agent"):
        backups.run(["nobody"])
    backups.configure({"agents": {"diary": False}})
    with pytest.raises(backups.Error, match="off"):
        backups.run(["diary"])


def test_an_agent_turned_off_or_private_meanwhile_isnt_sent(tmp_path, monkeypatch):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    real = databases.copy_to

    def turned_private(*args):
        real(*args)
        (root / "agent.toml").write_text('name = "ledger"\nprivate = true\nharness = "pi"\n')

    monkeypatch.setattr(databases, "copy_to", turned_private)
    assert backups.run() == {}
    assert kept(tmp_path / "disk") == set()


def test_an_agent_toml_that_doesnt_load_is_never_copied(tmp_path):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    (root / "agent.toml").write_text('name = "ledger"\nprivate = tru')
    assert "agent.toml" in backups.run()["ledger"]["message"]
    assert kept(tmp_path / "disk") == set()


def test_one_agent_failing_doesnt_stop_the_others(tmp_path):
    root = agent(tmp_path)
    agent(tmp_path, "zeta")
    data = bytearray((root / "data/ledger.sqlite3").read_bytes())
    data[4096:6000] = b"\xff" * (6000 - 4096)
    connect(disk(tmp_path), "ledger", "zeta")
    backups.run()
    before = kept(tmp_path / "disk")
    (root / "data/ledger.sqlite3").write_bytes(data)
    (root / "outputs/more.txt").write_text("more")
    results = backups.run()
    assert results["zeta"] is None
    assert "ledger is damaged; its earlier copies are kept" in results["ledger"]["message"]
    assert kept(tmp_path / "disk") == before | {"ledger/files/outputs/more.txt"}
    assert backups.overview()["state"] == "failing"


def test_a_file_that_cant_be_read_doesnt_stop_the_rest(tmp_path):
    root = agent(tmp_path)
    (root / "outputs/closed.txt").write_text("x")
    (root / "outputs/closed.txt").chmod(0)
    connect(disk(tmp_path), "ledger")
    assert "1 file couldn't be read" in backups.run()["ledger"]["message"]
    assert kept(tmp_path / "disk") == LEDGER


def test_a_custom_collation_isnt_damage(tmp_path):
    root = agent(tmp_path)
    conn = sqlite3.connect(root / "data/words.sqlite3")
    conn.create_collation("nice", lambda a, b: (a > b) - (a < b))
    conn.execute("CREATE TABLE words (w TEXT COLLATE nice)")
    conn.execute("CREATE INDEX i ON words (w)")
    conn.executemany("INSERT INTO words VALUES (?)", [("b",), ("a",)])
    conn.commit()
    conn.close()
    connect(disk(tmp_path), "ledger")
    assert backups.run() == {"ledger": None}


# Pruning


def test_keeps_the_newest_days(tmp_path, day):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger", keep=3)
    foreign = tmp_path / "disk/other/ledger/databases/ledger/20200101T000000Z.sqlite3"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("another machine's")
    for _ in range(5):
        backups.run()
        day()
    base = tmp_path / "disk" / backups.read()["place"]["machine"] / "ledger/databases/ledger"
    assert sorted(f.name[:8] for f in base.iterdir()) == ["20261203", "20261204", "20261205"]
    (base / "mine.sqlite3").write_text("not tlon's name")
    (base / "20200101T000000Z.sqlite3.bak").write_text("not tlon's name")
    backups.run()
    assert (base / "mine.sqlite3").exists() and (base / "20200101T000000Z.sqlite3.bak").exists()
    assert foreign.exists()


def test_a_gap_deletes_nothing(tmp_path, day):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger", keep=3)
    backups.run()
    day(60)
    backups.run()
    assert len(list((tmp_path / "disk").rglob("*.sqlite3"))) == 2


def test_no_pruning_without_todays_copy(tmp_path, day):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger", keep=1)
    backups.run()
    good = next((tmp_path / "disk").rglob("*.sqlite3"))
    day(3)
    (root / "data/ledger.sqlite3").write_bytes(databases.HEADER + b"\xff" * 5000)
    assert backups.run()["ledger"]
    assert good.exists() and rows(good) == 3
    (root / "data/ledger.sqlite3").unlink()  # gone: nothing newer to put in its place
    assert backups.run() == {"ledger": None}
    assert good.exists()


def test_expired():
    days = [f"202612{d:02}T030000Z" for d in range(1, 11)]
    assert backups.expired(days, set(days), 7) == days[:3]
    assert backups.expired(days, set(days[:2]), 7) == []  # too few good ones
    assert backups.expired(days, set(days[3:]), 7) == days[:3]
    twice = ["20261201T030000Z", "20261201T150000Z", "20261202T030000Z"]
    assert backups.expired(twice, set(twice), 2) == []  # days are counted, not copies
    assert backups.expired(twice, set(twice), 1) == twice[:2]


def test_only_dated_paths_can_be_removed(tmp_path):
    place = places.Folder(str(tmp_path), "mac")
    for path in ("index.json", "files/a", "databases/x", "databases/../../x",
                 "databases/x/20261201T030000Z.sqlite3/", "files/20261201T030000Z.sqlite3"):
        with pytest.raises(ValueError):
            place.remove("ledger", [path])
    with pytest.raises(ValueError):
        place.remove("../other", ["private/20261201T030000Z.tlonbackup"])


def test_two_runs_in_a_second_keep_both(tmp_path, day):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    backups.run()
    day(-1)  # the clock went back
    backups.run()
    names = sorted(f.name for f in (tmp_path / "disk").rglob("*.sqlite3"))
    assert names == [f"20261201T03000{n}Z.sqlite3" for n in range(3)]


# Private agents


def test_a_private_agent_is_only_ever_encrypted(tmp_path, day):
    agent(tmp_path, "diary", "private")
    connect(disk(tmp_path))
    with pytest.raises(backups.Error) as refused:
        backups.configure({"agents": {"diary": True}})
    assert (refused.value.reason, refused.value.code) == ("key", 409)
    key = recovery.ensure()
    connect(disk(tmp_path), "diary", keep=2)
    for _ in range(4):
        assert backups.run() == {"diary": None}
        day()
    assert kept(tmp_path / "disk") == {"diary/private/<time>.tlonbackup", "diary/index.json"}
    assert len(list((tmp_path / "disk").rglob("*.tlonbackup"))) == 2
    for file in (tmp_path / "disk").rglob("*"):
        if file.is_file():
            data = file.read_bytes()
            for word in (b"report", b"notes", b"entries", b"SQLite", key.encode(),
                         key.replace("-", "").encode()):
                assert word not in data


def test_without_its_key_a_private_agent_is_left_out(tmp_path):
    root = agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    (root / "agent.toml").write_text('name = "ledger"\nprivate = true\nharness = "pi"\n')
    (root / "outputs/secret.txt").write_text("x")
    before = kept(tmp_path / "disk")
    said = []
    assert backups.run(say=said.append) == {"ledger": None}
    assert "no recovery key" in said[0] and kept(tmp_path / "disk") == before
    seen = backups.overview()["agents"][0]
    assert (seen["on"], seen["plain_copies"]) == (False, 3)
    recovery.ensure()
    backups.run()
    assert kept(tmp_path / "disk") == before | {"ledger/private/<time>.tlonbackup"}
    backups.delete_plain("ledger")
    assert kept(tmp_path / "disk") == {"ledger/private/<time>.tlonbackup", "ledger/index.json"}
    assert backups.overview()["agents"][0]["plain_copies"] == 0


def test_a_locked_keychain_is_an_error_not_a_new_key(tmp_path):
    agent(tmp_path, "diary", "private")
    recovery.ensure()
    connect(disk(tmp_path), "diary")
    (tmp_path / "keychain/locked").touch()
    assert "Keychain" in backups.run()["diary"]["message"]
    assert kept(tmp_path / "disk") == set()
    with pytest.raises(recovery.WrongKey):
        recovery.ensure()


# Places that fail


def test_an_unplugged_folder(tmp_path):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    before = kept(tmp_path / "disk")
    (tmp_path / "disk").rename(tmp_path / "away")
    assert backups.run()["ledger"]["kind"] == "missing"
    assert not (tmp_path / "disk").exists()
    (tmp_path / "disk").mkdir()  # an empty mount point is still not the disk
    assert backups.run()["ledger"]["kind"] == "missing"
    assert list((tmp_path / "disk").iterdir()) == []
    (tmp_path / "disk").rmdir()
    (tmp_path / "away").rename(tmp_path / "disk")
    assert kept(tmp_path / "disk") == before
    assert backups.run() == {"ledger": None}


def test_unplugged_halfway(tmp_path, monkeypatch):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    real = backups._Copy._files

    def unplug(self, found):
        (tmp_path / "disk").rename(tmp_path / "away")
        return real(self, found)

    monkeypatch.setattr(backups._Copy, "_files", unplug)
    (tmp_path / "agents/ledger/outputs/new.txt").write_text("new")
    assert backups.run()["ledger"]["kind"] == "missing"
    assert not (tmp_path / "disk").exists()
    monkeypatch.undo()


def test_disk_full(tmp_path, monkeypatch):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    before = {f: f.read_bytes() for f in (tmp_path / "disk").rglob("*") if f.is_file()}

    def full(*args):
        raise OSError(28, "No space left on device")

    for target in ((databases, "copy_to"), (places.os, "replace")):
        with monkeypatch.context() as patch:
            patch.setattr(*target, full) if target[0] is databases else \
                patch.setattr(places.Folder, "upload", full)
            assert backups.run()["ledger"]["kind"] == "space"
        assert before.items() <= {f: f.read_bytes() for f in (tmp_path / "disk").rglob("*")
                                  if f.is_file()}.items()
    assert backups.run() == {"ledger": None}
    assert not list((tmp_path / "disk").rglob(".tlon-partial-*"))


def test_the_backup_folder_cant_be_in_an_agent_or_the_home(tmp_path):
    root = agent(tmp_path)
    for folder in (root / "outputs", root, paths.home() / "x", paths.home()):
        folder.mkdir(exist_ok=True)
        with pytest.raises(backups.Error, match="can't be inside"):
            connect({"kind": "folder", "to": str(folder)}, "ledger")
    with pytest.raises(places.Failed, match="isn't there"):
        connect({"kind": "folder", "to": str(tmp_path / "none")}, "ledger")
    assert backups.read()["place"] is None


# Hugging Face


def test_hf(tmp_path, hf):
    root = agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    assert backups.read()["place"]["to"] == "hf://buckets/you/tlon-backups"
    assert backups.run() == {"ledger": None}
    assert kept(hf.bucket) == LEDGER
    hf.forget()
    assert backups.run() == {"ledger": None}  # nothing new but the database's copy
    sent = [a for call in hf.calls("cp", "sync") for a in call]
    assert not any("report" in a or "/files" in a for a in sent)
    before = (root / "outputs/report.txt").stat()
    (root / "outputs/report.txt").write_text("A REPORT")  # the same size
    os.utime(root / "outputs/report.txt", (before.st_atime, before.st_mtime - 100))
    backups.run()
    assert next(hf.bucket.rglob("report.txt")).read_text() == "A REPORT"


def test_nothing_is_sent_unless_the_bucket_says_its_private(tmp_path, hf):
    agent(tmp_path)
    agent(tmp_path, "diary")
    connect({"kind": "hf", "to": "you/mine"}, "ledger", "diary")
    for answer in (False, None, "true", 1):
        hf.set(private=answer)
        hf.forget()
        results = backups.run()
        assert {r["kind"] for r in results.values()} == {"public"}
        assert not hf.calls("cp", "sync")
    with pytest.raises(places.Failed):
        connect({"kind": "hf", "to": "you/other"}, "ledger")
    assert not list((hf.root / "bucket/you/mine").iterdir())


def test_a_bucket_made_public_halfway(tmp_path, hf, monkeypatch):
    agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    real = databases.copy_to
    monkeypatch.setattr(databases, "copy_to",
                        lambda *a: (real(*a), hf.set(private=False)))
    assert backups.run()["ledger"]["kind"] == "public"
    assert not hf.calls("cp", "sync")


def test_every_upload_asks_first(tmp_path, hf):
    agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    hf.forget()
    backups.run()
    asked = False
    for call in hf.calls():
        sends = call[1] in ("cp", "sync") and call[3].startswith("hf://")
        assert asked or not sends
        asked = call[1] == "info" or (asked and not sends)


@pytest.mark.parametrize(("words", "kind"), [
    ("Error: 401 Client Error: Unauthorized", "auth"),
    ("httpx.ConnectError: nodename nor servname provided", "network"),
    ("Storage limit reached", "space"),
    ("404 Client Error: Not Found", "missing"),
    ("something odd with hf_abcdefgh at /Users/you/x", "other")])
def test_hf_failures(tmp_path, hf, words, kind):
    agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    backups.run()
    before = kept(hf.bucket)
    hf.set(fail={"sync": words, "cp": words})
    error = backups.run()["ledger"]
    assert error["kind"] == kind and "hf_abc" not in error["message"]
    assert "/Users" not in error["message"]
    assert kept(hf.bucket) == before
    since = error["since"]
    assert backups.run()["ledger"]["since"] == since  # when it began


def test_hf_never_deletes_recursively_or_other_paths(tmp_path, hf, day):
    agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger", keep=1)
    for _ in range(3):
        backups.run()
        day()
    removed = hf.calls("remove")
    assert len(removed) == 2
    for call in removed:
        assert "--recursive" not in call
        assert places.DATED.fullmatch(call[2].split("/ledger/", 1)[1])


def test_hf_missing_or_signed_out(tmp_path, hf, monkeypatch):
    hf.set(user=None)
    assert places.hf_status() == {"installed": True, "signed_in": False, "user": None,
                                  "install": places.INSTALL, "login": places.LOGIN}
    with pytest.raises(places.Failed) as failed:
        connect({"kind": "hf", "to": ""})
    assert failed.value.kind == "auth"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert places.hf_status()["installed"] is False


def test_a_second_machine_of_the_same_name(tmp_path, hf, monkeypatch):
    agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    backups.run()
    first = backups.read()["place"]["machine"]
    connect({"kind": "hf", "to": ""}, "ledger")  # again: the same one
    assert backups.read()["place"]["machine"] == first
    paths.backups_file().unlink()  # as a new machine
    connect({"kind": "hf", "to": ""}, "ledger")
    assert backups.read()["place"]["machine"] == f"{first}-2"


# A command


def script(tmp_path) -> dict:
    """A command that adds the staged folder's files to `store/<agent>`, and one back."""
    file = tmp_path / "copy.sh"
    file.write_text('#!/bin/sh\nset -e\nmkdir -p "$2" "$3"\ncp -R "$2/." "$3/"\n')
    file.chmod(0o755)
    store = f"{tmp_path}/store/{{agent}}"
    return {"kind": "command", "command": f"{file} push {{folder}} '{store}'",
            "restore_command": f"{file} pull '{store}' {{folder}}"}


def test_a_command(tmp_path):
    root = agent(tmp_path)
    connect(script(tmp_path), "ledger")
    assert backups.run() == {"ledger": None}
    store = tmp_path / "store/ledger"
    assert (store / "files/outputs/report.txt").read_text() == "a report"
    (store / "files/outputs/report.txt").unlink()
    backups.run()
    assert not (store / "files/outputs/report.txt").exists()  # only what's new is staged
    assert len(list((store / "databases/ledger").iterdir())) == 2
    (root / "outputs/new.txt").write_text("new")
    backups.run()
    assert (store / "files/outputs/new.txt").exists()


def test_a_command_that_fails_sends_everything_again(tmp_path):
    agent(tmp_path)
    file = tmp_path / "fail.sh"
    file.write_text("#!/bin/sh\necho 'no such host' >&2\nexit 3\n")
    file.chmod(0o755)
    connect({"kind": "command", "command": f"{file} {{folder}}"}, "ledger")
    assert backups.run()["ledger"]["message"] == "your backup command failed: no such host"
    file.write_text(f'#!/bin/sh\ncp -R "$1/." "{tmp_path}/got"\n')
    (tmp_path / "got").mkdir()
    assert backups.run() == {"ledger": None}
    assert (tmp_path / "got/files/outputs/report.txt").exists()


def test_a_command_runs_without_a_shell(tmp_path):
    place = places.Command("cp -R {folder} '/x/$(touch y)/{agent};{machine}'", None, "mac")
    seen = []
    real = subprocess.run
    subprocess.run = lambda words, **k: seen.append(words) or real(["true"], **k)
    try:
        place.upload(tmp_path, "ledger")
    finally:
        subprocess.run = real
    assert seen == [["cp", "-R", str(tmp_path), "/x/$(touch y)/ledger;mac"]]
    for bad in ("", "cp x", "cp 'x {folder}", "{folder}"):
        with pytest.raises(places.Failed):
            places.Command(bad)


# One at a time, and cut short


def cli(*args, **env):
    return subprocess.Popen([sys.executable, "-m", "tlon.cli", "backup", *args],
                            env={**os.environ, **env}, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def wait_for(check, seconds=20):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.02)


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_killed_while_uploading(tmp_path, hf, how):
    root = agent(tmp_path)
    connect({"kind": "hf", "to": ""}, "ledger")
    backups.run()
    before = {f: f.read_bytes() for f in hf.bucket.rglob("*") if f.is_file()}
    (root / "outputs/new.txt").write_text("new")
    (hf.root / "hang").touch()
    hf.forget()
    proc = cli()
    wait_for(lambda: hf.calls("cp", "sync"))
    wait_for(lambda: len([f for f in hf.bucket.rglob("*") if f.is_file()]) > len(before))
    assert backups.overview()["state"] == "running"
    with pytest.raises(backups.Busy):
        backups.start()
    proc.send_signal(how)
    proc.wait(20)
    (hf.root / "hang").unlink()
    after = {f: f.read_bytes() for f in hf.bucket.rglob("*") if f.is_file()}
    assert before.items() <= after.items()  # every earlier copy, and the index, as they were
    seen = backups.overview()
    assert seen["state"] == "failing"
    assert seen["error"]["message"].endswith("the last backup stopped before it finished.")
    assert backups.run() == {"ledger": None}
    assert backups.overview()["state"] == "ok"
    assert (next(hf.bucket.rglob("new.txt"))).read_text() == "new"
    work = [f.name for f in paths.backups_work().iterdir()]
    assert not [n for n in work if n.startswith("work-")]


def test_only_one_run(tmp_path, monkeypatch):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    monkeypatch.setattr(backups, "LOCK_WAIT", 0.1)
    with backups.running():
        with pytest.raises(backups.Busy):
            backups.run()
        with pytest.raises(backups.Busy):
            connect(disk(tmp_path), "ledger")


def test_disconnected_meanwhile(tmp_path, monkeypatch):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    real = databases.copy_to
    monkeypatch.setattr(databases, "copy_to", lambda *a: (real(*a), backups.disconnect()))
    assert backups.run() == {}
    assert not list((tmp_path / "disk").rglob("*.sqlite3"))


# The schedule


def test_schedule_and_catch_up(tmp_path, isolated, clock, monkeypatch):
    monkeypatch.setattr(backups, "_now", lambda: clock.now.astimezone(UTC))
    agent(tmp_path)
    clock.set(2026, 12, 1, 10, 0)
    connect(disk(tmp_path), "ledger")
    assert any("tlon-backup" in " ".join(c) for c in isolated)
    assert backups.run(scheduled=True) == {}  # installing starts it: nothing was missed
    clock.set(2026, 12, 2, 3, 0)
    assert backups.run(scheduled=True) == {"ledger": None}
    assert backups.run(scheduled=True) == {}
    clock.set(2026, 12, 4, 9, 0)  # off for a day: once
    assert backups.run(scheduled=True) == {"ledger": None}
    assert backups.run(scheduled=True) == {}
    clock.set(2026, 12, 5, 2, 30)
    backups.run()  # by hand, before the time
    clock.set(2026, 12, 5, 3, 0)
    assert backups.run(scheduled=True) == {"ledger": None}
    backups.disconnect()
    assert "bootout" in isolated[-1][0]
    clock.set(2026, 12, 6, 3, 0)
    assert backups.run(scheduled=True) == {}


def test_tlon_schedule_leaves_the_backup_alone(tmp_path, isolated, capsys):
    from tlon import cli as command
    from tlon import launchd
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    isolated.clear()
    assert command.main(["schedule"]) == 0
    assert launchd.backup_path().exists() and isolated == []
    assert "backup" not in capsys.readouterr().out
    plist = launchd.plistlib.loads(launchd.backup_path().read_bytes())
    assert plist["ProgramArguments"][1:] == ["backup", "--scheduled"]
    assert plist["StartCalendarInterval"] == {"Hour": 3, "Minute": 0}


def test_a_schedule_that_cant_be_installed_is_a_warning(tmp_path, monkeypatch):
    agent(tmp_path)

    def no(spec):
        raise AgentError("no scheduler here")

    monkeypatch.setattr(backups.scheduler, "install_backup", no)
    warning = backups.configure({"place": disk(tmp_path), "agents": {"ledger": True}})
    assert "no scheduler here" in warning and backups.overview()["next"] is None


# Settings


def test_settings_are_private_and_checked(tmp_path):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger", keep=9)
    file = paths.backups_file()
    assert file.stat().st_mode & 0o777 == 0o600
    for body in ({"keep": 0}, {"keep": True}, {"keep": "7"}, {"agents": ["ledger"]},
                 {"agents": {"ledger": 1}}, {"new_agents": 1}, {"colour": 1}, {"place": "x"}):
        with pytest.raises(backups.Error):
            backups.configure(body)
    assert backups.read()["keep"] == 9
    file.write_text("{")
    with pytest.raises(backups.Error, match="can't be read"):
        backups.run()


def test_failing_after_36_hours(tmp_path, day):
    agent(tmp_path)
    connect(disk(tmp_path), "ledger")
    backups.run()
    assert backups.agent_state("ledger", False) == {"failing": False, "since": None}
    day(1)
    (tmp_path / "disk").rename(tmp_path / "away")
    backups.run()
    assert backups.agent_state("ledger", False)["failing"] is False
    began = backups.read()["agents"]["ledger"]["error"]["since"]
    day(1)
    assert backups.agent_state("ledger", False) == {"failing": True, "since": began}
    backups.configure({"agents": {"ledger": False}})
    assert backups.agent_state("ledger", False) is None
