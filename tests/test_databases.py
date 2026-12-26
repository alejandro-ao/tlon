"""An agent's SQLite databases (`databases.py`, `/agents/<name>/data`): which ones it has, and
reading them through the API, which never writes."""

import hashlib
import http.client
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest

from tests.test_cli import make_agent
from tlon import AgentError, databases, manifest, registry, server

TOKEN = "secret-token"
SCHEMA = """
CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, amount REAL,
                    note VARCHAR(20), data BLOB, misc);
INSERT INTO items (name, amount, note, data, misc) VALUES
    ('Coffee', 3.5, 'morning', x'010203', 1),
    ('Books', 42.0, '50% off', NULL, 'x'),
    ('coffee beans', 12.25, NULL, NULL, NULL),
    ('Rent', 900, 'monthly', NULL, NULL),
    ('Tea', 2.0, 'a_b', NULL, NULL);
CREATE VIEW big AS SELECT name, amount FROM items WHERE amount > 10;
"""
REFUSED = {"error": "Only reading queries run here. This database is read-only.",
           "refused": True}
MANIFEST = """name = "demo"
[data.finance]
path = "outputs/finance/finance.sqlite3"
title = "Finance"
description = "Where the money went"
[data.gone]
path = "outputs/missing.db"
"""


def database(path: Path, sql: str = SCHEMA) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(sql)
    conn.commit()
    conn.close()
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def agent(tmp_path) -> Path:
    """An agent with a declared database, a declared one that's missing, and a found one."""
    root = make_agent(tmp_path / "demo", MANIFEST)
    database(root / "outputs" / "finance" / "finance.sqlite3")
    database(root / "data" / "notes.db", "CREATE TABLE note (body TEXT);"
                                         "INSERT INTO note VALUES ('hello');")
    registry.add(root)
    return root


