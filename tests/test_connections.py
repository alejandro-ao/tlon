"""An agent's Postgres databases (`connections.py`, `vault.py`): connecting one through the API,
browsing it read-only, and who gets its address."""

import json
import os
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.pg import PASSWORD, READER
from tests.test_cli import make_agent
from tests.test_databases import call  # noqa: F401  (a fixture)
from tlon import (
    AgentError,
    backups,
    cli,
    connections,
    databases,
    manifest,
    paths,
    postgres,
    registry,
    vault,
)

DECLARED = """name = "demo"
[data.crm]
title = "Customers"
url = "secret:CRM_DATABASE_URL"
"""


def git(*args) -> str:
    return subprocess.run(["git", "-C", str(paths.home()), *args], check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture
def agent() -> Path:
    """An agent in the tlon home, committed."""
    root = paths.home() / "agents" / "demo"
    make_agent(root, 'name = "demo"\ntitle = "Demo"  # mine\n\n[look]\ncolor = "teal"\n')
    git("add", "-A")
    git("commit", "-qm", "demo")
    return root


def stored() -> str:
    file = Path(os.environ["FAKE_KEYCHAIN"])
    return file.read_text() if file.exists() else ""


# agent.toml


@pytest.mark.parametrize("lines, words", [
    ('url = "postgres://me:pw@h/crm"', "must name a secret, never hold the address"),
    ('url = "secret:PATH"', "must name a secret"),
    ('url = "secret:ANTHROPIC_BASE_URL"', "must name a secret"),
    ('url = "secret:CRM_DATABASE_URL"\npath = "a.db"', "either `path`"),
    ('read_url = "secret:CRM_DATABASE_READ_URL"', "need a `url` too"),
    ('url = "secret:CRM_DATABASE_URL"\nread_url = "secret:CRM_DATABASE_URL"', "different"),
    ('url = "secret:CRM_DATABASE_URL"\ncertificate = "checked"', 'can only be "unchecked"'),
    ('url = "secret:CRM_DATABASE_URL"\ncertificate = true', 'can only be "unchecked"'),
    ('path = "a.db"\ncertificate = "unchecked"', "are for a server"),
    ('certificate = "unchecked"', "need a `url` too"),
])
def test_a_bad_declaration(tmp_path, lines, words):
    with pytest.raises(AgentError, match=".*") as caught:
        manifest.load(make_agent(tmp_path / "a", f'name = "a"\n[data.crm]\n{lines}\n'))
    assert words in str(caught.value) and "pw@h" not in str(caught.value)


# Secrets


@pytest.fixture(params=["keychain", "file"])
def store(request, monkeypatch):
    if request.param == "file":
        monkeypatch.delenv("TLON_SECURITY")
        monkeypatch.setattr(sys, "platform", "linux")
    return request.param


def test_secrets_belong_to_one_agent(store):
    value = postgres.Address.parse(f"postgres://me:{PASSWORD}\"$'\\;@h/crm").url()
    vault.put("demo", "CRM_DATABASE_URL", value)
    vault.put("other", "CRM_DATABASE_URL", "postgresql://o@h/o")
    assert vault.get("demo", "CRM_DATABASE_URL") == value
    vault.forget("demo", "CRM_DATABASE_URL")
    vault.forget("demo", "CRM_DATABASE_URL")
    assert vault.get("demo", "CRM_DATABASE_URL") is None
    assert vault.get("other", "CRM_DATABASE_URL") == "postgresql://o@h/o"
    with pytest.raises(ValueError):
        vault.put("demo", "CRM_DATABASE_URL", 'a" -A "b')
    if store == "file":
        assert vault._file().stat().st_mode & 0o777 == 0o600
        assert not vault._file().is_relative_to(paths.home())
    else:
        calls = (Path(os.environ["FAKE_KEYCHAIN"]).parent / "calls").read_text()
        assert "postgresql" not in calls  # never on a command line


def test_a_line_security_would_cut_is_never_sent(monkeypatch):
    with pytest.raises(vault.Locked, match="too long"):
        vault.put("demo", "CRM_DATABASE_URL", "x" * vault.MAX_LINE)
    assert not (Path(os.environ["FAKE_KEYCHAIN"]).parent / "calls").exists()


def test_a_locked_keychain_isnt_an_empty_one(tmp_path):
    vault.put("demo", "CRM_DATABASE_URL", "postgresql://me@h/crm")
    Path(os.environ["FAKE_KEYCHAIN"]).with_name("locked").touch()
    with pytest.raises(vault.Locked):
        vault.get("demo", "CRM_DATABASE_URL")
    # A run goes on without it.
    agent = manifest.load(make_agent(tmp_path / "demo", DECLARED))
    assert connections.environ(agent, {"A": "1"}) == {"A": "1"}


def test_the_agent_gets_its_addresses_and_no_other_agents(tmp_path):
    vault.put("demo", "CRM_DATABASE_URL", "postgresql://me@h/crm")
    vault.put("other", "SHOP_DATABASE_URL", "postgresql://o@h/shop")
    demo = manifest.load(make_agent(tmp_path / "demo", DECLARED))
    other = manifest.load(make_agent(tmp_path / "other", DECLARED.replace("demo", "other")
                                     + '[data.shop]\nurl = "secret:SHOP_DATABASE_URL"\n'))
    env = connections.environ(demo, {"PATH": "/bin"})
    assert env["CRM_DATABASE_URL"] == "postgresql://me@h/crm" and env["PATH"] == "/bin"
    # `tlon run other` typed by demo: not demo's.
    inner = connections.environ(other, env)
    assert "CRM_DATABASE_URL" not in inner
    assert inner["SHOP_DATABASE_URL"] == "postgresql://o@h/shop"


def test_a_run_and_an_app_get_it(tmp_path, monkeypatch):
    from tlon import apps

    root = make_agent(tmp_path / "demo", DECLARED)
    registry.add(root)
    vault.put("demo", "CRM_DATABASE_URL", "postgresql://me@h/crm")
    fake = tmp_path / "installed" / "tau"
    fake.write_text('#!/bin/sh\necho "$CRM_DATABASE_URL" > "$0.seen"\n')
    fake.chmod(0o755)
    cli.main(["run", "demo", "-p", "hi"])
    assert Path(f"{fake}.seen").read_text().strip() == "postgresql://me@h/crm"
    monkeypatch.setenv("TLON_SERVE_TOKEN", "t")
    env = apps.environ(manifest.load(root), 1234)
    assert env["CRM_DATABASE_URL"] == "postgresql://me@h/crm" and "TLON_SERVE_TOKEN" not in env


# Connecting


def test_connect_browse_update_and_disconnect(agent, call, pg):  # noqa: F811
    code, tried, _ = call("POST", "/agents/demo/data/test", {"url": pg.url()})
    assert code == 200 and tried["tables"] == 3 and tried["writes"] and tried["read"] is None
    assert tried["where"] == f"localhost:{pg.port} / crm" and not stored()
    code, tried, _ = call("POST", "/agents/demo/data/test",
                          {"url": pg.url(), "read_url": pg.url(READER)})
    assert code == 200 and tried["read"]["writes"] is False

    before = (agent / "agent.toml").read_text()
    code, made, _ = call("POST", "/agents/demo/data", {
        "title": "My subscribers", "url": pg.url(), "read_url": pg.url(READER)})
    assert code == 201 and made["committed"]
    db = made["database"]
    assert (db["id"], db["status"], db["login"], db["tables"], db["kind"], db["path"]) == \
        ("my-subscribers", "ok", "read-only", 3, "postgres", "")
    text = (agent / "agent.toml").read_text()
    assert text == before + ('\n[data.my-subscribers]\ntitle = "My subscribers"\n'
                             'url = "secret:MY_SUBSCRIBERS_DATABASE_URL"\n'
                             'read_url = "secret:MY_SUBSCRIBERS_DATABASE_READ_URL"\n')
    assert git("status", "--porcelain") == ""
    assert git("log", "-1", "--format=%s").strip() == \
        "demo: connect the My subscribers database"
    quoted_password = postgres.Address.parse(pg.url()).url().split(":")[2].split("@")[0]
    assert quoted_password in stored()
    assert quoted_password not in json.dumps([made, tried]) + git("log", "-p")

    # A second one by the same name.
    code, second, _ = call("POST", "/agents/demo/data", {"title": "My subscribers",
                                                         "url": pg.url()})
    assert second["database"]["id"] == "my-subscribers-2"
    assert second["database"]["login"] == "can-write"

    # Drop the read-only address, and give it a new name.
    code, now, _ = call("PUT", "/agents/demo/data/my-subscribers",
                        {"title": "Readers", "read_url": None})
    assert code == 200 and now["database"]["login"] == "can-write"
    assert now["database"]["title"] == "Readers"
    assert vault.get("demo", "MY_SUBSCRIBERS_DATABASE_READ_URL") is None
    assert "MY_SUBSCRIBERS_DATABASE_READ_URL" not in (agent / "agent.toml").read_text()

    for id_ in ("my-subscribers", "my-subscribers-2"):
        code, gone, _ = call("DELETE", f"/agents/demo/data/{id_}")
        assert code == 200 and gone["committed"]
    assert (agent / "agent.toml").read_text().rstrip() == before.rstrip()
    assert stored() == "{}"
    assert call("GET", "/agents/demo/data")[1] == {"databases": []}


@pytest.mark.parametrize("change, field, reason", [
    ({"url": ""}, "url", "address"), ({"url": "nope"}, "url", "address"),
    ({"title": " "}, "title", "bad_args"), ({"wrong": True}, "url", "password"),
    ({"read_url": "nope"}, "read_url", "address"),
    ({"other": True}, "read_url", "address"),
])
def test_nothing_is_saved_until_it_answers(agent, call, pg, change, field, reason):  # noqa: F811
    if change.pop("wrong", False):
        change = {"url": pg.url(password="wrong-one")}
    if change.pop("other", False):
        change = {"read_url": pg.url("root", database="postgres")}
    before = (agent / "agent.toml").read_text()
    code, said, _ = call("POST", "/agents/demo/data",
                         {"title": "CRM", "url": pg.url(), **change})
    assert code in (400, 502) and (said["field"], said["reason"]) == (field, reason)
    assert PASSWORD not in json.dumps(said) and "wrong-one" not in json.dumps(said)
    assert (agent / "agent.toml").read_text() == before and not stored()


def test_an_agent_toml_that_cant_be_saved_keeps_no_address(agent, call, pg):  # noqa: F811
    file = agent / "agent.toml"
    file.write_text(file.read_text() + "# not committed\n")
    code, said, _ = call("POST", "/agents/demo/data", {"title": "CRM", "url": pg.url()})
    assert code == 409 and said["reason"] and stored() == "{}"
    assert "[data" not in file.read_text()


# Certificates that can't be verified


def trust(server, monkeypatch) -> None:
    """From now on, this machine knows the authority behind the fake servers' certificate."""
    real = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context", lambda: real(cafile=str(server.pem)))


def test_an_unverified_server_gets_nothing_until_you_accept(agent, call, elsewhere):  # noqa: F811
    server = elsewhere()
    before = (agent / "agent.toml").read_text()
    refused = {"error": "Can't tell whether localhost is the real server: its certificate is "
                        "self-signed, which anyone can make for any name.",
               "reason": "unverified", "field": "url"}
    for path, body in (("", {"title": "CRM"}), ("/test", {}), ("/reader", {}),
                       ("/reader", {"dry_run": True}), ("/test", {"accept_unverified": False})):
        # `sslmode=require` is what providers hand out: it accepts nothing.
        for query in ("", "sslmode=require"):
            code, said, _ = call("POST", f"/agents/demo/data{path}",
                                 {"url": server.url(query=query), **body})
            assert (code, said) == (400, refused)
    assert not server.logins and not stored()
    assert (agent / "agent.toml").read_text() == before

    code, tried, _ = call("POST", "/agents/demo/data/test",
                          {"url": server.url(), "accept_unverified": True})
    assert code == 200 and tried["tls"] == "unverified" and len(server.logins) == 1
    code, made, _ = call("POST", "/agents/demo/data", {
        "title": "CRM", "url": server.url(), "accept_unverified": True})
    assert code == 201 and made["database"]["tls"] == "unverified"
    assert (agent / "agent.toml").read_text() == before + (
        '\n[data.crm]\ntitle = "CRM"\nurl = "secret:CRM_DATABASE_URL"\n'
        'certificate = "unchecked"\n')
    # Browsing doesn't ask again, after a restart either.
    connections._STATES.clear()
    assert call("POST", "/agents/demo/data/crm/query", {"sql": "SELECT 42"})[1]["rows"] == [["42"]]
    assert call("POST", "/agents/demo/data/crm/check", {})[1]["status"] == "ok"
    assert call("DELETE", "/agents/demo/data/crm")[0] == 200
    assert (agent / "agent.toml").read_text().rstrip() == before.rstrip()


@pytest.mark.parametrize("mode", ["verify-ca", "verify-full"])
def test_verify_full_refuses_whatever_you_accept(agent, call, elsewhere, mode):  # noqa: F811
    server = elsewhere()
    code, said, _ = call("POST", "/agents/demo/data", {
        "title": "CRM", "url": server.url(query=f"sslmode={mode}"), "accept_unverified": True})
    assert (code, said["reason"], said["field"]) == (502, "tls", "url") and not server.logins


def test_what_wasnt_needed_isnt_saved(agent, call, elsewhere, monkeypatch):  # noqa: F811
    server = elsewhere()
    trust(server, monkeypatch)
    code, made, _ = call("POST", "/agents/demo/data", {
        "title": "CRM", "url": server.url(), "accept_unverified": True})
    assert code == 201 and made["database"]["tls"] == "verified"
    assert "certificate" not in (agent / "agent.toml").read_text()
    code, said, _ = call("POST", "/agents/demo/data/test", {"url": server.url("127.0.0.1")})
    assert code == 400 and "is for another " in said["error"] and said["reason"] == "unverified"


def test_a_server_on_this_machine_needs_no_question(agent, call, elsewhere,  # noqa: F811
                                                    monkeypatch):
    server = elsewhere()
    monkeypatch.setattr(postgres, "LOCAL", {"localhost"})
    code, made, _ = call("POST", "/agents/demo/data", {"title": "CRM", "url": server.url()})
    assert code == 201 and made["database"]["tls"] == "unverified"
    assert "certificate" not in (agent / "agent.toml").read_text()


def test_accepting_is_for_the_servers_it_was_given_for(agent, call, elsewhere):  # noqa: F811
    server, other = elsewhere(), elsewhere()

    def put(**body):
        code, said, _ = call("PUT", "/agents/demo/data/crm", body)
        return code, said.get("reason"), said.get("field")

    def saved():
        return 'certificate = "unchecked"' in (agent / "agent.toml").read_text()

    assert call("POST", "/agents/demo/data", {"title": "CRM", "url": server.url(),
                                              "accept_unverified": True})[0] == 201
    # Another password, or a read-only login on the same server: accepted already.
    assert put(url=server.url(password="another")) == (200, None, None) and saved()
    assert call("POST", "/agents/demo/data/test",
                {"id": "crm", "read_url": server.url()})[0] == 200
    assert put(read_url=server.url(password="reads")) == (200, None, None) and saved()
    # Another port, or another name: asked again, and nothing is sent there.
    kept = stored()
    assert put(url=other.url()) == (400, "unverified", "url")
    assert put(url=server.url("127.0.0.1")) == (400, "unverified", "url")
    code, said, _ = call("POST", "/agents/demo/data/test", {"id": "crm", "url": other.url()})
    assert (code, said["reason"]) == (400, "unverified")
    assert not other.logins and stored() == kept and saved()
    assert put(url=other.url(), read_url=None, accept_unverified=True) == (200, None, None)
    assert saved() and other.logins


def test_moving_to_a_server_that_checks_out_drops_it(agent, call, elsewhere,  # noqa: F811
                                                     monkeypatch):
    server = elsewhere()
    call("POST", "/agents/demo/data", {"title": "CRM", "url": server.url(),
                                       "accept_unverified": True})
    trust(server, monkeypatch)
    code, now, _ = call("PUT", "/agents/demo/data/crm", {"url": server.url()})
    assert code == 200 and now["committed"] and now["database"]["tls"] == "verified"
    assert "certificate" not in (agent / "agent.toml").read_text()


def test_the_list_says_it_cant_be_verified(agent, call, elsewhere):  # noqa: F811
    server = elsewhere()
    call("POST", "/agents/demo/data", {"title": "CRM", "url": server.url(),
                                       "accept_unverified": True})
    file = agent / "agent.toml"
    file.write_text(file.read_text().replace('certificate = "unchecked"\n', ""))
    git("commit", "-qam", "demo: check it")
    server.logins.clear()
    call("GET", "/agents/demo/data")  # it notices without a restart
    db = until(call, "failed")
    assert db["reason"] == "unverified" and "self-signed" in db["error"]
    code, said, _ = call("GET", "/agents/demo/data/crm/tables")
    assert (code, said["reason"]) == (400, "unverified") and not server.logins
    code, now, _ = call("PUT", "/agents/demo/data/crm", {"accept_unverified": True})
    assert code == 200 and now["database"]["status"] == "ok"
    assert 'certificate = "unchecked"' in file.read_text()


def test_a_plain_password_never_goes_to_an_unverified_server(agent, call, elsewhere,  # noqa: F811
                                                             monkeypatch):
    server = elsewhere()
    server.asks_plain = True
    body = {"url": server.url(), "accept_unverified": True}
    code, said, _ = call("POST", "/agents/demo/data/test", body)
    assert (code, said["reason"]) == (502, "tls") and not server.passwords
    trust(server, monkeypatch)
    assert call("POST", "/agents/demo/data/test", body)[0] == 200
    assert server.passwords == [b"s3cret-pw\0"]


def test_accepting_is_true_or_false(agent, call, elsewhere):  # noqa: F811
    server = elsewhere()
    for path in ("", "/test", "/reader"):
        code, said, _ = call("POST", f"/agents/demo/data{path}", {
            "url": server.url(), "accept_unverified": "yes", **({} if path else {"title": "C"})})
        assert (code, said["reason"]) == (400, "bad_args") and not server.logins


# Changing one


@pytest.fixture
def crm(agent, call, elsewhere):  # noqa: F811
    """The `crm` database, on a fake server."""
    server = elsewhere()
    assert call("POST", "/agents/demo/data", {"title": "CRM", "url": server.url(),
                                              "accept_unverified": True})[0] == 201
    return server


def test_a_new_name_doesnt_ask_the_server(crm, agent, call):  # noqa: F811
    crm.close()
    vault.forget("demo", "CRM_DATABASE_URL")  # nor its address
    crm.logins.clear()
    code, now, _ = call("PUT", "/agents/demo/data/crm", {"title": "Customers"})
    assert code == 200 and now["committed"] and now["database"]["title"] == "Customers"
    assert now["database"]["status"] == "ok" and not crm.logins
    assert 'certificate = "unchecked"' in (agent / "agent.toml").read_text()


def test_two_changes_at_once_dont_undo_each_other(crm, agent, call, elsewhere):  # noqa: F811
    other, answers = elsewhere(), []
    crm.gate.clear()  # the first change waits while it tries the address it has
    first = threading.Thread(target=lambda: answers.append(call(
        "PUT", "/agents/demo/data/crm", {"read_url": crm.url(password="reads")})))
    tries = len(crm.logins)
    first.start()
    wait(lambda: len(crm.logins) > tries)
    assert call("PUT", "/agents/demo/data/crm", {"url": other.url(),
                                                 "accept_unverified": True})[0] == 200
    crm.gate.set()
    first.join(20)
    assert answers[0][0] == 409 and answers[0][1]["reason"] == "changed"
    assert vault.get("demo", "CRM_DATABASE_URL") == other.url()
    assert vault.get("demo", "CRM_DATABASE_READ_URL") is None


def wait(check, seconds=10):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "it didn't happen in time"
        time.sleep(0.01)


def test_an_old_look_says_nothing_of_the_new_address(crm, call, elsewhere,  # noqa: F811
                                                     monkeypatch):
    other, ended = elsewhere(), threading.Event()
    real = connections.look
    monkeypatch.setattr(connections, "look", lambda *a: (real(*a), ended.set()))
    connections._STATES.clear()
    crm.gate.clear()
    tries = len(crm.logins)
    call("GET", "/agents/demo/data")
    wait(lambda: len(crm.logins) > tries)
    assert call("PUT", "/agents/demo/data/crm", {"url": other.url(),
                                                 "accept_unverified": True})[0] == 200
    crm.broken = True
    crm.gate.set()
    assert ended.wait(10)
    assert call("GET", "/agents/demo/data")[1]["databases"][0]["status"] == "ok"


def test_a_server_thats_back_isnt_shown_as_failed(crm, call, monkeypatch):  # noqa: F811
    connections._STATES.clear()
    crm.broken = True
    call("GET", "/agents/demo/data")
    db = until(call, "failed")
    assert db["reason"] == "no_answer" and "made no sense" in db["error"]
    crm.broken = False
    assert call("POST", "/agents/demo/data/crm/query", {"sql": "SELECT 42"})[0] == 200
    assert until(call, "ok")["tables"] == 3


def test_databases_dont_share_a_secret_by_accident(agent, call, elsewhere):  # noqa: F811
    server = elsewhere()
    file = agent / "agent.toml"
    file.write_text(file.read_text() + '\n[data.sales]\nurl = "secret:CRM_DATABASE_URL"\n'
                                       '\n[data.db-1x]\nurl = "secret:DB_1X_DATABASE_URL"\n')
    git("commit", "-qam", "demo: by hand")
    vault.put("demo", "CRM_DATABASE_URL", "postgresql://me@h/sales")
    vault.put("demo", "DB_1X_DATABASE_URL", "postgresql://me@h/x")
    ids = [call("POST", "/agents/demo/data", {
        "title": title, "url": server.url(), "accept_unverified": True})[1]["database"]["id"]
        for title in ("CRM", "1x")]
    assert ids == ["crm-2", "1x-2"]
    assert vault.get("demo", "CRM_DATABASE_URL") == "postgresql://me@h/sales"
    assert vault.get("demo", "DB_1X_DATABASE_URL") == "postgresql://me@h/x"
    # Two that share one on purpose: it goes with the last.
    file.write_text(file.read_text() + '\n[data.leads]\nurl = "secret:CRM_DATABASE_URL"\n')
    git("commit", "-qam", "demo: by hand")
    assert call("DELETE", "/agents/demo/data/sales")[0] == 200
    assert vault.get("demo", "CRM_DATABASE_URL")
    assert call("DELETE", "/agents/demo/data/leads")[0] == 200
    assert vault.get("demo", "CRM_DATABASE_URL") is None


def test_a_locked_keychain_changes_nothing(crm, agent, call):  # noqa: F811
    before = (agent / "agent.toml").read_text(), stored()
    Path(os.environ["FAKE_KEYCHAIN"]).with_name("locked").touch()
    for method, body in (("DELETE", None), ("PUT", {"url": crm.url(password="new")})):
        code, said, _ = call(method, "/agents/demo/data/crm", body)
        assert (code, said["reason"]) == (400, "locked")
        assert ((agent / "agent.toml").read_text(), stored()) == before


def test_the_new_logins_password_isnt_in_an_error(agent, call, elsewhere):  # noqa: F811
    server = elsewhere()
    code, said, _ = call("POST", "/agents/demo/data/reader", {
        "url": server.url(), "accept_unverified": True})
    sent = next(sql for sql in server.sql if sql.startswith("CREATE ROLE"))
    password = sent.split("'")[1]
    assert code == 502 and "CREATE ROLE" in said["error"] and len(password) > 20
    assert password not in json.dumps(said)


def test_the_example_of_an_address_is_shown_whole(agent, call):  # noqa: F811
    code, said, _ = call("POST", "/agents/demo/data/test", {"url": "nope"})
    assert code == 400 and "postgres://user:password@host/database" in said["error"]


# Browsing


@pytest.fixture
def connected(agent, call, pg):  # noqa: F811
    """The `crm` database, connected with both addresses."""
    code, _, _ = call("POST", "/agents/demo/data",
                      {"title": "CRM", "url": pg.url(), "read_url": pg.url(READER)})
    assert code == 201
    return pg


@pytest.fixture
def writable(agent, call, pg):  # noqa: F811
    """The same, with only the address that can write."""
    assert call("POST", "/agents/demo/data", {"title": "CRM", "url": pg.url()})[0] == 201
    return pg


def test_tables(connected, call):  # noqa: F811
    code, found, _ = call("GET", "/agents/demo/data/crm/tables")
    assert code == 200
    assert [(t["name"], t["kind"], t["rows"], t["estimated"]) for t in found["tables"]] == [
        ("subscribers", "table", 3, False), ("confirmed", "view", 2, False),
        ("stats.events", "table", 0, False)]
    assert found["tables"][0]["columns"][:3] == [
        {"name": "id", "type": "integer"}, {"name": "email", "type": "text"},
        {"name": "list", "type": "character varying(20)"}]


def test_big_tables_are_estimated_and_views_that_fail_arent_counted(connected, call):  # noqa: F811
    connected.sql("CREATE TABLE big AS SELECT n FROM generate_series(1, 150000) n;\n"
                  "ANALYZE big;\n"
                  "CREATE VIEW broken AS SELECT 1 / (random() * 0)::int AS x;\n"
                  f"GRANT SELECT ON big, broken TO {READER}")
    found = {t["name"]: t for t in call("GET", "/agents/demo/data/crm/tables")[1]["tables"]}
    assert found["big"]["estimated"] and abs(found["big"]["rows"] - 150000) < 10000
    assert (found["broken"]["rows"], found["broken"]["estimated"]) == (None, False)
    assert found["subscribers"]["rows"] == 3
    page = call("GET", "/agents/demo/data/crm/rows", table="big", limit=2)[1]
    assert page["estimated"] and len(page["rows"]) == 2


def test_rows(connected, call):  # noqa: F811
    def rows(**query):
        return call("GET", "/agents/demo/data/crm/rows", **query)

    code, page, _ = rows(table="subscribers")
    assert code == 200 and page["total"] == 3
    assert page["rows"][0] == [1, "ana@example.com", "newsletter", "true", "12.50", 0.5,
                               "9007199254740993", {"blob": 3}, "2026-12-24"]
    assert page["rows"][1][5] == "Infinity" and page["rows"][2][5] is None
    assert [r[0] for r in rows(table="subscribers", sort="email", desc=1)[1]["rows"]] == [2, 1, 3]
    assert [r[0] for r in rows(table="subscribers", offset=1, limit=1)[1]["rows"]] == [2]
    assert rows(table="subscribers", filter="EXAMPLE.COM")[1]["total"] == 2
    assert [r[0] for r in rows(table="subscribers", filter="%_")[1]["rows"]] == [3]
    assert rows(table="stats.events")[1]["rows"] == []
    assert rows(table="nope")[0] == 404
    assert rows(table='subscribers"; DROP TABLE subscribers; --')[0] == 404
    assert rows(table="subscribers", sort="1; DROP")[0] == 400


WRITES = ["DELETE FROM subscribers",
          "WITH d AS (DELETE FROM subscribers RETURNING 1) SELECT * FROM d",
          "EXPLAIN ANALYZE DELETE FROM subscribers", "SELECT 1; DELETE FROM subscribers",
          "SELECT * INTO copy FROM subscribers", "COMMIT", "/* SELECT */ TRUNCATE subscribers",
          "SELECT set_config('transaction_read_only', 'off', false)",
          "DO $$ BEGIN DELETE FROM subscribers; END $$", "SELECT nextval('subscribers_id_seq')",
          "COPY subscribers TO STDOUT", "SET TRANSACTION READ WRITE"]


@pytest.mark.parametrize("sql", WRITES)
def test_queries_only_read_even_with_a_login_that_can_write(writable, call, sql):  # noqa: F811
    code, said, _ = call("POST", "/agents/demo/data/crm/query", {"sql": sql})
    assert code == 400 and said.get("refused") is True, said
    assert call("GET", "/agents/demo/data/crm/rows", table="subscribers")[1]["total"] == 3


def test_queries(connected, call, monkeypatch):  # noqa: F811
    def query(sql):
        return call("POST", "/agents/demo/data/crm/query", {"sql": sql})[:2]

    code, found = query("SELECT list, count(*) FROM subscribers GROUP BY list ORDER BY 2 DESC;")
    assert code == 200 and found["rows"] == [["course", 2], ["newsletter", 1]]
    assert found["columns"] == ["list", "count"] and not found["truncated"]
    assert query("SELECT photo FROM subscribers WHERE id = 1")[1]["rows"] == [[{"blob": 3}]]
    assert query("SHOW transaction_read_only")[1]["rows"] == [["on"]]
    assert query("TABLE subscribers")[0] == 200
    _, many = query("SELECT generate_series(1, 5000)")
    assert len(many["rows"]) == 1000 and many["truncated"]
    code, said = query("SELECT * FROM nope")
    assert code == 400 and "nope" in said["error"] and "refused" not in said
    monkeypatch.setattr(connections, "TIMEOUT", 0.3)
    monkeypatch.setattr(connections, "_begin",
                        lambda s, seconds, real=connections._begin: real(s, 0.3))
    assert query("SELECT pg_sleep(5)")[1]["timeout"] is True
    assert call("GET", "/agents/demo/data/crm/download")[0] == 400


# What the list says


def until(call, status, seconds=10):  # noqa: F811
    end = time.monotonic() + seconds
    while True:
        db = call("GET", "/agents/demo/data")[1]["databases"][0]
        if db["status"] == status or time.monotonic() > end:
            return db
        time.sleep(0.05)


def test_the_list_never_waits_and_never_polls(connected, call, monkeypatch):  # noqa: F811
    looks = []
    real = connections.probe
    monkeypatch.setattr(connections, "probe", lambda *a: looks.append(a) or real(*a))
    connections._STATES.clear()  # as after a restart
    assert call("GET", "/agents/demo/data")[1]["databases"][0]["status"] == "checking"
    assert until(call, "ok")["tables"] == 3
    for _ in range(5):
        call("GET", "/agents/demo/data")
    assert len(looks) == 1
    monkeypatch.setattr(connections, "STALE", 0)
    assert call("GET", "/agents/demo/data")[1]["databases"][0]["status"] == "ok"


def test_a_password_that_changed(connected, call):  # noqa: F811
    connected.sql(f"ALTER ROLE {READER} PASSWORD 'another'")
    try:
        code, said, _ = call("GET", "/agents/demo/data/crm/tables")
        assert code == 502 and said["reason"] == "password"
        db = call("GET", "/agents/demo/data")[1]["databases"][0]
        assert (db["status"], db["reason"], db["tables"]) == ("failed", "password", 3)
        assert db["since"] and "refused the password of reader" in db["error"]
        code, now, _ = call("PUT", "/agents/demo/data/crm",
                            {"read_url": pg_url(connected, "another")})
        assert code == 200 and now["database"]["status"] == "ok" and not now["committed"]
        assert now["database"]["since"] is None
    finally:
        connected.sql(f"ALTER ROLE {READER} PASSWORD '{PASSWORD}'")
    code, db, _ = call("POST", "/agents/demo/data/crm/check", {})
    assert code == 200 and db["status"] == "failed"


def pg_url(pg, password):  # noqa: F811
    return pg.url(READER, password=password)


def test_an_address_thats_not_on_this_machine(connected, call):  # noqa: F811
    vault.forget("demo", "CRM_DATABASE_READ_URL")
    connections._STATES.clear()
    call("GET", "/agents/demo/data")
    db = until(call, "failed")
    assert db["reason"] == "no_address"  # never quietly the one that can write
    assert call("GET", "/agents/demo/data/crm/tables")[0] == 502


# A login that can only read


def test_make_a_read_only_login(writable, call):  # noqa: F811
    code, dry, _ = call("POST", "/agents/demo/data/reader", {"id": "crm", "dry_run": True})
    assert code == 200 and "read_url" not in dry
    assert "'(a new random password)'" in dry["sql"]
    code, made, _ = call("POST", "/agents/demo/data/reader", {"id": "crm"})
    assert code == 200, made
    assert made["sql"] == dry["sql"] and made["read"] == {**made["read"], "writes": False,
                                                          "tables": 3}
    code, now, _ = call("PUT", "/agents/demo/data/crm", {"read_url": made["read_url"]})
    assert now["database"]["login"] == "read-only"
    # It reads tables made later, and writes none, even outside tlon.
    with postgres.connect(postgres.Address.parse(writable.url())) as owner:
        owner.run("CREATE TABLE later AS SELECT 1 AS n")
    with postgres.connect(postgres.Address.parse(made["read_url"])) as reader:
        assert reader.run("SELECT n FROM later").one() == "1"
        reader.run("SET default_transaction_read_only = off")
        with pytest.raises(postgres.Failed, match="permission denied"):
            reader.run("DELETE FROM later")
    assert call("POST", "/agents/demo/data/reader",
                {"id": "crm", "dry_run": True})[1]["role"] == "tlon_reader_2"
    writable.sql("DROP OWNED BY tlon_reader;\nDROP ROLE tlon_reader")


def test_a_login_that_may_not_make_others(agent, call, pg):  # noqa: F811
    code, said, _ = call("POST", "/agents/demo/data/reader", {"url": pg.url(READER)})
    assert code == 400 and said["reason"] == "not_allowed"


@pytest.mark.parametrize("grant, writes", [
    ("SELECT 1", False), (f"GRANT INSERT ON subscribers TO {READER}", True),
    (f"GRANT UPDATE (email) ON subscribers TO {READER}", True),
    (f"GRANT CREATE ON SCHEMA stats TO {READER}", True),
    (f"GRANT pg_write_all_data TO {READER} WITH INHERIT FALSE", True),
])
def test_knows_a_login_that_can_write(pg, grant, writes):
    pg.sql(grant)
    try:
        assert connections.probe(postgres.Address.parse(pg.url(READER)))["writes"] is writes
    finally:
        pg.sql(f"REVOKE pg_write_all_data FROM {READER}")


# The rest of tlon


def test_backups_leave_it_out_and_removing_the_agent_forgets_it(agent, connected):
    loaded = registry.get("demo")
    assert backups.scan(loaded).databases == []
    assert databases._entries(loaded)[0]["url"] == "CRM_DATABASE_URL"
    assert cli.main(["remove", "demo", "--yes"]) == 0
    assert stored() == "{}"


def test_removing_an_agent_forgets_its_addresses_wherever_it_lives(tmp_path, agent, capsys):
    outside = make_agent(tmp_path / "outside", DECLARED.replace("demo", "outside"))
    registry.add(outside)
    vault.put("outside", "CRM_DATABASE_URL", "postgresql://me@h/crm")
    assert cli.main(["remove", "outside"]) == 0 and stored() == "{}"
    # One whose agent.toml doesn't load still says what it had.
    vault.put("demo", "CRM_DATABASE_URL", "postgresql://me@h/crm")
    vault.put("demo", "CRM_DATABASE_READ_URL", "postgresql://me@h/crm")
    (agent / "agent.toml").write_text(DECLARED + 'read_url = "secret:CRM_DATABASE_READ_URL"\n!')
    git("commit", "-qam", "demo: broken")
    Path(os.environ["FAKE_KEYCHAIN"]).with_name("locked").touch()
    assert cli.main(["remove", "demo", "--yes"]) == 0
    assert "couldn't delete CRM_DATABASE_READ_URL, CRM_DATABASE_URL of demo" \
        in capsys.readouterr().err
    Path(os.environ["FAKE_KEYCHAIN"]).with_name("locked").unlink()
    git("revert", "--no-edit", "HEAD")
    assert cli.main(["remove", "demo", "--yes"]) == 0 and stored() == "{}"
