"""`tlon serve`'s backup routes, and `tlon backup`."""

import http.client
import io
import json
import re
import sys
import threading
import time

import pytest

from tests.test_backups import agent, connect, database, disk, kept, rows, script
from tests.test_cli import make_agent
from tlon import backups, cli, recovery, registry, server, status

TOKEN = "secret-token"


@pytest.fixture
def api():
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(method, path, body=None, header=True):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=60)
        headers = {"Authorization": f"Bearer {TOKEN}"} if header else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        conn.request(method, f"/api/v1{path}", body, headers)
        res = conn.getresponse()
        return res.status, json.loads(res.read())

    yield call
    srv.shutdown()
    srv.server_close()


def idle(api) -> dict:
    end = time.monotonic() + 30
    while time.monotonic() < end:
        _, data = api("GET", "/backups")
        if data["state"] != "running":
            return data
        time.sleep(0.05)
    raise AssertionError("still running")


def test_off(tmp_path, api):
    agent(tmp_path)
    agent(tmp_path, "secret", "private")
    code, data = api("GET", "/backups")
    assert code == 200
    assert {k: v for k, v in data.items() if k != "agents"} == {
        "place": None, "state": "off", "bytes": data["bytes"], "error": None, "keep": 7,
        "new_agents": True, "time": "03:00", "next": None, "has_key": False}
    assert [(a["name"], a["on"], a["private"], a["databases"], a["files"])
            for a in data["agents"]] == [("ledger", True, False, 1, 2),
                                         ("secret", False, True, 1, 2)]
    assert set(data["agents"][0]) == {
        "name", "title", "on", "private", "databases", "files", "bytes", "encrypted",
        "plain_copies", "last_ok", "last_try", "error", "running"}
    for method, path, body in (("POST", "/backups/run", {}),
                               ("GET", "/backups/agents/ledger/copies", None)):
        code, data = api(method, path, body)
        assert (code, data["reason"]) == (409, "off")


def test_hf_connect_run_and_restore(tmp_path, api, hf):
    root = agent(tmp_path)
    agent(tmp_path, "diary")
    assert api("GET", "/backups/hf") == (200, {
        "installed": True, "signed_in": True, "user": "you",
        "install": "uv tool install huggingface_hub", "login": "hf auth login"})
    code, data = api("PUT", "/backups", {"place": {"kind": "hf", "to": ""},
                                         "agents": {"ledger": True, "diary": False}})
    assert code == 200, data
    assert data["place"] == {"kind": "hf", "to": "hf://buckets/you/tlon-backups",
                             "command": None, "restore_command": None,
                             "url": "https://huggingface.co/buckets/you/tlon-backups",
                             "machine": data["place"]["machine"]}
    data = idle(api)  # it started by itself
    assert data["state"] == "ok" and data["next"] and data["agents"][1]["last_ok"]
    assert {f.split("/")[0] for f in kept(hf.bucket)} == {"ledger"}
    assert api("POST", "/backups/run", {"agents": ["diary"]})[1]["reason"] == "off"
    assert api("PUT", "/backups", {"agents": {"diary": True}})[0] == 200  # its first one too
    assert idle(api)["agents"][0]["last_ok"]
    assert api("POST", "/backups/run", {}) == (202, {})
    idle(api)
    _, found = api("GET", "/backups/agents/ledger/copies")
    copy = found["databases"][0]["copies"][0]
    assert len(found["databases"][0]["copies"]) == 2
    assert set(copy) == {"id", "at", "size", "tables", "encrypted"}
    assert found["machines"] == [found["machine"]] and found["files"]["count"] == 2
    database(root / "data/ledger.sqlite3", 2)
    code, look = api("POST", "/backups/agents/ledger/look",
                     {"database": "ledger", "copy": copy["id"]})
    assert code == 200
    base = f"/backups/looks/{look['look']}"
    assert api("GET", f"{base}/tables")[1]["tables"][0]["rows"] == 3
    assert api("GET", f"{base}/rows?table=entries&limit=1")[1]["total"] == 3
    assert api("POST", f"{base}/query", {"sql": "SELECT max(n) FROM entries"})[1]["rows"] == [[2]]
    assert api("POST", f"{base}/query", {"sql": "DROP TABLE entries"})[1]["refused"] is True
    assert api("DELETE", base) == (200, {})
    assert api("GET", f"{base}/tables")[0] == 404
    assert api("POST", "/backups/agents/ledger/restore",
               {"database": "ledger", "copy": copy["id"]}) \
        == (200, {"kept": "data/ledger.before-restore.sqlite3"})
    assert rows(root / "data/ledger.sqlite3") == 3
    (root / "outputs/report.txt").unlink()
    assert api("POST", "/backups/agents/ledger/restore", {"files": True}) \
        == (200, {"restored": 1, "different": 0})
    assert api("DELETE", "/backups/place")[1]["state"] == "off"
    assert "ledger/index.json" in {f.relative_to(hf.bucket / found["machine"]).as_posix()
                                   for f in hf.bucket.rglob("*")}  # the copies stay


