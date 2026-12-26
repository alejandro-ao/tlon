"""The remote listener: `tlon serve`'s API for paired phones, over TLS, on the network, or on
this machine only, behind a forwarder such as `tailscale serve`.

It runs inside the same `tlon serve`, so a phone sees the same chats, and only while remote
access is on (`remote.config`). `Gateway` opens and closes the listener, knows every open
connection and whose it is, and answers the loopback `/remote` routes. `Remote` is the request
handler: `server.Handler`'s routes behind stricter checks, and the tunnel to server apps.

Anyone on the network can reach this port, and whoever gets past it controls this machine. So:

- TLS 1.3 only, and nothing is answered in plain text.
- Only a paired device's token opens it, in the Authorization header. The loopback token
  doesn't, and neither works in a URL. A request from a web page (`Origin`) is refused.
- Until a connection has shown a token it's a stranger's: it has `STRANGER_S` in all, may send
  little, and there are few of them, the oldest making room for a new one. Wrong tokens are
  answered slowly. Each connection has its own thread, TLS handshake included, so none waits
  for another.
- Removing a device ends its connections at once.
"""

import contextlib
import errno
import ipaddress
import os
import select
import socket
import socketserver
import ssl
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse

from tlon import AgentError, __version__, remote

IO_S = 60  # a read or write that gets nowhere for this long ends the connection
STRANGER_S = 15  # from connecting to showing a token, handshake and headers included
STRANGER_BYTES = 64 * 1024  # of request line and headers, at most
STRANGERS = 96  # connections without a token yet, in all
STRANGERS_EACH = 32  # and from one address, except the forwarder's
FORWARDER = "127.0.0.1"  # everyone who comes through `tailscale serve` has this address
DEVICE_CONNECTIONS = 64  # of one device
FIRST_DELAY_S, MAX_DELAY_S = 0.25, 5.0  # before a wrong token's answer; doubles each time
FORGET_S = 600  # an address without failures for this long starts over
ADDRESSES = 4096  # addresses with failures remembered
PAIR_BYTES = 4096  # of JSON that `/pair` takes
TICK_S = 1.0  # how often connections are checked, and the files, for the CLI's changes
RETRY_S = 10.0  # between tries to open a port that was taken
GOODBYE_S = 1.0  # waiting for the other end to agree that a connection is over
PIPE_BYTES = 256 * 1024  # held for a slow reader, each way, in a tunnel
PIPE_WAIT_S = 5  # between looks at whether a quiet tunnel should go on
UPGRADE = "tlon-tunnel"


class Refused(Exception):
    """A request that can't be done: its HTTP status and `reason`."""

    def __init__(self, code: int, message: str, reason: str):
        super().__init__(message)
        self.code = code
        self.reason = reason


class Connection:
    """One open connection; a stranger's until `device` is set."""

    def __init__(self, sock: ssl.SSLSocket, host: str):
        self.sock, self.host, self.address = sock, host, address_of(host)
        self.since = time.monotonic()
        self.device: str | None = None
        self.gone = threading.Event()

    def drop(self) -> None:
        """End it now, whatever its thread is doing. Its thread closes it: closing it here
        could hit another connection's file descriptor."""
        self.gone.set()
        with contextlib.suppress(OSError):  # the socket's own: SSLSocket's forgets its TLS
            socket.socket.shutdown(self.sock, socket.SHUT_RDWR)


def address_of(host: str) -> str:
    """Whom to hold failures and connections against: an IPv4 address, or an IPv6 network
    (one machine has a whole /64 to pick addresses from)."""
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def _most(connections: list[Connection], by: str) -> list[Connection]:
    """The connections of whichever `address` or `host` has the most; if several do, of the
    one that's been there longest."""
    found: dict[str, list[Connection]] = {}
    for connection in connections:
        found.setdefault(getattr(connection, by), []).append(connection)
    return max(found.values(), key=lambda some: (len(some), -min(c.since for c in some)))


