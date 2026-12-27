"""The Postgres client (`postgres.py`): addresses, signing in, and one statement at a time."""

import ssl

import pytest

from tests.pg import PASSWORD
from tlon import postgres
from tlon.postgres import Address, Failed, Scram


@pytest.mark.parametrize("text, want", [
    ("postgres://me:pw@db.example.dev/crm", ("db.example.dev", "me", "crm", 5432, "pw")),
    ("postgresql://me:pw@db.example.dev:6543/crm?sslmode=require",
     ("db.example.dev", "me", "crm", 6543, "pw")),
    ("psql 'postgresql://me:pw@db.example.dev/crm'", ("db.example.dev", "me", "crm", 5432, "pw")),
    ("postgres://me:a%40b%2Fc@h/crm", ("h", "me", "crm", 5432, "a@b/c")),
    ("postgres://me:a@b/c#d?e:f%@h/crm", ("h", "me", "crm", 5432, "a@b/c#d?e:f%")),
    ("postgres://me@[::1]:5433", ("::1", "me", "me", 5433, "")),
])
def test_addresses(text, want):
    a = Address.parse(text)
    assert (a.host, a.user, a.database, a.port, a.password) == want
    assert Address.parse(a.url()) == a  # escaped, it says the same
    assert not set(a.url()) & set(" '\"#\\")
    assert not a.password or a.password not in repr(a) + a.where
    assert "hidden" not in repr(Address.parse("postgres://me@h/crm?sslpassword=hidden"))


@pytest.mark.parametrize("text, words", [
    ("", "enter the database's address"), (None, "enter the database's address"),
    ("mysql://me:pw@h/crm", "isn't a Postgres address"), ("db.example.dev", "isn't a Postgres"),
    ("postgres://h/crm", "has no user"), ("postgres:///crm?host=/tmp", "one server's name"),
    ("postgres://me:pw@a,b/crm", "one server's name"),
    ("postgres://me:[YOUR-PASSWORD]@h/crm", "in place of [YOUR-PASSWORD]"),
    ("postgres://me:pw@h:99999/crm", "port must be"),
    ("postgres://me:pw@h/crm?sslmode=maybe", "`sslmode` must be"),
    ("postgres://me:p%00w@h/crm", "can't read"), ("postgres://me:p\nw@h/crm", "isn't a Postgres"),
    ("postgres://me:" + "x" * 3000 + "@h/crm", "too long"),
    ("postgres://me:" + "@h?" * 200_000 + "#", "too long"),
    ("postgres://me@h/crm?hostaddr=192.0.2.1", "take `hostaddr` out"),
    ("postgres://me@h/crm?sslmode=require&password=pw", "take `password` out"),
    ("postgres://h/crm?user=me", "take `user` out"),
])
def test_what_isnt_an_address(text, words):
    with pytest.raises(Failed, match=".*") as caught:
        Address.parse(text)
    assert words in str(caught.value) and caught.value.kind == "address"


def test_scram_as_in_rfc_7677():
    scram = Scram("pencil", nonce="rOprNGfwEbeRWgbNEkqO", user="user")
    assert scram.first() == b"n,,n=user,r=rOprNGfwEbeRWgbNEkqO"
    assert scram.final(b"r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
                       b"s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096") == (
        b"c=biws,r=rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0,"
        b"p=dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    scram.verify(b"v=6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")
    with pytest.raises(Failed, match="right server|right one"):
        scram.verify(b"v=AAAA")


@pytest.mark.parametrize("challenge", [
    b"r=other,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096", b"r=mine,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096",
    b"r=mine2,s=W22ZaJ0SNY7soEsUEjb6gQ==,i=999999999", b"nonsense"])
def test_scram_refuses_a_bad_challenge(challenge):
    with pytest.raises(Failed):
        Scram("pencil", nonce="mine").final(challenge)


def test_signs_in_over_tls_tied_to_it(pg):
    with postgres.connect(Address.parse(pg.url(query="channel_binding=require"))) as s:
        assert s.tls == "unverified"  # its certificate is its own
        assert s.run("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").one() == "t"
        answer = s.run("SELECT $1::text, NULL, generate_series(1, 5) AS n", ("é'",), limit=2)
        assert answer.more and answer.rows == [["é'", None, "1"], ["é'", None, "2"]]
        assert answer.columns[2] == ("n", 23)
        with pytest.raises(Failed, match="multiple commands"):
            s.run("SELECT 1; SELECT 2")
        assert s.run("SELECT 3").one() == "3"  # an error doesn't end the session


def test_checks_the_certificate(pg, monkeypatch):
    with pytest.raises(Failed, match="isn't one this machine trusts") as caught:
        postgres.connect(Address.parse(pg.url(query="sslmode=verify-full")))
    assert caught.value.kind == "tls"
    real = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context",
                        lambda: real(cafile=str(pg.certificate)))
    with postgres.connect(Address.parse(pg.url(query="sslmode=verify-full"))) as s:
        assert s.tls == "verified"


def test_an_unverified_server_elsewhere_needs_accepting(pg, monkeypatch):
    monkeypatch.setattr(postgres, "LOCAL", set())
    address = Address.parse(pg.url(query="sslmode=require"))
    with pytest.raises(Failed, match="can't tell whether localhost is the real") as caught:
        postgres.connect(address)
    assert caught.value.kind == "unverified"
    with postgres.connect(address, unverified=True) as s:
        assert s.tls == "unverified" and s.run("SELECT current_user").one() == "owner"


@pytest.mark.parametrize("change, kind, words", [
    ({"password": "wrong-one"}, "password", "refused the password of owner"),
    ({"database": "nope"}, "no_database", "no database called nope"),
    ({"host": "nowhere.invalid"}, "no_answer", "no"),
])
def test_what_goes_wrong(pg, change, kind, words):
    with pytest.raises(Failed) as caught:
        postgres.connect(Address.parse(pg.url(**change)))
    assert caught.value.kind == kind and words in str(caught.value)
    assert PASSWORD not in str(caught.value) and "wrong-one" not in str(caught.value)


def test_an_answer_too_big_and_too_slow(pg, monkeypatch):
    monkeypatch.setattr(postgres, "MAX_BYTES", 100_000)
    with postgres.connect(Address.parse(pg.url())) as s:
        with pytest.raises(Failed) as caught:
            s.run("SELECT repeat('x', 1000) FROM generate_series(1, 1000)")
        assert caught.value.kind == "too_big"
    with postgres.connect(Address.parse(pg.url())) as s:
        s.extend(0.3)
        with pytest.raises(Failed) as caught:
            s.run("SELECT pg_sleep(5)")
        assert caught.value.kind == "timeout"


def test_a_server_that_isnt_postgres(pg):
    import socket
    import threading

    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        for said in (b"H", b"N"):
            conn, _ = listener.accept()
            conn.recv(100)
            conn.sendall(said)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    port = listener.getsockname()[1]
    with pytest.raises(Failed, match="doesn't speak Postgres"):
        postgres.connect(Address("127.0.0.1", "me", "crm", port))
    with pytest.raises(Failed, match="doesn't encrypt"):  # not this machine: never in the clear
        postgres.connect(Address("127.0.0.1", "me", "crm", port,
                                 options=(("sslmode", "require"),)))
    listener.close()
