"""Remote access: what lets a phone reach this machine's `tlon serve`, and who may.

Off until you turn it on. `gateway` is the listener; this module is what it goes by: whether
it's on, where it listens and where phones find it, the certificate, the paired devices, and
the one-time code that pairs one. It's kept in `~/.local/share/tlon/remote/` (0700, files
0600), outside the tlon home, which is a git repository:

    config.json   `{"on", "port", "local", "phone_port", "phone_addresses"}` (see `config`)
    cert.pem      a self-signed certificate, made once with `openssl`; phones pin it
    key.pem       its private key
    devices.json  the paired devices, each with the SHA-256 of its token

A paired device can do what you can do in tlon-app, and an agent can run commands: its token
is as good as your login. So tokens are never stored, only their hashes; and tokens, pairing
codes and the QR code's text are never on a command line, in a log, in an error or on disk.
"""

import base64
import contextlib
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlparse

from tlon import AgentError, paths

DEFAULT_PORT = 7443
CODE_S = 300  # a pairing code lasts this long
CODE_TRIES = 5  # wrong codes before it's gone
MAX_NAME = 64  # characters of a device's name
MAX_ADDRESSES = 8  # in a QR code: more would make it hard to scan
SEEN_EVERY_S = 60  # how often a device's `last_seen` is written down
TAILNET = tuple(map(ipaddress.ip_network, ("100.64.0.0/10", "fd7a:115c:a1e0::/48")))
DAYS = 7300  # the certificate's life; phones pin it, so they don't go by its dates


# Where it's kept


def folder() -> Path:
    """`~/.local/share/tlon/remote`. A tlon home elsewhere (TLON_HOME) has its own, so its
    devices and yours are never mixed up."""
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    home = paths.home().resolve()
    name = "remote"
    if home != (Path.home() / ".tlon").resolve():
        name += "@" + hashlib.sha256(str(home).encode()).hexdigest()[:12]
    return Path(data) / "tlon" / name


def _private_folder() -> Path:
    where = folder()
    where.mkdir(parents=True, exist_ok=True, mode=0o700)
    if where.stat().st_mode & 0o077:
        where.chmod(0o700)
    return where


def config_file() -> Path:
    return folder() / "config.json"


def devices_file() -> Path:
    return folder() / "devices.json"


_THREADS = threading.RLock()  # `flock` is per open file: this orders the threads


@contextlib.contextmanager
def _locked():
    """One writer at a time, across processes (the CLI writes too when no server runs)."""
    with _THREADS, (_private_folder() / "lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _write(file: Path, data) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{file.name}.", dir=_private_folder())  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, file)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read(file: Path):
    """A file's JSON, None if there's none. AgentError if it can't be read: a broken list of
    devices is never taken for an empty one and written over."""
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise AgentError(f"couldn't read {file.name} in {folder()}") from None


def signature(file: Path) -> tuple | None:
    """Changes whenever the file is replaced."""
    try:
        info = file.stat()
    except OSError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# On or off


def valid_port(port) -> bool:
    return isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536


def valid_address(address) -> bool:
    """An IP address or a host name, with nothing around it."""
    if not isinstance(address, str) or len(address) > 253:
        return False
    try:
        return not getattr(ipaddress.ip_address(address), "scope_id", None)
    except ValueError:
        label = r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        return bool(re.fullmatch(rf"({label}\.)*{label}", address)
                    and not address.rpartition(".")[2].isdigit())  # a mistyped IPv4 address


def config() -> dict:
    """`on`; the `port` to listen on, and whether only this machine may connect (`local`),
    which is for a forwarder such as `tailscale serve`; and where phones find it, for new QR
    codes: `phone_port` (None: `port`) and `phone_addresses` (none: found by `addresses`)."""
    data = _read(config_file())
    data = data if isinstance(data, dict) else {}
    port, phone_port, where = (data.get(k) for k in ("port", "phone_port", "phone_addresses"))
    return {"on": data.get("on") is True, "port": port if valid_port(port) else DEFAULT_PORT,
            "local": bool(data.get("local")),  # anything odd there never opens it to the network
            "phone_port": phone_port if valid_port(phone_port) else None,
            "phone_addresses": [a for a in where if valid_address(a)][:MAX_ADDRESSES]
            if isinstance(where, list) else []}