class Failures:
    """How long an address waits for its next "wrong": twice as long each time. A right token
    never waits, so nobody can lock you out."""

    def __init__(self):
        self._lock = threading.Lock()
        self._found: dict[str, tuple[int, float]] = {}

    def delay(self, address: str) -> float:
        moment = time.monotonic()
        with self._lock:
            count, last = self._found.pop(address, (0, moment))
            count = 1 if moment - last > FORGET_S else count + 1
            if len(self._found) >= ADDRESSES:
                self._found.pop(next(iter(self._found)))  # the one longest without a failure
            self._found[address] = (count, moment)
        return min(FIRST_DELAY_S * 2 ** min(count - 1, 16), MAX_DELAY_S)


def _keepalive(sock: socket.socket) -> None:
    """Notice within about a minute that a phone is gone without saying so."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    for option, value in ((idle, 30), (getattr(socket, "TCP_KEEPINTVL", None), 10),
                          (getattr(socket, "TCP_KEEPCNT", None), 4)):
        if option is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, option, value)


def tls_context() -> ssl.SSLContext:
    cert, key = remote.certificate()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.num_tickets = 0  # no resuming: every connection shows the certificate
    context.set_alpn_protocols(["http/1.1"])
    try:
        context.load_cert_chain(cert, key)
    except (OSError, ValueError):
        raise AgentError(f"couldn't read the certificate in {remote.folder()}") from None
    return context


class Listener(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """TLS on every address of this machine, IPv4 and IPv6; or, if `local`, on 127.0.0.1."""

    daemon_threads = True
    allow_reuse_address = True
    allow_reuse_port = False
    request_queue_size = 128

    def __init__(self, port: int, gateway: "Gateway", local: bool = False):
        self.gateway, self.local = gateway, local
        self.context = tls_context()
        try:
            self.address_family = socket.AF_INET if local else socket.AF_INET6
            super().__init__((FORWARDER if local else "::", port), gateway.handler)
        except OSError as exc:
            if local or _in_use(exc):
                raise
            self.address_family = socket.AF_INET  # no IPv6 on this machine
            super().__init__(("0.0.0.0", port), gateway.handler)
        self.port = self.server_address[1]

    def server_bind(self) -> None:
        if self.local:
            # macOS lets this port open here while another program has it on every address,
            # and would then send us what's meant for that program.
            with contextlib.suppress(ConnectionRefusedError, TimeoutError), \
                    socket.create_connection(self.server_address, timeout=1):
                raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))
        elif self.address_family == socket.AF_INET6:
            # macOS lets this port open for both while another program has it for IPv4, whose
            # phones would then reach that program. So it must be free for IPv4 alone too.
            with socket.socket(socket.AF_INET) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(("0.0.0.0", self.server_address[1]))
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def get_request(self):
        """Accept, without the handshake: that's up to the connection's own thread."""
        try:
            raw, address = self.socket.accept()
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE):
                time.sleep(0.1)  # no file descriptor left: it stays waiting, so don't spin
            raise
        try:
            raw.settimeout(IO_S)
            _keepalive(raw)
            return self.context.wrap_socket(raw, server_side=True,
                                            do_handshake_on_connect=False), address
        except (OSError, ValueError):
            raw.close()
            raise OSError("it was gone already") from None

    def process_request(self, request, client_address) -> None:
        self.gateway.arrived(request, client_address[0])
        super().process_request(request, client_address)

    def finish_request(self, request, client_address) -> None:
        request.do_handshake()
        self.RequestHandlerClass(request, client_address, self)

    def shutdown_request(self, request) -> None:
        try:
            with contextlib.suppress(OSError, ValueError):  # goodbye, so nothing looks cut off
                request.settimeout(GOODBYE_S)
                request.unwrap()
            request.close()
        finally:  # only now: until it's closed, it counts towards the limits
            self.gateway.left(request)

    def handle_error(self, request, client_address) -> None:
        """A connection that broke, or a stranger who doesn't speak TLS, is no news. For a
        bug, only its kind: what a request held stays out of the log."""
        exc = sys.exception()
        if exc is not None and not isinstance(exc, OSError):
            print(f"tlon serve: a remote request failed: {type(exc).__name__}", file=sys.stderr)


def _in_use(exc: OSError) -> bool:
    return exc.errno in (errno.EADDRINUSE, errno.EACCES)


class Gateway:
    """Remote access of one `tlon serve`."""

    def __init__(self, handler: type):
        self.handler = type("RemoteHandler", (Remote, handler), {"token": "", "gateway": self})
        self.devices = remote.Devices()
        self.pairing = remote.Pairing()
        self.failures = Failures()
        self.listener: Listener | None = None
        self.error: str | None = None  # why it isn't listening though it's on
        self._changing = threading.RLock()  # turning on and off, one at a time
        self._lock = threading.Lock()  # the connections, and whose they are
        self._connections: dict[ssl.SSLSocket, Connection] = {}
        self._followed: tuple | None = None  # the config file as last applied
        self._retry_at = 0.0
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    # On and off

    def start(self) -> None:
        """Do what the settings say, now and whenever they change."""
        with self._changing:
            if self._thread is None and not self._done.is_set():
                self._thread = threading.Thread(target=self._tend, daemon=True)
                self._thread.start()

    def close(self) -> None:
        self._done.set()
        with self._changing:
            self._shut()

    def configure(self, body: dict) -> dict:
        """PUT /remote: any of `remote.config`'s settings. If the port can't be opened, they
        stay as they were."""
        try:
            changes = remote.checked(body)
        except AgentError as exc:
            raise Refused(400, str(exc), "bad_args") from None
        with self._changing:
            settings = {**remote.config(), **changes}
            if not settings["on"]:
                self._shut()
                remote.save_config(**settings)
            elif self._listens(settings):
                remote.save_config(**settings)
            else:
                before = self.listener
                if before is not None and before.port == settings["port"]:
                    self._shut()  # it has the port itself
                try:
                    listener = self._open(settings)
                except BaseException:
                    if before is not None and self.listener is None:
                        self._follow()  # back to how it was
                    raise
                self._shut()
                self._serve(listener)
            self.error = None
            self._followed = remote.signature(remote.config_file())
        self.start()
        return self.state()

    def _listens(self, settings: dict) -> bool:
        """Whether it's listening where these settings say."""
        return self.listener is not None and self.listener.port == settings["port"] \
            and self.listener.local == settings["local"]

    def _open(self, settings: dict) -> Listener:
        """A listener for these settings, which are saved once it has its port."""
        try:
            listener = Listener(settings["port"], self, settings["local"])
        except OSError as exc:
            raise Refused(409, _port_error(settings, exc), "port") from None
        try:
            remote.save_config(**settings)
        except BaseException:
            listener.server_close()
            raise
        return listener

    def _serve(self, listener: Listener) -> None:
        self.listener = listener
        threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.1},
                         daemon=True).start()

    def _shut(self) -> None:
        listener, self.listener = self.listener, None
        self.pairing.cancel()
        if listener is not None:
            listener.shutdown()
            listener.server_close()
        self.drop(lambda connection: True)

    def _follow(self) -> None:
        """Apply the config file, which `tlon remote` or another `tlon serve` may write."""
        with self._changing:
            if self._done.is_set():
                return
            self._followed = remote.signature(remote.config_file())
            self._retry_at = time.monotonic() + RETRY_S
            try:
                settings = remote.config()
                if not settings["on"]:
                    self._shut()
                elif not self._listens(settings):
                    self._shut()
                    self._serve(Listener(settings["port"], self, settings["local"]))
                self.error = None
            except AgentError as exc:
                self.error = str(exc)
            except OSError as exc:
                self.error = _port_error(settings, exc)

    def _tend(self) -> None:
        while True:
            try:
                if remote.signature(remote.config_file()) != self._followed \
                        or (self.error and time.monotonic() >= self._retry_at):
                    self._follow()
                self._sweep()
            except Exception as exc:  # it must go on: it's what drops a removed device
                print(f"tlon serve: remote access: {type(exc).__name__}", file=sys.stderr)
            if self._done.wait(TICK_S):
                return

    def _sweep(self) -> None:
        late = time.monotonic() - STRANGER_S
        self.drop(lambda c: c.device is None and c.since < late)
        with self._lock:
            here = {c.device for c in self._connections.values()} - {None}
        if here:
            try:
                paired = self.devices.ids()
            except AgentError:  # who's paired can't be read: nobody is
                paired = set()
            self.drop(lambda c: c.device is not None and c.device not in paired)

    # Connections

    def arrived(self, sock: ssl.SSLSocket, host: str) -> None:
        """Note a new connection, dropping the oldest stranger's if there are too many: a real
        phone shows its token at once, so it isn't the one that waits. Room is made at the
        address with the most of them; in a crowded IPv6 network, which a phone at home shares
        with everyone there, at the one machine with the most. A forwarder's address is
        everyone's who comes through it, so it has no limit of its own."""
        new = Connection(sock, host)
        with self._lock:
            strangers = [c for c in self._connections.values()
                         if c.device is None and not c.gone.is_set()]
            crowd = [c for c in strangers if c.address == new.address]
            if len(crowd) < (STRANGERS if new.address == FORWARDER else STRANGERS_EACH):
                crowd = _most(strangers, "address") if len(strangers) >= STRANGERS else []
            self._connections[sock] = new
        if crowd:
            min(_most(crowd, "host"), key=lambda c: c.since).drop()

    def left(self, sock: ssl.SSLSocket) -> None:
        with self._lock:
            self._connections.pop(sock, None)

    def connection(self, sock: ssl.SSLSocket) -> Connection:
        with self._lock:
            return self._connections[sock]

    def admit(self, connection: Connection, token: str) -> bool:
        """Whether the token is a paired device's; the connection is then that device's. The
        check and the note are one step, so `remove` can't miss a connection between them."""
        with self._lock:
            device = self.devices.owner(token)
            if device is None or connection.gone.is_set():
                return False
            open_now = sum(c.device == device and not c.gone.is_set()
                           for c in self._connections.values())
            if open_now >= DEVICE_CONNECTIONS:
                raise Refused(429, "this device has too many connections open", "too_many")
            connection.device = device
        self.devices.seen(device)
        return True

    def drop(self, which) -> None:
        with self._lock:
            found = [c for c in self._connections.values() if which(c)]
        for connection in found:
            connection.drop()

    # The loopback routes

    def state(self) -> dict:
        """GET /remote."""
        settings = remote.config()
        listener = self.listener
        with self._lock:
            here = {c.device for c in self._connections.values() if not c.gone.is_set()}
        return {**settings, "listening": listener is not None, "error": self.error,
                "name": remote.machine_name(),
                "addresses": remote.addresses(settings) if listener else [],
                "fingerprint": remote.fingerprint() if listener else None,
                "devices": [{**d, "connected": d["id"] in here}
                            for d in self.devices.listing()]}

    def pair(self) -> dict:
        """POST /remote/pair: a new code, and the text of its QR code."""
        with self._changing:
            listener = self.listener
            if listener is None:
                raise Refused(409, self.error or "remote access is off: turn it on first", "off")
            settings = remote.config()
            pin, where = remote.fingerprint(), remote.addresses(settings)
            if not where:
                raise Refused(409, "phones have no address to use: start Tailscale, or give "
                              "one with `tlon remote on --phone-address`", "no_address")
            code, until = self.pairing.start()
        port = settings["phone_port"] or listener.port
        return {"code": code, "expires_at": until,
                "text": remote.qr_text(remote.machine_name(), port, where, pin, code)}

    def cancel_pairing(self) -> dict:
        self.pairing.cancel()
        return {}

    def remove(self, device_id: str) -> dict:
        """DELETE /remote/devices/<id>: its token stops working and its connections end."""
        if not self.devices.remove(device_id):
            raise Refused(404, "no paired device has that id", "unknown_device")
        self.drop(lambda c: c.device == device_id)
        return {}

    def route(self, method: str, parts: list[str], body: dict | None = None) -> dict | None:
        """The loopback routes under `/remote` (`parts` after it); None if there's no such."""
        match method, parts:
            case "GET", []:
                return self.state()
            case "PUT", []:
                return self.configure(body or {})
            case "GET", ["pair"]:
                return self.pairing.state()
            case "POST", ["pair"]:
                return self.pair()
            case "DELETE", ["pair"]:
                return self.cancel_pairing()
            case "DELETE", ["devices", device_id]:
                return self.remove(device_id)
        return None