def test_the_key(tmp_path, api):
    agent(tmp_path, "diary", "private")
    connect(disk(tmp_path))
    assert api("GET", "/backups/key") == (200, {"key": None})
    code, data = api("PUT", "/backups", {"agents": {"diary": True}})
    assert (code, data["reason"]) == (409, "key")
    assert api("PUT", "/backups/key", {"key": "ABCD"})[1]["reason"] == "typo"
    mine = recovery.new()
    assert api("PUT", "/backups/key", {"key": mine.lower()}) == (200, {"key": mine})
    assert api("POST", "/backups/key", {}) == api("GET", "/backups/key") == (200, {"key": mine})
    other = recovery.new()
    code, data = api("PUT", "/backups/key", {"key": other})
    assert (code, data["reason"]) == (409, "other_key") and other not in data["error"]
    assert api("PUT", "/backups/key", {"key": other, "machine": "old-mac"})[0] == 200
    assert api("PUT", "/backups/key", {"key": other, "machine": "../x"})[0] == 400
    assert api("GET", f"/backups/key?token={TOKEN}", header=False)[0] == 401
    assert api("PUT", "/backups", {"agents": {"diary": True}})[0] == 200
    assert idle(api)["agents"][0]["encrypted"] is True


def test_errors_are_sentences(tmp_path, api, hf):
    agent(tmp_path)
    hf.set(private=False)
    code, data = api("PUT", "/backups", {"place": {"kind": "hf", "to": "you/x"}})
    assert (code, data["reason"]) == (400, "public")
    assert data["error"].startswith("The bucket isn't private, so nothing was sent. Make it")
    hf.set()
    connect({"kind": "hf", "to": ""}, "ledger")
    hf.set(fail={"info": "401 Unauthorized"})
    backups.run()
    _, data = api("GET", "/backups")
    assert data["state"] == "failing" and data["error"] == data["agents"][0]["error"]
    assert data["error"]["kind"] == "auth" and data["error"]["since"]
    assert data["error"]["message"].startswith("Hugging Face refused the sign-in. Sign in again")
    assert api("PUT", "/backups", {"place": {"kind": "folder", "to": "/no/such"}})[1][
        "reason"] == "missing"
    assert api("PUT", "/backups", {"keep": 0})[1]["reason"] == "bad_args"
    assert api("GET", "/backups/agents/nobody/copies")[0] == 404
    connect({**script(tmp_path), "restore_command": None}, "ledger")
    code, data = api("GET", "/backups/agents/ledger/copies")
    assert (code, data["reason"]) == (409, "manual")


def test_an_agent_says_when_its_backup_is_failing(tmp_path, monkeypatch):
    agent(tmp_path)
    assert status.collect("ledger")["agents"][0]["backup"] is None
    connect(disk(tmp_path), "ledger")
    backups.run()
    seen = status.collect("ledger")["agents"][0]
    assert seen["backup"] == {"failing": False, "since": None}
    with backups._update() as data:
        data["agents"]["ledger"]["last_ok"] = "2026-01-02T03:00:00+00:00"
    seen = status.collect("ledger")["agents"][0]
    assert seen["backup"] == {"failing": True, "since": "2026-01-02T03:00:00+00:00"}
    assert "backup failing since 2026-01-02; see `tlon backup status`" in seen["problems"]


