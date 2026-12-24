"""The recovery key, and the encrypted files (`.tlonbackup`) only it opens.

**The key** is 140 random bits and a 20-bit checksum, written as eight groups of four
characters without look-alikes (`I`, `L`, `O` and `U` are never used; typing `O` for `0` or
`l` for `1` is fine). One per machine, plus the keys of other machines whose backups you
opened here. macOS keeps them in the Keychain, through `/usr/bin/security`; elsewhere they're
in a file only you can read, outside the tlon home (which is a git repository). A key is
never on a command line, in the environment, in a log or in an error.

**An encrypted file** (docs/guides/backups.md shows how to open one without tlon):

    8 bytes   `TLONBKP1`, the format and its version
    8 bytes   which key locked it (a one-way fingerprint)
    32 bytes  random salt, new every time
    …         what `openssl enc -aes-256-cbc -pbkdf2 -md sha256 -iter 10000 -salt` wrote
    32 bytes  HMAC-SHA256 of everything before it

Two keys come from the recovery key and the salt, one for openssl and one for the HMAC, so
neither is used for both. The HMAC is checked before anything is decrypted.
"""

import contextlib
import fcntl
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import BinaryIO

from tlon import AgentError, paths

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford's base 32
RANDOM, CHECK, GROUP = 28, 4, 4  # characters: random, checksum, per group
MAGIC = b"TLONBKP1"
ID, SALT, MAC = 8, 32, 32  # bytes
HEAD = len(MAGIC) + ID + SALT
CHUNK = 1024 * 1024
CIPHER = ("-aes-256-cbc", "-pbkdf2", "-md", "sha256", "-iter", "10000")
SERVICE = "tlon-backups"  # the Keychain item's service
OWN = "recovery-key"  # its account; other machines' keys add `.<machine>`
NOT_FOUND = 44  # what `security` exits with when there's no such item


class WrongKey(AgentError):
    """No key, or not the right one: the API's `reason: "key"`."""


class Typo(WrongKey):
    """What was typed isn't a recovery key."""


class OtherKey(WrongKey):
    """This machine has another key already."""


class Damaged(AgentError):
    """Not an encrypted backup, or changed since it was made."""


# The key's text


def _checksum(body: str) -> str:
    digest = int.from_bytes(hashlib.sha256(b"tlon recovery key " + body.encode()).digest())
    return "".join(ALPHABET[(digest >> 5 * i) & 31] for i in range(CHECK))


def _grouped(text: str) -> str:
    return "-".join(text[i:i + GROUP] for i in range(0, len(text), GROUP))


def new() -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(RANDOM))
    return _grouped(body + _checksum(body))


def check(text) -> str:
    """A key as typed, in its usual form; WrongKey (never repeating it) if it has a typo."""
    if not isinstance(text, str):
        raise Typo("the recovery key must be text")
    plain = re.sub(r"[\s-]+", "", text).upper().translate(str.maketrans("OIL", "011"))
    if len(plain) != RANDOM + CHECK or set(plain) - set(ALPHABET) \
            or not hmac.compare_digest(_checksum(plain[:RANDOM]), plain[RANDOM:]):
        raise Typo("that isn't a recovery key; check it for a typo (it's eight groups of four "
                   "letters and numbers)")
    return _grouped(plain)


# Where it's kept


def _account(machine: str | None) -> str:
    """The key's name in the store. A tlon home elsewhere (TLON_HOME) has its own keys."""
    name = f"{OWN}.{machine}" if machine else OWN
    home = paths.home().resolve()
    if home != (Path.home() / ".tlon").resolve():
        name += "@" + hashlib.sha256(str(home).encode()).hexdigest()[:12]
    return name


def _security() -> str | None:
    """The Keychain's command; None where there's no Keychain. TLON_SECURITY replaces it
    (tests use a fake one)."""
    return os.environ.get("TLON_SECURITY") \
        or ("/usr/bin/security" if sys.platform == "darwin" else None)