@pytest.fixture
def call():
    """A server on a free port; returns a helper giving (status, JSON or bytes, response)."""
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    port = srv.server_address[1]

    def request(method, path, body=None, **query):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        headers = {"Host": f"127.0.0.1:{port}", "Authorization": f"Bearer {TOKEN}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        url = f"/api/v1{path}" + (f"?{urlencode(query)}" if query else "")
        conn.request(method, url, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        kind = res.getheader("Content-Type", "")
        return res.status, (json.loads(raw) if kind == "application/json" else raw), res

    yield request
    srv.shutdown()
    srv.server_close()


def sql(call, text: str, db: str = "finance"):
    code, data, _ = call("POST", f"/agents/demo/data/{db}/query", {"sql": text})
    return code, data


# agent.toml's [data.*]


@pytest.mark.parametrize("table, message", [
    ('data = "x"', "`data` must be a table"),
    ('[data.Bad_Id]\npath = "a.db"', "invalid database"),
    ('[data.x]\ntitle = "X"', "`path` must be a non-empty string"),
    ('[data.x]\npath = ""', "`path` must be a non-empty string"),
    ('[data.x]\npath = "a.db"\nkind = "duckdb"', "unknown keys: kind"),
    ('[data.x]\npath = "../other/a.db"', "must be a file in the agent's folder"),
    ('[data.x]\npath = "/etc/a.db"', "must be a file in the agent's folder"),
    ('[data.x]\npath = ".git/a.db"', "must be a file in the agent's folder"),
    ('[data.x]\npath = "."', "must be a file in the agent's folder"),
    ('[data.x]\npath = "a.db"\ntitle = 3', "`title` must be a string"),
    ('[data.x]\npath = "a.db"\ntitle = "two\\nlines"', "`title` must be one line"),
    ('[data.x]\npath = "a.db"\ndescription = 3', "`description` must be a string"),
])
def test_declarations_are_checked(tmp_path, table, message):
    root = make_agent(tmp_path / "demo", 'name = "demo"\n' + table + "\n")
    with pytest.raises(AgentError, match=message):
        manifest.load(root)


def test_declarations_load(tmp_path):
    root = make_agent(tmp_path / "demo", MANIFEST.replace(
        '"outputs/missing.db"', json.dumps(str(tmp_path / "demo" / "sub" / ".." / "x.db"))))
    agent = manifest.load(root)
    assert agent.data == {
        "finance": {"path": "outputs/finance/finance.sqlite3", "title": "Finance",
                    "description": "Where the money went"},
        "gone": {"path": "x.db", "title": "", "description": ""},  # absolute, inside: relative
    }
    assert manifest.load(make_agent(tmp_path / "plain")).data == {}


# Which databases


def test_listing(call, agent):
    code, data, _ = call("GET", "/agents/demo/data")
    assert code == 200
    by_id = {d["id"]: d for d in data["databases"]}
    assert [d["id"] for d in data["databases"]] == ["finance", "gone", "notes"]
    finance = by_id["finance"]
    assert finance["title"] == "Finance" and finance["description"] == "Where the money went"
    assert finance["origin"] == "declared" and finance["exists"] is True
    assert finance["path"] == "outputs/finance/finance.sqlite3"
    assert finance["tables"] == 2 and finance["error"] is None  # items and big; no sqlite_*
    assert finance["size"] == (agent / finance["path"]).stat().st_size
    assert finance["mtime"].endswith("+00:00")
    assert by_id["gone"] == {"id": "gone", "title": "gone", "description": "",
                             "path": "outputs/missing.db", "origin": "declared",
                             "kind": "sqlite",
                             "exists": False, "size": None, "mtime": None, "tables": None,
                             "error": None}
    assert not (agent / "outputs" / "missing.db").exists()  # never created
    notes = by_id["notes"]
    assert notes["origin"] == "found" and notes["path"] == "data/notes.db"
    assert notes["title"] == "notes" and notes["tables"] == 1


def test_found_by_header_not_extension(call, agent):
    folder = agent / "data"
    database(folder / "Finance 2025.bin")  # any name, if its header says SQLite
    (folder / "fake.db").write_text("not a database")
    (folder / "empty.sqlite").write_bytes(b"")
    for side in ("-wal", "-shm", "-journal"):  # SQLite's own files, even with the header
        (folder / f"notes.db{side}").write_bytes(databases.HEADER + bytes(84))
    database(folder / "nested" / "deep.db")  # only files directly in data/
    database(folder / "notes.sqlite")  # the same id as notes.db: numbered
    code, data, _ = call("GET", "/agents/demo/data")
    found = [(d["id"], d["path"]) for d in data["databases"] if d["origin"] == "found"]
    assert found == [("finance-2025", "data/Finance 2025.bin"), ("notes", "data/notes.db"),
                     ("notes-2", "data/notes.sqlite")]
    assert next(d for d in data["databases"] if d["id"] == "finance-2025")["title"] \
        == "Finance 2025"


def test_a_declared_file_in_data_is_listed_once(tmp_path, call):
    root = make_agent(tmp_path / "demo", 'name = "demo"\n[data.finance]\npath = "data/notes.db"'
                                         '\ntitle = "Notes"\n')
    database(root / "data" / "notes.db")
    database(root / "data" / "other.db")
    registry.add(root)
    code, data, _ = call("GET", "/agents/demo/data")
    assert [(d["id"], d["origin"], d["title"]) for d in data["databases"]] \
        == [("finance", "declared", "Notes"), ("other", "found", "other")]


def test_a_found_id_never_takes_a_declared_one(tmp_path, call):
    root = make_agent(tmp_path / "demo", 'name = "demo"\n[data.notes]\npath = "x/notes.db"\n')
    database(root / "x" / "notes.db")
    database(root / "data" / "notes.db")
    registry.add(root)
    code, data, _ = call("GET", "/agents/demo/data")
    assert [(d["id"], d["path"]) for d in data["databases"]] \
        == [("notes", "x/notes.db"), ("notes-2", "data/notes.db")]


def test_paths_follow_the_raw_rules(tmp_path, call):
    outside = database(tmp_path / "outside" / "secret.db")
    root = make_agent(tmp_path / "demo", 'name = "demo"\n[data.out]\npath = "link.db"\n'
                                         '[data.hard]\npath = "hard.db"\n')
    root.joinpath("link.db").symlink_to(outside)
    (root / "data").mkdir()
    (root / "data" / "away.db").symlink_to(outside)
    database(root / "hard.db")
    os.link(root / "hard.db", tmp_path / "outside" / "hard-copy.db")
    registry.add(root)
    code, data, _ = call("GET", "/agents/demo/data")
    by_id = {d["id"]: d for d in data["databases"]}
    assert set(by_id) == {"out", "hard"}  # data/away.db leads out: not found
    assert "isn't in demo's folder" in by_id["out"]["error"]
    assert by_id["out"]["size"] is None and by_id["out"]["tables"] is None
    assert "other hard links" in by_id["hard"]["error"]
    code, data, _ = call("GET", "/agents/demo/data/out/tables")
    assert code == 403 and data["reason"] == "outside" and str(tmp_path) not in data["error"]
    code, data, _ = call("GET", "/agents/demo/data/hard/rows", table="items")
    assert code == 403 and data["reason"] == "linked"
    code, data, _ = call("GET", "/agents/demo/data/out/download")
    assert code == 403


def test_a_data_folder_that_leads_out_is_ignored(tmp_path, call):
    database(tmp_path / "outside" / "secret.db")
    root = make_agent(tmp_path / "demo", 'name = "demo"\n')
    (root / "data").symlink_to(tmp_path / "outside")
    registry.add(root)
    assert call("GET", "/agents/demo/data")[1] == {"databases": []}


def test_missing_and_unknown(call, agent):
    for route in ("tables", "rows?table=items", "download"):
        code, data, _ = call("GET", f"/agents/demo/data/gone/{route}")
        assert code == 404 and data["reason"] == "missing", route
        code, data, _ = call("GET", f"/agents/demo/data/nope/{route}")
        assert code == 404 and data["error"] == "demo has no database 'nope'", route
    assert sql(call, "SELECT 1", "gone")[0] == 404
    assert not (agent / "outputs" / "missing.db").exists()
    assert call("GET", "/agents/ghost/data")[0] == 404
    assert call("GET", "/agents/demo/data/finance/other")[0] == 404


def test_a_file_that_isnt_a_database(tmp_path, call):
    root = make_agent(tmp_path / "demo", 'name = "demo"\n[data.text]\npath = "notes.txt"\n')
    (root / "notes.txt").write_text("hello")
    registry.add(root)
    listed = call("GET", "/agents/demo/data")[1]["databases"][0]
    assert listed["exists"] is True and listed["error"] == "notes.txt isn't an SQLite database"
    code, data, _ = call("GET", "/agents/demo/data/text/tables")
    assert code == 422 and data == {"error": "notes.txt isn't an SQLite database",
                                    "reason": "unreadable"}


# Browsing


def test_tables(call, agent):
    code, data, _ = call("GET", "/agents/demo/data/finance/tables")
    assert code == 200
    assert data == {"tables": [
        {"name": "items", "kind": "table", "rows": 5, "columns": [
            {"name": "id", "type": "INTEGER"}, {"name": "name", "type": "TEXT"},
            {"name": "amount", "type": "REAL"}, {"name": "note", "type": "VARCHAR(20)"},
            {"name": "data", "type": "BLOB"}, {"name": "misc", "type": ""}]},
        {"name": "big", "kind": "view", "rows": 3, "columns": [
            {"name": "name", "type": "TEXT"}, {"name": "amount", "type": "REAL"}]},
    ]}


def test_a_slow_count_is_null(call, agent, monkeypatch):
    database(agent / "data" / "slow.db", "CREATE VIEW slow AS WITH RECURSIVE r(n) AS "
             "(SELECT 1 UNION ALL SELECT n + 1 FROM r) SELECT n FROM r;")
    monkeypatch.setattr(databases, "COUNT_TIME", 0.2)
    code, data, _ = call("GET", "/agents/demo/data/slow/tables")
    assert code == 200 and data["tables"][0]["rows"] is None


def test_rows_values(call, agent):
    code, data, _ = call("GET", "/agents/demo/data/finance/rows", table="items")
    assert code == 200 and data["total"] == 5
    assert data["columns"] == ["id", "name", "amount", "note", "data", "misc"]
    assert data["rows"][0] == [1, "Coffee", 3.5, "morning", {"blob": 3}, 1]
    assert data["rows"][2] == [3, "coffee beans", 12.25, None, None, None]


def test_rows_sort_filter_and_pages(call, agent):
    def page(**query):
        code, data, _ = call("GET", "/agents/demo/data/finance/rows", table="items", **query)
        assert code == 200, data
        return [r[1] for r in data["rows"]], data["total"]

    assert page(sort="amount") == (["Tea", "Coffee", "coffee beans", "Books", "Rent"], 5)
    assert page(sort="amount", desc=1, limit=2) == (["Rent", "Books"], 5)
    assert page(sort="amount", desc=1, limit=2, offset=2) == (["coffee beans", "Coffee"], 5)
    assert page(sort="amount", offset=10) == ([], 5)
    assert page(filter="COFFEE", sort="id") == (["Coffee", "coffee beans"], 2)  # any case
    assert page(filter="%") == (["Books"], 1)  # % and _ are plain characters
    assert page(filter="_") == (["Tea"], 1)
    assert page(filter="50% off") == (["Books"], 1)
    assert page(filter="month") == (["Rent"], 1)  # text columns: note too
    assert page(filter="x") == (["Books"], 1)  # an untyped column may hold text
    assert page(filter="42") == ([], 0)  # REAL columns aren't searched
    code, data, _ = call("GET", "/agents/demo/data/finance/rows", table="big", sort="amount")
    assert data["rows"] == [["coffee beans", 12.25], ["Books", 42.0], ["Rent", 900.0]]


@pytest.mark.parametrize("query, code, error", [
    ({}, 400, "pass the table's name as `table`"),
    ({"table": "nope"}, 404, "finance has no table 'nope'"),
    ({"table": "ITEMS"}, 404, "finance has no table 'ITEMS'"),
    ({"table": "sqlite_sequence"}, 404, "finance has no table 'sqlite_sequence'"),
    ({"table": "items", "sort": "nope"}, 400, "items has no column 'nope'"),
    ({"table": "items", "limit": 501}, 400, "`limit` must be from 1 to 500"),
    ({"table": "items", "limit": 0}, 400, "`limit` must be from 1 to 500"),
    ({"table": "items", "offset": -1}, 400, "`offset` must be from 0 to 1000000000"),
    ({"table": "items", "desc": "yes"}, 400, "`desc` must be a whole number"),
])
def test_rows_bad_arguments(call, agent, query, code, error):
    got, data, _ = call("GET", "/agents/demo/data/finance/rows", **query)
    assert (got, data["error"]) == (code, error)


def test_names_are_never_sql(call, agent):
    file = agent / "outputs" / "finance" / "finance.sqlite3"
    before = digest(file)
    for query in ({"table": 'items"; DROP TABLE items; --'},
                  {"table": "items; DROP TABLE items"},
                  {"table": "items", "sort": 'name"; DROP TABLE items; --'},
                  {"table": "items", "sort": "1"},
                  {"table": "items", "sort": "(SELECT 1)"}):
        code, data, _ = call("GET", "/agents/demo/data/finance/rows", **query)
        assert code in (400, 404), query
    code, data, _ = call("GET", "/agents/demo/data/finance/rows", table="items",
                         filter="' OR 1=1 --")
    assert code == 200 and data["rows"] == [] and data["total"] == 0
    assert digest(file) == before
    assert call("GET", "/agents/demo/data/finance/rows", table="items")[1]["total"] == 5


def test_names_with_quotes_are_quoted(call, agent):
    database(agent / "data" / "odd.db", 'CREATE TABLE "we""ird table" ("co""l" TEXT, "x y");'
             """INSERT INTO "we""ird table" VALUES ('b', 1), ('a', 2);""")
    code, data, _ = call("GET", "/agents/demo/data/odd/rows", table='we"ird table',
                         sort='co"l')
    assert code == 200, data
    assert data == {"columns": ['co"l', "x y"], "rows": [["a", 2], ["b", 1]], "total": 2}


# Queries


def test_query(call, agent):
    code, data = sql(call, "SELECT name, amount FROM items WHERE amount > 10 ORDER BY name")
    assert code == 200
    assert data["columns"] == ["name", "amount"] and data["truncated"] is False
    assert data["rows"] == [["Books", 42.0], ["Rent", 900.0], ["coffee beans", 12.25]]
    assert isinstance(data["ms"], int)
    assert sql(call, "  -- a comment\n/* another */ SELECT 1 AS one;")[1]["rows"] == [[1]]
    assert sql(call, "SELECT * FROM (SELECT 1)")[1]["rows"] == [[1]]
    assert sql(call, "VALUES (1, 'a')")[1]["rows"] == [[1, "a"]]
    assert sql(call, "WITH t AS (SELECT 2) SELECT * FROM t")[1]["rows"] == [[2]]
    assert sql(call, "SELECT 9e999, -9e999, x'00ff'")[1]["rows"] \
        == [["Infinity", "-Infinity", {"blob": 2}]]
    assert sql(call, "SELECT CAST(x'ff' AS TEXT)")[1]["rows"] == [["\ufffd"]]


def test_reading_pragmas_run(call, agent):
    code, data = sql(call, "PRAGMA table_info(items)")
    assert code == 200 and [r[1] for r in data["rows"]][:2] == ["id", "name"]
    assert sql(call, "SELECT name FROM pragma_table_info('big')")[1]["rows"] \
        == [["name"], ["amount"]]
    assert sql(call, "PRAGMA user_version")[1]["rows"] == [[0]]


def test_sql_errors(call, agent):
    assert sql(call, "SELECT * FROM nope") == (400, {"error": "no such table: nope"})
    assert sql(call, "SELEC 1")[0] == 400
    assert sql(call, "SELECT ?")[0] == 400  # no parameters to bind
    for body in ({}, {"sql": ""}, {"sql": "   "}, {"sql": 3}):
        code, data, _ = call("POST", "/agents/demo/data/finance/query", body)
        assert (code, data) == (400, {"error": "send the query as `sql`"})


@pytest.mark.parametrize("statement", [
    "INSERT INTO items (name) VALUES ('x')",
    "UPDATE items SET amount = 0",
    "DELETE FROM items",
    "DROP TABLE items",
    "DROP VIEW big",
    "CREATE TABLE t (a)",
    "CREATE INDEX i ON items (name)",
    "CREATE TEMP TABLE t (a)",
    "ALTER TABLE items ADD COLUMN b",
    "REPLACE INTO items (id, name) VALUES (1, 'x')",
    "ATTACH 'other.db' AS other",
    "ATTACH 'file:other.db?mode=rwc' AS other",
    "DETACH main",
    "PRAGMA user_version = 5",
    "PRAGMA query_only = OFF",
    "PRAGMA journal_mode = DELETE",
    "PRAGMA writable_schema = ON",
    "PRAGMA database_list",
    "SELECT load_extension('evil')",
    "SELECT name FROM items WHERE load_extension('evil') IS NULL",
    "SELECT 1; DELETE FROM items",
    "SELECT 1; SELECT 2",
    "WITH x AS (SELECT 1) INSERT INTO items (name) SELECT * FROM x",
    "WITH x AS (SELECT 1) DELETE FROM items",
    "VACUUM",
    "VACUUM INTO 'copy.db'",
    "REINDEX",
    "ANALYZE",
    "BEGIN",
    "BEGIN IMMEDIATE",
    "SAVEPOINT a",
    "/* SELECT */ DELETE FROM items",
    "EXPLAIN DELETE FROM items",
    "-- SELECT\nDROP TABLE items",
])
def test_writing_is_refused(call, agent, statement, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # where a relative ATTACH or VACUUM INTO would write
    file = agent / "outputs" / "finance" / "finance.sqlite3"
    before, files = digest(file), sorted(p.name for p in file.parent.iterdir())
    cwd = sorted(os.listdir())
    assert sql(call, statement) == (400, REFUSED)
    assert digest(file) == before
    assert sorted(p.name for p in file.parent.iterdir()) == files  # no -journal, no copy
    assert sorted(os.listdir()) == cwd  # ATTACH and VACUUM INTO make nothing here either
    assert sql(call, "SELECT count(*) FROM items")[1]["rows"] == [[5]]


def test_writes_fail_even_past_the_authorizer(agent, monkeypatch):
    """`mode=ro` and `query_only` stand on their own: with an authorizer that allows
    everything, a write still fails, and is still answered as refused."""
    monkeypatch.setattr(databases, "_authorize", lambda *args: sqlite3.SQLITE_OK)
    loaded = registry.get("demo")
    with pytest.raises(databases.Refused):
        databases.query(loaded, "finance", "DELETE FROM items")
    with pytest.raises(databases.Refused):
        databases.query(loaded, "finance", "WITH x AS (SELECT 1) DELETE FROM items")
    entry = databases._entry(loaded, "finance")
    with databases._open(loaded, entry) as conn:
        conn.set_authorizer(None)
        conn.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM items")
    assert databases.query(loaded, "finance", "SELECT count(*) FROM items")["rows"] == [[5]]


def test_rows_stop_at_the_cap(call, agent):
    code, data = sql(call, "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r "
                     "WHERE n < 5000) SELECT n FROM r")
    assert code == 200 and data["truncated"] is True
    assert len(data["rows"]) == 1000 and data["rows"][-1] == [1000]
    code, data = sql(call, "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r "
                     "WHERE n < 1000) SELECT n FROM r")
    assert len(data["rows"]) == 1000 and data["truncated"] is False


def test_a_long_query_is_stopped(call, agent, monkeypatch):
    monkeypatch.setattr(databases, "TIMEOUT", 0.3)
    code, data = sql(call, "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
                     "SELECT count(*) FROM r")
    assert code == 400
    assert data == {"error": "The query ran longer than 0.3 seconds and was stopped.",
                    "timeout": True}
    assert sql(call, "SELECT 1")[1]["rows"] == [[1]]


# WAL databases and downloads


def wal_database(path: Path) -> sqlite3.Connection:
    """A WAL database with rows only in its -wal file, and the writer still open."""
    database(path)
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("INSERT INTO items (name, amount) VALUES ('Fresh', 1.0)")
    writer.commit()
    return writer


def test_wal_while_being_written(call, agent):
    writer = wal_database(agent / "data" / "live.db")
    try:
        assert Path(f"{agent}/data/live.db-wal").stat().st_size > 0
        code, data, _ = call("GET", "/agents/demo/data/live/rows", table="items", sort="id",
                             desc=1, limit=1)
        assert code == 200 and data["rows"][0][1] == "Fresh" and data["total"] == 6
        assert sql(call, "DELETE FROM items", "live") == (400, REFUSED)
        writer.execute("INSERT INTO items (name) VALUES ('Fresher')")
        writer.commit()
        assert sql(call, "SELECT count(*) FROM items", "live")[1]["rows"] == [[7]]
    finally:
        writer.close()


def test_wal_at_rest_makes_no_files(call, agent):
    wal_database(agent / "data" / "rest.db").close()  # checkpoints and removes the -wal
    folder = agent / "data"
    before = sorted(os.listdir(folder))
    assert "rest.db-wal" not in before
    assert sql(call, "SELECT count(*) FROM items", "rest")[1]["rows"] == [[6]]
    assert call("GET", "/agents/demo/data/rest/tables")[0] == 200
    assert call("GET", "/agents/demo/data")[0] == 200
    assert sorted(os.listdir(folder)) == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only folder")
def test_wal_in_a_read_only_folder(call, agent):
    folder = agent / "locked"
    wal_database(folder / "ro.db").close()
    (agent / "agent.toml").write_text(MANIFEST + '[data.ro]\npath = "locked/ro.db"\n')
    folder.chmod(0o555)
    try:
        assert sql(call, "SELECT count(*) FROM items", "ro")[1]["rows"] == [[6]]
    finally:
        folder.chmod(0o755)


def test_download(call, agent, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    writer = wal_database(agent / "data" / "live.db")
    try:
        code, body, res = call("GET", "/agents/demo/data/live/download")
    finally:
        writer.close()
    assert code == 200
    assert res.getheader("Content-Disposition").startswith('attachment; filename="live.db"')
    assert int(res.getheader("Content-Length")) == len(body)
    copy = tmp_path / "copy.db"
    copy.write_bytes(body)
    conn = sqlite3.connect(copy)
    assert conn.execute("SELECT name FROM items ORDER BY id DESC LIMIT 1").fetchone() \
        == ("Fresh",)  # the -wal's rows are in it
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    conn.close()
    assert list(scratch.iterdir()) == []  # the temporary copy is gone

    code, body, res = call("GET", "/agents/demo/data/finance/download")
    assert code == 200 and 'filename="finance.sqlite3"' in res.getheader("Content-Disposition")

