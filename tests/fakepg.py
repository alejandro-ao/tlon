"""A stand-in for a Postgres server, for what a real one can't show: what was sent to it and
when, and answers that make no sense. It takes any login, and answers a few queries."""

import contextlib
import re
import socket
import ssl
import struct
import subprocess
import threading
from pathlib import Path


def certificate(folder: Path) -> Path:
    """A self-signed certificate and its key, in one file."""
    file = folder / "server.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem")],
                   check=True, capture_output=True)
    file.write_text((folder / "key.pem").read_text() + (folder / "cert.pem").read_text())
    return file


def message(kind: bytes, body: bytes = b"") -> bytes:
    return kind + struct.pack("!I", len(body) + 4) + body


READY = message(b"Z", b"I")


class FakePostgres:
    """Listens on 127.0.0.1. `logins`: the startup message of each client that got as far as
    sending one. `passwords`: what clients sent when `asks_plain`. `broken`: answer queries
    with nonsense."""

    def __init__(self, pem: Path, writes: bool = False):
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(pem)
        self.pem, self.writes = pem, writes
        self.logins: list[bytes] = []
        self.passwords: list[bytes] = []
        self.sql: list[str] = []
        self.asks_plain = self.broken = False
        self.gate = threading.Event()  # queries wait for it
        self.gate.set()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def url(self, host: str = "localhost", query: str = "", password: str = "s3cret-pw") -> str:
        return f"postgresql://me:{password}@{host}:{self.port}/crm" + (query and f"?{query}")

    def close(self) -> None:
        self.gate.set()
        self.listener.close()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                sock, _ = self.listener.accept()
                threading.Thread(target=self._client, args=(sock,), daemon=True).start()

    def _client(self, raw: socket.socket) -> None:
        # A client that doesn't like the certificate leaves in the middle of the handshake.
        with raw, contextlib.suppress(OSError, struct.error):
            raw.settimeout(20)
            raw.recv(8)
            raw.sendall(b"S")
            with self.context.wrap_socket(raw, server_side=True) as sock, \
                    sock.makefile("rb") as stream:
                size = struct.unpack("!I", stream.read(4))[0]
                self.logins.append(stream.read(size - 4))
                if self.asks_plain:
                    sock.sendall(message(b"R", struct.pack("!I", 3)))
                    _, password = self._read(stream)
                    self.passwords.append(password)
                sock.sendall(message(b"R", struct.pack("!I", 0))
                             + message(b"S", b"server_version\x0018.1\0") + READY)
                while True:
                    kind, body = self._read(stream)
                    if kind == b"X":
                        return
                    if kind == b"P":
                        sql = body.split(b"\0")[1].decode()
                        self.sql.append(sql)
                        self.gate.wait(20)
                        sock.sendall(message(b"D", b"\0\x05junk") if self.broken
                                     else self._answer(sql))
                    if kind == b"S":
                        sock.sendall(READY)

    @staticmethod
    def _read(stream) -> tuple[bytes, bytes]:
        kind, size = stream.read(1), struct.unpack("!I", stream.read(4))[0]
        return kind, stream.read(size - 4)

    def _answer(self, sql: str) -> bytes:
        value = None
        if sql.startswith("CREATE ROLE"):  # a server whose errors repeat what it was sent
            return message(b"E", b"SERROR\0C42601\0Mno: " + sql.encode() + b"\0\0")
        if "current_database()" in sql and "SELECT NOT" not in sql:
            value = b"crm"
        elif re.match(r"SELECT count\(\*\)", sql):
            value = b"3"
        elif "rolsuper" in sql:
            value = b"t" if self.writes else b"f"
        elif sql.startswith("SELECT 42"):
            value = b"42"
        if value is None:
            return b""
        column = b"\0\x01" + b"n\0" + struct.pack("!IhIhih", 0, 0, 25, -1, -1, 0)
        return message(b"T", column) \
            + message(b"D", b"\0\x01" + struct.pack("!I", len(value)) + value)