def _port_error(settings: dict, exc: OSError) -> str:
    other = "" if settings["local"] or exc.errno != errno.EADDRINUSE \
        else ", or if Tailscale has it, use `tlon remote on --local`"
    return (f"can't listen on port {settings['port']} ({exc.strerror or type(exc).__name__}); "
            f"pick another{other}")


def mac_only(method: str, parts: list[str]) -> bool:
    """Whether only the computer itself may ask for this: who gets in, a secret, or connecting
    an agent to a database, changing that or ending it. `parts` are the ones the routes match
    (after `/api/v1`), so no spelling of a path is one thing here and another there."""
    if parts[:1] == ["remote"] or parts[:2] == ["backups", "key"]:
        return True
    # `/data`, `/data/test`, `/data/reader` and `/data/<id>`. Using a database is one level
    # deeper (`/data/<id>/query`), so one called `test` works.
    return method not in ("GET", "OPTIONS") and len(parts) in (3, 4) \
        and parts[0] == "agents" and parts[2] == "data"


class _Headers:
    """A stranger's request, up to `STRANGER_BYTES` of lines; then as the stream it wraps."""

    def __init__(self, stream):
        self._stream, self._left = stream, STRANGER_BYTES

    def readline(self, limit: int = -1) -> bytes:
        line = self._stream.readline(limit)
        self._left -= len(line)
        if self._left < 0:
            raise ConnectionAbortedError("too many headers")
        return line

    def __getattr__(self, name):
        return getattr(self._stream, name)