def checked(changes: dict) -> dict:
    """Changes to `config`, as they're kept. AgentError if one isn't right."""
    if unknown := set(changes) - {"on", "port", "local", "phone_port", "phone_addresses"}:
        raise AgentError(f"there's no setting `{min(unknown)}`")
    for key in ("on", "local"):
        if not isinstance(changes.get(key, False), bool):
            raise AgentError(f"`{key}` must be true or false")
    for key in ("port", "phone_port"):
        if key in changes and not valid_port(changes[key]) \
                and not (key == "phone_port" and changes[key] is None):
            raise AgentError(f"`{key}` must be a whole number from 1 to 65535")
    if "phone_addresses" not in changes:
        return changes
    where = changes["phone_addresses"] or []
    if not isinstance(where, list) or not all(map(valid_address, where)):
        raise AgentError("`phone_addresses` must be IP addresses or host names, without a port")
    where = list(dict.fromkeys(where))
    if len(where) > MAX_ADDRESSES:
        raise AgentError(f"`phone_addresses` can have {MAX_ADDRESSES} at most")
    return {**changes, "phone_addresses": where}


def save_config(**changes) -> None:
    """Change these settings, and keep the others."""
    with _locked():
        _write(config_file(), {**config(), **changes})


# The certificate


OPENSSL_CONFIG = """[req]
prompt = no
distinguished_name = name
x509_extensions = extensions
[name]
CN = tlon
[extensions]
basicConstraints = critical, CA:FALSE
extendedKeyUsage = serverAuth
subjectAltName = DNS:tlon
"""  # anyone who connects can read a certificate: it names neither you nor the machine


def _openssl(*args: str) -> None:
    exe = "/usr/bin/openssl" if os.path.exists("/usr/bin/openssl") else shutil.which("openssl")
    if not exe:
        raise AgentError("remote access needs `openssl`, which isn't on this machine")
    try:
        done = subprocess.run([exe, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=60, umask=0o077)
    except (OSError, subprocess.TimeoutExpired):
        raise AgentError("openssl couldn't make the certificate") from None
    if done.returncode:
        raise AgentError("openssl couldn't make the certificate")


def certificate() -> tuple[Path, Path]:
    """The certificate and its key, made the first time. They're kept for good: phones trust
    this certificate and no other, so a new one means pairing them all again."""
    cert, key = folder() / "cert.pem", folder() / "key.pem"
    with _locked():
        if cert.exists() and key.exists():
            return cert, key
        with tempfile.TemporaryDirectory(prefix=".new-", dir=folder()) as made:
            work = Path(made)
            (work / "openssl.cnf").write_text(OPENSSL_CONFIG)
            _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout",
                     "-out", str(work / "key.pem"))
            _openssl("req", "-new", "-x509", "-sha256", "-days", str(DAYS),
                     "-config", str(work / "openssl.cnf"),
                     "-key", str(work / "key.pem"), "-out", str(work / "cert.pem"))
            cert.unlink(missing_ok=True)  # never one with another's key
            for name in ("key.pem", "cert.pem"):
                (work / name).chmod(0o600)
                os.replace(work / name, folder() / name)
    return cert, key


def fingerprint() -> str:
    """The SHA-256 of the certificate (DER), base64url without padding: what phones pin."""
    try:
        der = ssl.PEM_cert_to_DER_cert(certificate()[0].read_text())
    except (OSError, ValueError):
        raise AgentError(f"couldn't read the certificate in {folder()}") from None
    return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).decode().rstrip("=")


# Devices


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()


def device_name(name) -> str:
    """A device's name as it's shown: one line, no control characters, not too long."""
    text = " ".join(name.split()) if isinstance(name, str) else ""
    return "".join(c for c in text if c.isprintable())[:MAX_NAME].strip()


def _stored_devices() -> list[dict]:
    data = _read(devices_file())
    if data is None:
        return []
    found = data.get("devices") if isinstance(data, dict) else None
    if not isinstance(found, list) or not all(
            isinstance(d, dict) and isinstance(d.get("id"), str)
            and isinstance(d.get("token_sha256"), str) for d in found):
        raise AgentError(f"couldn't read {devices_file().name} in {folder()}")
    return found


def _public(device: dict) -> dict:
    return {"id": device["id"], "name": device.get("name") or "iPhone",
            "paired_at": device.get("paired_at"), "last_seen": device.get("last_seen")}


