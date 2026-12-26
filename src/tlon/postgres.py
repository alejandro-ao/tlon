"""A small Postgres client: just enough of its wire protocol (version 3) for the Data tab.

tlon uses only Python's standard library, which has no Postgres driver. This one connects
(`Address.parse`, `connect`), signs in, and runs one statement at a time (`Session.run`), with
every value as text. Agents and their apps don't use it: they bring their own driver.

- **Encryption.** A server that isn't this machine must use TLS, unless the address says
  `sslmode=disable`. Its certificate is checked against this machine's authorities. If that
  fails, `connect` stops there (`unverified`), before the login or anything else is sent,
  unless its caller accepts that (`unverified=True`) or the server is this machine: then
  it's encrypted, but to whoever answered, and `Session.tls` says `unverified`. With
  `sslmode=verify-ca` or `verify-full` it's refused whatever the caller accepts.
- **Passwords.** SCRAM-SHA-256, tied to the TLS connection when the server can (`-PLUS`), and
  the older MD5. A server that asks for the password as plain text gets it only over a checked
  TLS connection, or on this machine.
- **Limits.** A session has a deadline, after which it's closed, and an answer has a size limit
  (`MAX_BYTES`).
- **No password in an error**, nor in an `Address`'s repr.
"""

import base64
import contextlib
import hashlib
import hmac
import re
import secrets
import socket
import ssl
import struct
import time
import unicodedata
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qsl, quote, unquote, urlencode

PORT = 5432
CONNECT_TIME = 10.0  # seconds to reach the server and sign in
MAX_BYTES = 32 * 1024 * 1024  # of one answer
MAX_URL = 2000  # characters: more than any address, less than a line `security -i` reads
MAX_ITERATIONS = 1_000_000  # of SCRAM's hash: a server asking for more is wasting our time
LOCAL = {"localhost", "127.0.0.1", "::1"}
SSL_MODES = {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}
URL = re.compile(r"""postgres(?:ql)?://
                     (?:(?P<user>[^:@/]*)(?::(?P<password>.*))?@)?
                     (?P<host>\[[0-9A-Fa-f:.%]+\]|[^:/?\#@\[\]]*)
                     (?::(?P<port>\d*))?
                     (?:/(?P<database>[^?\#/]*))?
                     (?:\?(?P<query>[^\#]*))?""", re.VERBOSE | re.IGNORECASE)
# Options that say again what's before the `?`. The agent's driver would follow them, and use
# another server or login than the one tlon tried.
TWICE = {"host", "hostaddr", "port", "user", "password", "dbname", "service", "passfile"}
PLACEHOLDER = re.compile(r"\[YOUR[-_ ]PASSWORD\]", re.IGNORECASE)  # Supabase's


class Failed(Exception):
    """Postgres can't be used, or refused something. `kind` says why: `address` (it isn't one),
    `no_answer`, `tls`, `unverified` (its certificate, which the caller may accept),
    `password`, `no_database`, `too_big`, `timeout`, or `server` for the server's own words,
    whose code is in `state`."""

    def __init__(self, message: str, kind: str, state: str = ""):
        super().__init__(message)
        self.kind = kind
        self.state = state


# Addresses