class Remote:
    """What changes in `server.Handler` for a request from the network."""

    timeout = IO_S
    disable_nagle_algorithm = True  # events go out as they come
    sys_version = ""  # strangers needn't know which Python this is
    gateway: Gateway

    def setup(self) -> None:
        super().setup()
        self.peer = self.gateway.connection(self.request)
        self.rfile = _Headers(self.rfile)

    def send_header(self, keyword, value) -> None:
        if not keyword.lower().startswith("access-control-"):  # no web page may use this
            super().send_header(keyword, value)

    def _token_ok(self, query) -> bool:
        return self.peer.device is not None  # `_start` checked it, in the header

    def _refuse(self, code: int, message: str, reason: str) -> None:
        """An error, once a small body has been read: closing with bytes unread could lose
        the answer."""
        with contextlib.suppress(OSError, ValueError):
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= STRANGER_BYTES:
                self.rfile.read(length)
        self._send(code, {"error": message, "reason": reason})

    def _slowly(self) -> None:
        self.peer.gone.wait(self.gateway.failures.delay(self.peer.address))

    def _start(self) -> tuple[list[str], dict] | None:
        if self.headers.get("Origin") is not None:
            return self._refuse(403, "web pages can't use remote access", "origin")
        try:
            url = urlparse(self.path)
            query = parse_qs(url.query, keep_blank_values=True)
        except ValueError:
            return self._refuse(400, "that isn't an address", "bad_args")
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        if self.command == "POST" and parts == ["api", "v1", "pair"]:
            return self._pair()
        header = self.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        try:
            known = "token" not in query and self.gateway.admit(self.peer, token)
        except Refused as exc:
            return self._refuse(exc.code, str(exc), exc.reason)
        except AgentError:  # the list of devices can't be read
            return self._refuse(503, "tlon couldn't read its paired devices", "failed")
        if not known:
            self._slowly()
            return self._refuse(401, "missing or wrong token; send it in the Authorization "
                                "header", "token")
        if parts[:2] != ["api", "v1"]:
            return self._refuse(404, "the API is under /api/v1", "not_found")
        parts = parts[2:]
        if mac_only(self.command, parts):
            return self._refuse(403, "this can only be done on the computer itself", "mac_only")
        if self.command == "GET" and len(parts) == 5 and parts[0] == "agents" \
                and parts[2] == "apps" and parts[4] == "tunnel":
            return self._attempt(lambda: self._tunnel(parts[1], parts[3]))
        return parts, query

    def do_OPTIONS(self) -> None:
        if self._start():
            self._refuse(405, "there's no CORS here", "not_allowed")

    def _pair(self) -> None:
        """POST /pair `{code, name}`: the one route without a token."""
        if not self.gateway.pairing.active():
            return self._refuse(404, "no pairing code is active; show a new one", "not_pairing")
        length = self.headers.get("Content-Length") or ""
        if not length.isdecimal() or int(length) > PAIR_BYTES:
            return self._refuse(400, "send the `code` and a `name` as JSON", "bad_args")

        def work():
            body = self._body(["pair"])
            code, name = body.get("code"), body.get("name", "")
            if not isinstance(code, str) or not isinstance(name, str):
                raise Refused(400, "send the `code` and a `name` as JSON", "bad_args")
            try:
                device, token = self.gateway.pairing.redeem(
                    code, remote.device_name(name) or "iPhone", self.gateway.devices)
            except remote.NotPairing:
                raise Refused(404, "no pairing code is active; show a new one",
                              "not_pairing") from None
            except remote.WrongCode:
                self._slowly()
                raise Refused(403, "that pairing code isn't right", "wrong_code") from None
            return {"device": device, "token": token,
                    "machine": {"name": remote.machine_name(), "version": __version__}}

        self._answer(200, work)

    # Server apps

    def _tunnel(self, agent: str, app_id: str) -> None:
        """Become a raw pipe to a running app's port. The app is named, never the port."""
        if self.headers.get("Upgrade", "").strip().lower() != UPGRADE:
            raise Refused(426, f"send `Connection: Upgrade` and `Upgrade: {UPGRADE}`", "upgrade")
        port = self._app_port(agent, app_id)
        try:
            app = socket.create_connection(("127.0.0.1", port), timeout=5)
        except OSError:
            raise Refused(502, f"{app_id!r} didn't answer", "unreachable") from None
        with app:
            if self._app_port(agent, app_id) != port:  # it ended: the port may be another's now
                raise Refused(409, f"{app_id!r} isn't running", "not_running")
            self.close_connection = True
            with contextlib.suppress(OSError):  # either end is gone: so is the tunnel
                self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                                 b"Upgrade: " + UPGRADE.encode() + b"\r\n\r\n")
                self.connection.setblocking(False)
                try:
                    early = bytes(self.rfile.peek())  # sent before our answer, read with it
                except (ssl.SSLWantReadError, BlockingIOError):
                    early = b""
                pipe(self.peer, app, early)