class Devices:
    """The paired devices. The file is what counts: it's read again when it changes, so one
    removed by another process is out at the next request."""

    def __init__(self):
        self._lock = threading.Lock()
        self._list: list[dict] = []
        self._signature: tuple | None = None
        self._seen: dict[str, float] = {}  # id: when `last_seen` was last written
        self._latest: dict[str, str] = {}  # id: `last_seen`, fresher than the file's

    def _current(self) -> list[dict]:
        with self._lock:
            found = signature(devices_file())
            if found is None:
                self._list = []
            elif found != self._signature:
                self._list = []  # an unreadable file lets nobody in
                self._signature = None
                self._list = _stored_devices()
            self._signature = found
            return self._list

    def listing(self) -> list[dict]:
        return [{**_public(d), "last_seen": self._latest.get(d["id"]) or d.get("last_seen")}
                for d in self._current()]

    def ids(self) -> set[str]:
        return {d["id"] for d in self._current()}

    def owner(self, token: str) -> str | None:
        """The id of the device this token is of. Every device is compared, each in constant
        time, so how long it takes says nothing."""
        given, found = token_hash(token), None
        for device in self._current():
            if hmac.compare_digest(given, device["token_sha256"]):
                found = device["id"]
        return found if token else None

    def add(self, name: str) -> tuple[dict, str]:
        """Pair a device: how it's listed, and its token, which is never seen again."""
        token = secrets.token_urlsafe(32)
        device = {"id": secrets.token_hex(6), "name": name, "paired_at": now(),
                  "last_seen": now(), "token_sha256": token_hash(token)}
        with _locked():
            _write(devices_file(), {"devices": [*_stored_devices(), device]})
        return _public(device), token

    def remove(self, device_id: str) -> bool:
        with _locked():
            before = _stored_devices()
            left = [d for d in before if d["id"] != device_id]
            if len(left) == len(before):
                return False
            _write(devices_file(), {"devices": left})
        self._seen.pop(device_id, None)
        self._latest.pop(device_id, None)
        return True

    def seen(self, device_id: str) -> None:
        """Note that a device was here; on disk at most once every `SEEN_EVERY_S`."""
        self._latest[device_id] = at = now()
        moment = time.monotonic()
        if moment - self._seen.get(device_id, -SEEN_EVERY_S) < SEEN_EVERY_S:
            return
        self._seen[device_id] = moment
        with contextlib.suppress(AgentError, OSError), _locked():  # never worth an error
            found = _stored_devices()
            if any(d["id"] == device_id for d in found):  # not one just removed
                _write(devices_file(), {"devices": [
                    {**d, "last_seen": at} if d["id"] == device_id else d for d in found]})


# Pairing


class NotPairing(Exception):
    """No code is active."""


class WrongCode(Exception):
    pass


class Pairing:
    """The one pairing code there can be, in memory only: good for `CODE_S`, for one device,
    and gone after `CODE_TRIES` wrong ones."""

    def __init__(self):
        self._lock = threading.Lock()
        self._code: str | None = None
        self._until = self._until_clock = 0.0  # both: `monotonic` stops while a Mac sleeps
        self._tries = 0
        self._state = {"state": "none", "expires_at": None, "device": None}

    def _expire(self) -> None:
        if self._code is not None and (time.monotonic() >= self._until
                                       or time.time() >= self._until_clock):
            self._code = None
            self._state = {"state": "expired", "expires_at": None, "device": None}

    def start(self) -> tuple[str, str]:
        """A new code, instead of any other, and when it stops working."""
        with self._lock:
            self._code = secrets.token_urlsafe(16)
            self._until = time.monotonic() + CODE_S
            self._until_clock = time.time() + CODE_S
            self._tries = 0
            at = datetime.fromtimestamp(self._until_clock, UTC).isoformat(timespec="seconds")
            self._state = {"state": "waiting", "expires_at": at, "device": None}
            return self._code, at

    def cancel(self) -> None:
        with self._lock:
            self._code = None
            self._state = {"state": "none", "expires_at": None, "device": None}

    def state(self) -> dict:
        """`none`, `waiting`, `paired` (with `device`) or `expired`."""
        with self._lock:
            self._expire()
            return dict(self._state)

    def active(self) -> bool:
        return self.state()["state"] == "waiting"

    def redeem(self, code: str, name: str, devices: Devices) -> tuple[dict, str]:
        """Trade the code for a new device and its token."""
        with self._lock:
            self._expire()
            if self._code is None:
                raise NotPairing
            if not hmac.compare_digest(code.encode("utf-8", "surrogatepass"),
                                       self._code.encode()):
                self._tries += 1
                if self._tries >= CODE_TRIES:
                    self._code = None
                    self._state = {"state": "expired", "expires_at": None, "device": None}
                raise WrongCode
            device, token = devices.add(name)  # if it can't be saved, the code still works
            self._code = None
            self._state = {"state": "paired", "expires_at": None, "device": device}
            return device, token