@dataclass(frozen=True)
class Address:
    host: str
    user: str
    database: str
    port: int = PORT
    password: str = field(default="", repr=False)
    # What follows the `?`, as given. It may hold a secret (`sslpassword`).
    options: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    @classmethod
    def parse(cls, text) -> "Address":
        """An address as a provider shows it, even inside a `psql '…'` command. Characters
        that should have been escaped in the password are taken as they are."""
        if not isinstance(text, str) or not text.strip():
            raise Failed("enter the database's address", "address")
        if len(text) > 2 * MAX_URL:  # before anything looks through it
            raise Failed("that address is too long", "address")
        text = re.sub(r"^psql\s+", "", text.strip()).strip("'\"").strip()
        if PLACEHOLDER.search(text):
            raise Failed("put your password in the address, in place of [YOUR-PASSWORD]",
                         "address")
        found = URL.fullmatch(text)
        if not found or re.search(r"[\x00-\x1f\x7f]", text):
            raise Failed("that isn't a Postgres address; it looks like "
                         "postgres://user:password@host/database", "address")
        try:
            options = tuple(parse_qsl(found["query"] or "", keep_blank_values=True))
            port = int(found["port"] or PORT)
        except ValueError:
            raise Failed("that address has something in it tlon can't read", "address") \
                from None
        host, user = unquote(found["host"]).strip("[]"), unquote(found["user"] or "")
        if not host or "," in host or "/" in host:
            raise Failed("the address needs one server's name, as in "
                         "postgres://user:password@host/database", "address")
        if twice := sorted(TWICE & {key.lower() for key, _ in options}):
            raise Failed(f"take `{twice[0]}` out of what follows the `?`: the server, login and "
                         "database go before it, as in postgres://user:password@host/database",
                         "address")
        if not user:
            raise Failed("the address has no user, as in "
                         "postgres://user:password@host/database", "address")
        if not 0 < port < 65536:
            raise Failed("the address's port must be from 1 to 65535", "address")
        made = cls(host, user, unquote(found["database"] or "") or user, port,
                   unquote(found["password"] or ""), options)
        if "\x00" in made.url() or "%00" in made.url():
            raise Failed("that address has something in it tlon can't read", "address")
        if made.option("sslmode") not in ("", *SSL_MODES):
            raise Failed(f"`sslmode` must be one of {', '.join(sorted(SSL_MODES))}", "address")
        if len(made.url()) > MAX_URL:
            raise Failed("that address is too long", "address")
        return made

    def option(self, key: str) -> str:
        return dict(self.options).get(key, "")

    def url(self) -> str:
        """The address, password included, with everything escaped: any driver can read it, and
        it has no space, quote, `#` or backslash."""
        host = f"[{self.host}]" if ":" in self.host else quote(self.host, safe="")
        login = quote(self.user, safe="")
        if self.password:
            login += ":" + quote(self.password, safe="")
        port = f":{self.port}" if self.port != PORT else ""
        query = "?" + urlencode(self.options, quote_via=quote) if self.options else ""
        return f"postgresql://{login}@{host}{port}/{quote(self.database, safe='')}{query}"

    @property
    def where(self) -> str:
        """The server and database, to show: no user, no password."""
        port = f":{self.port}" if self.port != PORT else ""
        return f"{self.host}{port} / {self.database}"

    @property
    def local(self) -> bool:
        return self.host.lower() in LOCAL

    def login(self, user: str, password: str) -> "Address":
        """The same database for another user."""
        return replace(self, user=user, password=password)


# Signing in


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


class Scram:
    """The client's side of SCRAM-SHA-256 (RFC 5802, RFC 7677). `binding`: the server
    certificate's hash, to tie the exchange to this TLS connection."""

    def __init__(self, password: str, binding: bytes | None = None, flag: str = "n",
                 nonce: str | None = None, user: str = ""):
        self.password = unicodedata.normalize("NFKC", password).encode()
        self.gs2 = b"p=tls-server-end-point,," if binding else f"{flag},,".encode()
        self.binding = binding or b""
        self.nonce = nonce or secrets.token_urlsafe(18)
        self.bare = f"n={user},r={self.nonce}"  # Postgres takes the user from the startup
        self.expected = b""

    def first(self) -> bytes:
        return self.gs2 + self.bare.encode()

    def final(self, challenge: bytes) -> bytes:
        try:
            parts = dict(p.split("=", 1) for p in challenge.decode().split(","))
            nonce, salt = parts["r"], base64.b64decode(parts["s"], validate=True)
            rounds = int(parts["i"])
        except (ValueError, KeyError):
            raise Failed("the server's sign-in made no sense", "server") from None
        if not nonce.startswith(self.nonce) or len(nonce) == len(self.nonce) \
                or not 0 < rounds <= MAX_ITERATIONS:
            raise Failed("the server's sign-in made no sense", "server")
        salted = hashlib.pbkdf2_hmac("sha256", self.password, salt, rounds)
        key = _hmac(salted, b"Client Key")
        end = f"c={base64.b64encode(self.gs2 + self.binding).decode()},r={nonce}"
        signed = ",".join((self.bare, challenge.decode(), end)).encode()
        self.expected = _hmac(_hmac(salted, b"Server Key"), signed)
        proof = _xor(key, _hmac(hashlib.sha256(key).digest(), signed))
        return f"{end},p={base64.b64encode(proof).decode()}".encode()

    def verify(self, answer: bytes) -> None:
        """The server knows the password too: it isn't someone in between."""
        given = next((p[2:] for p in answer.split(b",") if p.startswith(b"v=")), b"")
        if not self.expected or not hmac.compare_digest(base64.b64encode(self.expected), given):
            raise Failed("the server couldn't prove it's the right one", "tls")