def _receive(sock: socket.socket) -> bytes | None:
    """What's there: b"" at its end, None if there's nothing yet."""
    try:
        return sock.recv(65536)
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
        return None


def _send(sock: socket.socket, data: bytearray) -> bool:
    """Send some of it, if the other end takes any now."""
    try:
        sent = sock.send(bytes(data[:65536]))
    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
        return False
    del data[:sent]
    return sent > 0


def pipe(peer: Connection, app: socket.socket, early: bytes = b"") -> None:
    """Pass bytes both ways until the app closes or either end breaks. One thread does it all:
    a TLS connection can't be read and written by two at once."""
    phone = peer.sock
    app.setblocking(False)
    up, down = bytearray(early), bytearray()  # to the app, to the phone
    up_open = down_open = True  # more may come from the phone, from the app
    told = False  # the app knows the phone is done sending
    quiet = 0  # seconds without a byte
    while not peer.gone.is_set():
        moved = False
        if up_open and len(up) < PIPE_BYTES and (data := _receive(phone)) is not None:
            up += data
            up_open, moved = bool(data), True
        if down_open and len(down) < PIPE_BYTES and (data := _receive(app)) is not None:
            down += data
            down_open, moved = bool(data), True
        try:
            if up:
                moved = _send(app, up) or moved
            elif not up_open and not told:
                told = moved = True
                app.shutdown(socket.SHUT_WR)
        except OSError:  # the app stopped reading, but may have answered: pass that on
            up.clear()
            up_open, told, moved = False, True, True
        if down:
            moved = _send(phone, down) or moved
        elif not down_open:
            return
        if moved:
            quiet = 0
            continue  # TLS may hold more that `poll` can't see
        if not up_open and quiet >= IO_S:
            return  # the phone is done, and the app doesn't mind: don't wait for ever
        waiting = select.poll()
        for sock, reads, writes in ((phone, up_open and len(up) < PIPE_BYTES, down),
                                    (app, down_open and len(down) < PIPE_BYTES, up)):
            events = (select.POLLIN if reads else 0) | (select.POLLOUT if writes else 0)
            if events:  # with none, an end that hung up would be reported again and again
                waiting.register(sock, events)
        if not waiting.poll(PIPE_WAIT_S * 1000):
            quiet += PIPE_WAIT_S