# Where a phone finds this machine


def _output(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5, errors="replace",
                              stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def machine_name() -> str:
    return socket.gethostname().split(".")[0] or "tlon"


def _local_name() -> str:
    """This machine's name on the local network (`<name>.local`). macOS keeps it apart from
    the hostname, which a network can change."""
    name = _output("/usr/sbin/scutil", "--get", "LocalHostName").strip() \
        if sys.platform == "darwin" else ""
    return f"{name or machine_name()}.local"


def _interfaces() -> str:
    if sys.platform == "darwin":
        return _output("/sbin/ifconfig", "-a")
    return _output("ip", "-o", "addr", "show") or _output("ifconfig", "-a")


def _reachable(text: str) -> list[str]:
    """The addresses in `ifconfig`'s or `ip addr`'s output another machine could use: IPv4
    first; no loopback or link-local, and no IPv6 address that's about to change."""
    found: dict[int, list[str]] = {4: [], 6: []}
    for line in text.splitlines():
        match = re.search(r"\binet6?\s+(?:addr:\s*)?([0-9A-Fa-f.:]+)", line)
        if not match or re.search(r"\b(temporary|deprecated|tentative|detached)\b", line):
            continue
        try:
            address = ipaddress.ip_address(match[1])
        except ValueError:
            continue
        if address.is_loopback or address.is_link_local or address.is_multicast \
                or address.is_unspecified:
            continue
        if str(address) not in found[address.version]:
            found[address.version].append(str(address))
    return found[4] + found[6]


def addresses(settings: dict) -> list[str]:
    """What a phone may try: the addresses you gave; else the `.local` name, then the
    network's and any VPN's. When only this machine may connect, a forwarder answers phones,
    not tlon: then only Tailscale's, since nothing else would work."""
    if settings["phone_addresses"]:
        return settings["phone_addresses"]
    found = _reachable(_interfaces())
    if settings["local"]:
        return [a for a in found if any(ipaddress.ip_address(a) in net for net in TAILNET)]
    return [_local_name(), *found][:MAX_ADDRESSES]


def qr_text(name: str, port: int, where: list[str], pin: str, code: str) -> str:
    fields = [("v", "1"), ("n", name), ("p", str(port)), *(("a", a) for a in where),
              ("f", pin), ("c", code)]
    return "tlon://pair?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in fields)


# Asking the running server (for the CLI)


def _serve_info() -> dict | None:
    """The running `tlon serve`'s URL and token, None if there's none."""
    try:
        info = json.loads((paths.cache_dir() / "serve.json").read_text())
        os.kill(int(info["pid"]), 0)
        return info if isinstance(info["url"], str) and isinstance(info["token"], str) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ask(method: str, path: str, body: dict | None = None) -> dict | None:
    """Ask the running `tlon serve` on this machine; None if none is running. AgentError with
    its words if it refuses."""
    info = _serve_info()
    if info is None:
        return None
    url = urlparse(info["url"])
    connection = http.client.HTTPConnection("127.0.0.1", url.port, timeout=90)
    try:
        connection.request(method, f"{url.path}{path}",
                           None if body is None else json.dumps(body),
                           {"Authorization": f"Bearer {info['token']}",
                            "Content-Type": "application/json"})
        answer = connection.getresponse()
        data = json.loads(answer.read() or b"{}")
    except ConnectionRefusedError:
        return None
    except (OSError, ValueError, http.client.HTTPException):
        raise AgentError("the running `tlon serve` didn't answer") from None
    finally:
        connection.close()
    if answer.status == 404 and data.get("error") == "not found":
        raise AgentError("the running `tlon serve` is an older version: restart it")
    if answer.status >= 400:
        raise AgentError(data.get("error") or f"`tlon serve` answered {answer.status}")
    return data