# How a certificate was signed, by its algorithm's identifier: the hash to bind to (RFC 5929).
SIGNED_WITH = {"2a864886f70d010104": "sha256", "2a864886f70d010105": "sha256",
               "2a864886f70d01010b": "sha256", "2a864886f70d01010c": "sha384",
               "2a864886f70d01010d": "sha512", "2a8648ce3d0401": "sha256",
               "2a8648ce3d040302": "sha256", "2a8648ce3d040303": "sha384",
               "2a8648ce3d040304": "sha512"}


def _der(data: bytes, at: int) -> tuple[int, int]:
    """Where the contents of the DER value at `at` start and end."""
    size, start = data[at + 1], at + 2
    if size & 0x80:
        count = size & 0x7F
        size, start = int.from_bytes(data[start:start + count]), start + count
    return start, start + size


def binding_of(certificate: bytes) -> bytes | None:
    """`tls-server-end-point`: the certificate's hash. None if tlon doesn't know its kind."""
    try:
        inside, _ = _der(certificate, 0)  # Certificate
        _, after = _der(certificate, inside)  # what's signed
        algorithm, _ = _der(certificate, after)
        start, end = _der(certificate, algorithm)
        name = SIGNED_WITH.get(certificate[start:end].hex())
    except IndexError:
        return None
    return hashlib.new(name, certificate).digest() if name else None


# The connection


@dataclass
class Answer:
    """What a statement gave: its columns as (name, type's id), and its rows as text (or
    None). `more`: it had more rows than were asked for."""

    columns: list[tuple[str, int]]
    rows: list[list[str | None]]
    more: bool = False

    def one(self):
        return self.rows[0][0] if self.rows else None