def test_private_is_a_setting_of_every_agent(tmp_path, api):
    for harness in ("tau", "pi"):
        root = make_agent(tmp_path / harness,
                          f'# mine\nname = "{harness}"\nharness = "{harness}"\n')
        registry.add(root)
        path = f"/agents/{harness}/settings"
        _, data = api("GET", path)
        assert data["private"] is False
        code, data = api("PUT", path, {"base": data["hash"], "private": True})
        assert code == 200, data
        assert registry.get(harness).private is True
        text = (root / "agent.toml").read_text()
        assert text.startswith("# mine\n") and "private = true\n" in text
        _, data = api("PUT", path, {"base": data["hash"], "private": False})
        assert "private" not in (root / "agent.toml").read_text()
        code, data = api("PUT", path, {"base": data["hash"], "private": "yes"})
        assert code == 400


# The command


def tlon(capsys, *args, code=0) -> str:
    assert cli.main(["backup", *args]) == code
    out = capsys.readouterr()
    return out.out + out.err


def test_cli(tmp_path, capsys, monkeypatch):
    root = agent(tmp_path)
    agent(tmp_path, "diary", "private")
    place = disk(tmp_path)["to"]
    assert "backups are off" in tlon(capsys, "status")
    assert "aren't set up" in tlon(capsys, code=1)
    assert "--agents" in tlon(capsys, "connect", place, "--yes", code=1)
    out = tlon(capsys, "connect", place, "--yes", "--all", "--keep", "3")
    assert re.search(r"diary +off \(private\)", out) and "ledger: backed up" in out
    assert {f.split("/")[0] for f in kept(tmp_path / "disk")} == {"ledger"}
    assert "keeps 3 days" in tlon(capsys, "status")
    assert json.loads(tlon(capsys, "status", "--json"))["state"] == "ok"
    assert "tlon backup key" in tlon(capsys, "on", "diary", code=1)
    key = tlon(capsys, "key").split()[0]
    assert recovery.check(key) == recovery.get()
    assert "encrypted" in tlon(capsys, "on", "diary")
    assert "ledger: backed up" in tlon(capsys, "--agent", "ledger")
    out = tlon(capsys, "copies", "ledger")
    assert len(re.findall(r"^ledger +\d{8}T\d{6}Z", out, re.M)) == 2 and "2 files" in out
    database(root / "data/ledger.sqlite3", 4)
    (root / "outputs/report.txt").unlink()
    assert "this needs a yes" in tlon(capsys, "restore", "ledger", code=1)
    out = tlon(capsys, "restore", "ledger", "-y")
    assert "the one before is data/ledger.before-restore.sqlite3" in out
    assert "files: 1 put back, 0 different ones left" in out
    assert rows(root / "data/ledger.sqlite3") == 3
    assert "backup off" in tlon(capsys, "off", "ledger")
    assert "copies stay in" in tlon(capsys, "disconnect")
    assert "already off" in tlon(capsys, "disconnect")


def test_cli_asks(tmp_path, capsys, monkeypatch):
    agent(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda question: "")
    assert "nothing changed" in tlon(capsys, "connect", disk(tmp_path)["to"], code=1)
    assert backups.read()["place"] is None
    monkeypatch.setattr("builtins.input", lambda question: "y")
    tlon(capsys, "connect", disk(tmp_path)["to"])
    monkeypatch.setattr("builtins.input", lambda question: "n")
    assert "nothing changed" in tlon(capsys, "restore", "ledger", code=1)


def test_cli_takes_a_key_from_stdin(capsys, monkeypatch):
    key = recovery.new()
    monkeypatch.setattr(sys, "stdin", io.StringIO(key + "\n"))
    assert key not in tlon(capsys, "key", "--machine", "old-mac")
    assert recovery.get("old-mac") == key and recovery.get() is None