def _keychain(*args: str, typed: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([_security(), *args], input=typed, text=True,
                              capture_output=True, timeout=120,
                              **({"stdin": subprocess.DEVNULL} if typed is None else {}))
    except (OSError, subprocess.TimeoutExpired):  # their words could hold what was typed
        return subprocess.CompletedProcess(args[:1], 1, "", "")


def _file() -> Path:
    data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    return Path(data) / "tlon" / "recovery-keys.json"


def _stored() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise WrongKey(f"couldn't read the recovery key in {_file()}") from None
    return data if isinstance(data, dict) else {}


def get(machine: str | None = None) -> str | None:
    """This machine's recovery key, or the one typed here for another machine's backups; None
    if there's none. WrongKey if the store can't be read (a locked Keychain): never taken for
    "none", which would make a new key."""
    account = _account(machine)
    if not _security():
        found = _stored().get(account)
        return check(found) if found else None
    result = _keychain("find-generic-password", "-s", SERVICE, "-a", account, "-w")
    if result.returncode == NOT_FOUND:
        return None
    if result.returncode:
        raise WrongKey("couldn't read the recovery key from the Keychain; unlock it (log in, "
                        "or open Keychain Access) and try again")
    return check(result.stdout.strip())


_KEPT: set[tuple] = set()  # stores and accounts seen with a key, for `exists`


def exists() -> bool:
    """Whether this machine has a recovery key, asking the store until it does. True too when
    the store can't be read: there may be one, and a run says why it can't be used."""
    seen = (_security() or str(_file()), _account(None))
    if seen not in _KEPT:
        try:
            if get() is None:
                return False
        except WrongKey:
            return True
        _KEPT.add(seen)
    return True


def _save(key: str, machine: str | None = None) -> None:
    account = _account(machine)
    if _security():
        # The command goes through stdin (`-i`), so the key is on no command line. Without
        # `-U`, an item that's already there is an error, never replaced.
        update = "-U " if machine else ""
        _keychain("-i", typed=f"add-generic-password {update}-s {SERVICE} -a {account} "
                              f"-l {SERVICE} -w {key}\n")
        if get(machine) != key:
            raise WrongKey("couldn't save the recovery key in the Keychain")
        return
    file = _file()
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = file.with_name(f".{file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump({**_stored(), account: key}, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, file)


@contextlib.contextmanager
def _locked():
    lock = paths.cache_dir() / "recovery.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def ensure() -> str:
    """This machine's recovery key, made and saved if there's none; the same one after."""
    with _locked():
        found = get()
        if found is None:
            found = new()
            _save(found)
        return found


def remember(text, machine: str | None = None) -> str:
    """Save a key you typed: another machine's, to open its backups here, or (without
    `machine`) this one's, if it has none. An existing one of this machine is never replaced:
    its backups need it."""
    key = check(text)
    with _locked():
        if machine is None:
            found = get()
            if found is not None and found != key:
                raise OtherKey("this machine already has another recovery key, which its "
                               "backups need")
            if found == key:
                return key
        _save(key, machine)
    return key


# Encrypting


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _keys(key: str, salt: bytes) -> tuple[str, bytes]:
    """openssl's passphrase and the HMAC's key, from the recovery key and the file's salt."""
    root = _hmac(salt, key.replace("-", "").encode())
    return _hmac(root, b"tlon backup: encrypt").hex(), _hmac(root, b"tlon backup: authenticate")


def fingerprint(key: str) -> bytes:
    return _hmac(b"tlon backup: key id", key.replace("-", "").encode())[:ID]


def _openssl() -> str:
    found = "/usr/bin/openssl" if os.path.exists("/usr/bin/openssl") else shutil.which("openssl")
    if not found:
        raise AgentError("encrypting backups needs `openssl`, which isn't on this machine")
    return found


def _start(direction: str, passphrase: str) -> subprocess.Popen:
    """openssl, reading the passphrase from a pipe of its own."""
    given, give = os.pipe()
    try:
        proc = subprocess.Popen([_openssl(), "enc", direction, *CIPHER, "-pass", f"fd:{given}"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, pass_fds=(given,))
        os.write(give, passphrase.encode() + b"\n")
        return proc
    finally:
        os.close(given)
        os.close(give)


@contextlib.contextmanager
def sealing(key: str, out: BinaryIO):
    """A stream to write to; what's written goes to `out`, encrypted (see the module's notes).
    `out` is complete only once this ends without an error."""
    salt = os.urandom(SALT)
    passphrase, mac_key = _keys(key, salt)
    head = MAGIC + fingerprint(key) + salt
    mac = hmac.new(mac_key, head, hashlib.sha256)
    out.write(head)
    failed: list[BaseException] = []
    proc = _start("-e", passphrase)

    def pump() -> None:
        try:
            while chunk := proc.stdout.read(CHUNK):
                mac.update(chunk)
                out.write(chunk)
        except BaseException as exc:  # the disk is full: stop openssl, so the writer stops too
            failed.append(exc)
            proc.kill()

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    try:
        yield proc.stdin
        proc.stdin.close()
        thread.join()
        code = proc.wait()
    except BrokenPipeError:
        thread.join()
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        with contextlib.suppress(OSError):
            proc.stdin.close()
        thread.join()
        proc.stdout.close()
        proc.wait()
    if failed:
        raise failed[0]
    if code:
        raise AgentError("openssl couldn't encrypt the backup")
    out.write(mac.digest())


def verify(file: BinaryIO, keys: list[str]) -> str:
    """The one of `keys` that opens the file, after checking the whole file with it:
    WrongKey if none does, Damaged if it was changed or cut short."""
    size = file.seek(0, os.SEEK_END)
    file.seek(0)
    head = file.read(HEAD)
    if size < HEAD + MAC or not head.startswith(MAGIC):
        raise Damaged("this isn't a complete tlon backup")
    owner = head[len(MAGIC):len(MAGIC) + ID]
    key = next((k for k in keys if hmac.compare_digest(fingerprint(k), owner)), None)
    if key is None:
        raise WrongKey("this backup was locked with another recovery key; enter that one"
                        if keys else "this backup is locked; enter its recovery key")
    mac = hmac.new(_keys(key, head[-SALT:])[1], head, hashlib.sha256)
    left = size - HEAD - MAC
    while left:
        chunk = file.read(min(CHUNK, left))
        if not chunk:
            raise Damaged("this backup was cut short")
        mac.update(chunk)
        left -= len(chunk)
    if not hmac.compare_digest(mac.digest(), file.read(MAC)):
        raise Damaged("this backup is damaged: it changed after it was made")
    return key


@contextlib.contextmanager
def opening(file: BinaryIO, keys: list[str]):
    """The decrypted contents as a stream, once `verify` passed. If the reader stops early,
    the rest isn't decrypted."""
    key = verify(file, keys)
    size = file.seek(0, os.SEEK_END)
    file.seek(len(MAGIC) + ID)
    passphrase, _ = _keys(key, file.read(SALT))
    proc = _start("-d", passphrase)

    def feed() -> None:
        left = size - HEAD - MAC
        with contextlib.suppress(OSError):  # openssl stopped: its exit code says why
            while left and (chunk := file.read(min(CHUNK, left))):
                proc.stdin.write(chunk)
                left -= len(chunk)
        with contextlib.suppress(OSError):
            proc.stdin.close()

    thread = threading.Thread(target=feed, daemon=True)
    thread.start()
    done = False
    try:
        yield proc.stdout
        done = not proc.stdout.read(1)  # read to the end: openssl's verdict counts
    finally:
        if not done:
            proc.kill()
        proc.stdout.close()
        thread.join()
        code = proc.wait()
    if done and code:
        raise Damaged("openssl couldn't decrypt this backup")


def seal(key: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with sealing(key, out) as stream:
        stream.write(data)
    return out.getvalue()


def unseal(keys: list[str], data: bytes) -> bytes:
    with opening(io.BytesIO(data), keys) as stream:
        return stream.read()