class Session:
    """A signed-in connection; use it with `with`, or `close` it."""

    def __init__(self, sock: socket.socket, address: Address, tls: str, deadline: float):
        self.sock, self.address, self.deadline = sock, address, deadline
        self.tls = tls  # "verified", "unverified" or "none"
        self.buffer = bytearray()
        self.version = ""

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.sock.settimeout(1)
            self.sock.sendall(b"X" + struct.pack("!I", 4))
        with contextlib.suppress(OSError):
            self.sock.close()

    def extend(self, seconds: float) -> None:
        """Everything must be over `seconds` from now."""
        self.deadline = time.monotonic() + seconds

    # Messages

    def _left(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def _send(self, *messages: tuple[bytes, bytes]) -> None:
        self.sock.settimeout(self._left())
        self.sock.sendall(b"".join(kind + struct.pack("!I", len(body) + 4) + body
                                   for kind, body in messages))

    def _take(self, count: int) -> bytes:
        while len(self.buffer) < count:
            self.sock.settimeout(self._left())
            piece = self.sock.recv(65536)
            if not piece:
                raise ConnectionResetError
            self.buffer += piece
        taken = bytes(self.buffer[:count])
        del self.buffer[:count]
        return taken

    def _message(self, room: int = MAX_BYTES) -> tuple[bytes, bytes]:
        head = self._take(5)
        size = struct.unpack("!I", head[1:])[0] - 4
        if size < 0:
            raise Failed("that server doesn't speak Postgres", "no_answer")
        if size > room:
            raise Failed("the answer is too big to show here", "too_big")
        return head[:1], self._take(size)

    # Signing in

    def sign_in(self) -> None:
        a = self.address
        settings = {"user": a.user, "database": a.database, "application_name": "tlon",
                    "client_encoding": "UTF8"}
        body = struct.pack("!I", 196608) + b"".join(
            part.encode() + b"\0" for pair in settings.items() for part in pair) + b"\0"
        self.sock.settimeout(self._left())
        self.sock.sendall(struct.pack("!I", len(body) + 4) + body)
        scram: Scram | None = None
        proved = False
        while True:
            kind, body = self._message(65536)
            if kind == b"E":
                raise _refusal(body, a)
            if kind == b"S":
                name, value, *_ = body.split(b"\0")
                if name == b"server_version":
                    self.version = value.decode("utf-8", "replace")
            elif kind == b"R":
                code, body = struct.unpack("!I", body[:4])[0], body[4:]
                if code == 0:
                    if scram and not proved:
                        raise Failed("the server couldn't prove it's the right one", "tls")
                    if a.option("channel_binding") == "require" \
                            and not (scram and scram.binding):
                        raise Failed("the server can't tie the password to the connection, "
                                     "which the address asks for (channel_binding=require)",
                                     "tls")
                elif code == 3:
                    if not (a.local or self.tls == "verified"):
                        raise Failed("the server asks for the password as plain text, and "
                                     "tlon couldn't check it's the right server", "tls")
                    self._send((b"p", a.password.encode() + b"\0"))
                elif code == 5:
                    inner = hashlib.md5((a.password + a.user).encode()).hexdigest()
                    outer = hashlib.md5(inner.encode() + body[:4]).hexdigest()
                    self._send((b"p", f"md5{outer}".encode() + b"\0"))
                elif code == 10:
                    scram, name = self._scram(body.split(b"\0"))
                    first = scram.first()
                    self._send((b"p", name + b"\0" + struct.pack("!I", len(first)) + first))
                elif code == 11 and scram:
                    self._send((b"p", scram.final(body)))
                elif code == 12 and scram:
                    scram.verify(body)
                    proved = True
                else:
                    raise Failed("the server asks to sign in a way tlon doesn't know", "server")
            elif kind == b"Z":
                return
            elif kind not in b"KNv":
                raise Failed("that server doesn't speak Postgres", "no_answer")

    def _scram(self, offered: list[bytes]) -> tuple[Scram, bytes]:
        binding = None
        if isinstance(self.sock, ssl.SSLSocket) \
                and self.address.option("channel_binding") != "disable":
            binding = binding_of(self.sock.getpeercert(True) or b"")
        if binding and b"SCRAM-SHA-256-PLUS" in offered:
            return Scram(self.address.password, binding), b"SCRAM-SHA-256-PLUS"
        if b"SCRAM-SHA-256" not in offered:
            raise Failed("the server asks to sign in a way tlon doesn't know", "server")
        # "y": this side could have, so a server that could too knows someone hid its offer.
        return Scram(self.address.password, flag="y" if binding else "n"), b"SCRAM-SHA-256"

    # Statements

    def run(self, sql: str, params: tuple = (), limit: int = 0) -> Answer:
        """Run one statement (Postgres refuses two at once) with its `$1`, `$2`… as text.
        `limit`: the most rows to fetch."""
        if "\0" in sql or any(p is not None and "\0" in p for p in params):
            raise Failed("a query can't have a NUL character in it", "server")
        given = [None if p is None else p.encode("utf-8", "replace") for p in params]
        values = b"".join(struct.pack("!i", -1) if p is None
                          else struct.pack("!I", len(p)) + p for p in given)
        try:
            self._send((b"P", b"\0" + sql.encode("utf-8", "replace") + b"\0\0\0"),
                       (b"B", b"\0\0\0\0" + struct.pack("!H", len(params)) + values + b"\0\0"),
                       (b"D", b"P\0"), (b"E", b"\0" + struct.pack("!I", limit)), (b"S", b""))
            return self._answer()
        except TimeoutError:
            raise Failed("the server took too long to answer", "timeout") from None
        except OSError:
            raise Failed(f"the connection to {self.address.host} was lost", "no_answer") \
                from None
        except (struct.error, ValueError, IndexError):
            raise Failed(f"{self.address.host}'s answer made no sense", "no_answer") from None

    def _answer(self) -> Answer:
        answer, error, room = Answer([], []), None, MAX_BYTES
        while True:
            kind, body = self._message(room)
            if kind == b"D":
                room -= len(body)
                answer.rows.append(_row(body))
            elif kind == b"T":
                answer.columns = _columns(body)
            elif kind == b"s":
                answer.more = True
            elif kind == b"E":
                error = error or _refusal(body, self.address)
            elif kind == b"G":  # COPY … FROM STDIN
                self._send((b"f", b"not here\0"), (b"S", b""))
            elif kind == b"Z":
                if error:
                    raise error
                return answer


def _row(body: bytes) -> list[str | None]:
    row, at = [], 2
    for _ in range(struct.unpack("!H", body[:2])[0]):
        size = struct.unpack("!i", body[at:at + 4])[0]
        at += 4
        if size < 0:
            row.append(None)
        else:
            row.append(body[at:at + size].decode("utf-8", "replace"))
            at += size
    return row


def _columns(body: bytes) -> list[tuple[str, int]]:
    found, at = [], 2
    for _ in range(struct.unpack("!H", body[:2])[0]):
        end = body.index(b"\0", at)
        found.append((body[at:end].decode("utf-8", "replace"),
                      struct.unpack("!I", body[end + 7:end + 11])[0]))
        at = end + 19
    return found


def _refusal(body: bytes, address: Address) -> Failed:
    """The server's error, in plain words for the ones a wrong address gives."""
    fields = {part[:1]: part[1:].decode("utf-8", "replace") for part in body.split(b"\0")
              if part}
    state, words = fields.get(b"C", ""), fields.get(b"M", "the server refused")
    if state in ("28P01", "28000") or "password authentication failed" in words:
        if "no encryption" in words or "SSL off" in words:
            return Failed("the server only takes encrypted connections; remove "
                          "sslmode=disable from the address", "tls", state)
        return Failed(f"{address.host} refused the password of {address.user}", "password",
                      state)
    if state == "3D000":
        return Failed(f"{address.host} has no database called {address.database}",
                      "no_database", state)
    if len(address.password) > 3:
        words = words.replace(address.password, "…")
    return Failed(words, "server", state)


def _reach(address: Address, deadline: float) -> socket.socket:
    host = address.host
    try:
        return socket.create_connection((host, address.port),
                                        timeout=max(0.1, deadline - time.monotonic()))
    except socket.gaierror:
        raise Failed(f"there's no server called {host}", "no_answer") from None
    except ConnectionRefusedError:
        raise Failed(f"nothing answers at {host} on port {address.port}", "no_answer") from None
    except (OSError, UnicodeError):
        raise Failed(f"no answer from {host}", "no_answer") from None


def _secure(address: Address, deadline: float, check: bool) -> tuple[socket.socket, str]:
    """A connection to the server, encrypted if it can be."""
    sock = _reach(address, deadline)
    try:
        sock.settimeout(max(0.1, deadline - time.monotonic()))
        sock.sendall(struct.pack("!II", 8, 80877103))
        # One byte only: anything sent along with it, before TLS, must not count as the
        # server's words after it.
        said = sock.recv(1)
        if said != b"S":
            if not said:
                raise ConnectionResetError
            if said != b"N":
                raise Failed("that server doesn't speak Postgres", "no_answer")
            if not address.local or address.option("sslmode") in (
                    "require", "verify-ca", "verify-full"):
                raise Failed(f"{address.host} doesn't encrypt connections. If you trust the "
                             "network between, add ?sslmode=disable to the address", "tls")
            return sock, "none"
        context = ssl.create_default_context()
        if address.option("sslmode") == "verify-ca":
            context.check_hostname = False
        if not check:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return (context.wrap_socket(sock, server_hostname=address.host),
                "verified" if check else "unverified")
    except BaseException:
        sock.close()
        raise


# Why a certificate doesn't check out, by OpenSSL's code.
DOUBTS = {9: "isn't valid yet", 10: "has expired",
          18: "is self-signed, which anyone can make for any name",
          62: "is for another name", 64: "is for another address"}


def connect(address: Address, seconds: float = CONNECT_TIME, unverified: bool = False) -> Session:
    """A signed-in session, or Failed. It has `seconds` in all; `extend` gives it more.
    `unverified`: connect even if the server's certificate can't be verified."""
    deadline = time.monotonic() + seconds
    sock = None
    try:
        if address.option("sslmode") == "disable":
            sock, tls = _reach(address, deadline), "none"
        else:
            try:
                sock, tls = _secure(address, deadline, True)
            except ssl.SSLCertVerificationError as exc:
                if address.option("sslmode") in ("verify-ca", "verify-full"):
                    raise Failed(f"{address.host}'s certificate isn't one this machine trusts "
                                 f"({exc.verify_message})", "tls") from None
                if not (unverified or address.local):
                    doubt = DOUBTS.get(exc.verify_code,
                                       "is from an authority this machine doesn't know")
                    raise Failed(f"can't tell whether {address.host} is the real server: its "
                                 f"certificate {doubt}", "unverified") from None
                sock, tls = _secure(address, deadline, False)
        session = Session(sock, address, tls, deadline)
        session.sign_in()
        return session
    except BaseException as exc:
        if sock is not None:
            sock.close()
        if isinstance(exc, ssl.SSLError):
            raise Failed(f"couldn't make an encrypted connection to {address.host}", "tls") \
                from None
        if isinstance(exc, OSError):  # a timeout too
            raise Failed(f"no answer from {address.host}", "no_answer") from None
        if isinstance(exc, (struct.error, ValueError, IndexError)):
            raise Failed("that server doesn't speak Postgres", "no_answer") from None
        raise


def quoted(name: str) -> str:
    """An identifier for SQL."""
    return '"' + name.replace('"', '""') + '"'


def literal(text: str) -> str:
    """A string for SQL, where a parameter can't go."""
    return ("E" if "\\" in text else "") + "'" \
        + text.replace("\\", "\\\\").replace("'", "''") + "'"
