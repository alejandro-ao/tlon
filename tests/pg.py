"""A real Postgres for tests: a throwaway cluster on a free port, with a self-signed
certificate. Tests that need it are skipped where Postgres isn't installed."""

import glob
import os
import pwd
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

import pytest

OWNER, READER, PASSWORD = "owner", "reader", "p@ss/w:rd#1"
SCHEMA = """
CREATE TABLE subscribers (id serial PRIMARY KEY, email text NOT NULL, list varchar(20),
    confirmed boolean, score numeric(6,2), ratio float8, big bigint, photo bytea, joined date);
INSERT INTO subscribers (email, list, confirmed, score, ratio, big, photo, joined) VALUES
    ('ana@example.com', 'newsletter', true, 12.50, 0.5, 9007199254740993,
        '\\x010203', '2026-12-24'),
    ('sam@example.com', 'course', false, NULL, 'Infinity', 1, NULL, '2026-12-23'),
    ('50%_off@example.org', 'course', true, 3, 'NaN', 2, NULL, '2026-12-22');
CREATE VIEW confirmed AS SELECT email FROM subscribers WHERE confirmed;
CREATE SCHEMA stats;
CREATE TABLE stats.events (at timestamptz, kind text);
"""


def binaries() -> Path | None:
    found = shutil.which("initdb")
    folders = [str(Path(found).parent)] if found else []
    folders += sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)
    folders += sorted(glob.glob("/opt/homebrew/opt/postgresql*/bin"), reverse=True)
    # Homebrew's `libpq` has `initdb`, but no server.
    return next((Path(f) for f in folders
                 if all((Path(f) / name).exists() for name in ("initdb", "postgres"))), None)


class Server:
    def __init__(self, port: int):
        self.port = port

    def url(self, user=OWNER, password=None, database="crm", query="", host="localhost"):
        from tlon.postgres import Address

        if password is None:
            password = PASSWORD
        address = Address(host, user, database, self.port, password)
        return address.url() + (f"?{query}" if query else "")

    def sql(self, text: str, database: str = "crm") -> None:
        """As the superuser, one statement at a time, outside a transaction."""
        from tlon import postgres

        with postgres.connect(postgres.Address.parse(self.url("root", database=database))) as s:
            for statement in text.split(";\n"):
                if statement.strip(" ;\n"):
                    s.run(statement)


@pytest.fixture(scope="session")
def cluster():
    bin_ = binaries()
    if bin_ is None:
        pytest.skip("Postgres isn't installed")
    root = Path(tempfile.mkdtemp(prefix="tlon-pg-", dir="/tmp"))
    user = {}
    if os.geteuid() == 0:  # Postgres refuses to run as root
        try:
            uid = pwd.getpwnam("postgres")
        except KeyError:
            pytest.skip("no user to run Postgres as")
        user = {"user": uid.pw_uid, "group": uid.pw_gid, "extra_groups": []}
        os.chown(root, uid.pw_uid, uid.pw_gid)
    (root / "password").write_text(PASSWORD)
    (root / "password").chmod(0o644)
    env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": str(root)}
    data = root / "data"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def run(*args):
        subprocess.run([str(a) for a in args], check=True, env=env, cwd=root,
                       capture_output=True, **user)

    run(bin_ / "initdb", "-D", data, "-U", "root", "--pwfile", root / "password",
        "--auth-host=scram-sha-256", "--auth-local=scram-sha-256", "-E", "UTF8", "--no-sync")
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
        "/CN=localhost", "-addext", "subjectAltName=DNS:localhost", "-keyout",
        data / "server.key", "-out", data / "server.crt")
    run("chmod", "600", data / "server.key")
    run(bin_ / "pg_ctl", "-D", data, "-w", "-l", root / "log", "-o",
        f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories={root} -c ssl=on "
        "-c fsync=off", "start")
    server = Server(port)
    server.certificate = root / "ca.pem"
    server.certificate.write_bytes((data / "server.crt").read_bytes())
    try:
        server.sql(f"""CREATE ROLE {OWNER} LOGIN CREATEROLE PASSWORD '{PASSWORD}';
CREATE ROLE {READER} LOGIN PASSWORD '{PASSWORD}';
CREATE DATABASE crm OWNER {OWNER}""", "postgres")
        yield server
    finally:
        subprocess.run([str(bin_ / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"],
                       env=env, cwd=root, capture_output=True, **user)
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def pg(cluster):
    """The cluster, with a fresh `crm` database owned by `owner`, which `reader` may read."""
    from tlon import postgres

    cluster.sql("DROP DATABASE IF EXISTS crm WITH (FORCE);\n"
                "DROP ROLE IF EXISTS tlon_reader;\nDROP ROLE IF EXISTS tlon_reader_2;\n"
                f"CREATE DATABASE crm OWNER {OWNER}", "postgres")
    with postgres.connect(postgres.Address.parse(cluster.url())) as session:
        for statement in SCHEMA.split(";\n"):
            if statement.strip():
                session.run(statement)
        for schema in ("public", "stats"):
            session.run(f"GRANT USAGE ON SCHEMA {schema} TO {READER}")
            session.run(f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {READER}")
    return cluster
