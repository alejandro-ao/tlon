"""Secrets that belong to one agent, such as a database's address with its password.

`agent.toml` is in git, so it only names a secret (`url = "secret:CRM_DATABASE_URL"`). The value
is in the macOS Keychain (service `tlon-secrets`, through `recovery`'s `security`), or, without
one, in a file only you can read, beside the recovery keys and outside the tlon home. Each is
kept under its agent's name: another agent that names the same secret doesn't get this one.

tlon never prints a value, puts it on a command line or in an error, or sends it back through
the API. It's given to the agent and its apps as an environment variable (`connections.environ`).
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import threading
from pathlib import Path

from tlon import AgentError, paths, recovery

SERVICE = "tlon-secrets"  # the Keychain item's service
PREFIX = "secret:"
# What a secret may be called. It becomes an environment variable, so it's never one that
# changes how programs run (PATH, ANTHROPIC_BASE_URL).
NAME = re.compile(r"(?:[A-Z][A-Z0-9_]*_)?DATABASE(?:_READ)?_URL")
SAFE = re.compile(r"[!$-&(-~]+")  # printable ASCII without spaces, quotes, `#` or, below, `\`
MAX_LINE = 4000  # characters: `security -i` cuts a longer line (at about 4096) into commands


class Locked(AgentError):
    """The store is there but can't be read or written."""


def reference(value) -> str | None:
    """The name in `secret:NAME`; None if that isn't what it is."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return None
    name = value.removeprefix(PREFIX)
    return name if NAME.fullmatch(name) else None


def _account(agent: str, name: str) -> str:
    account = f"{agent}/{name}"
    home = paths.home().resolve()
    if home != (Path.home() / ".tlon").resolve():  # another tlon home has its own
        account += "@" + hashlib.sha256(str(home).encode()).hexdigest()[:12]
    return account


def _file() -> Path:
    return recovery._file().with_name("secrets.json")


def _stored() -> dict:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Locked(f"couldn't read the secrets in {_file()}") from None
    return data if isinstance(data, dict) else {}


def get(agent: str, name: str) -> str | None:
    """The secret's value; None if this machine doesn't have it."""
    account = _account(agent, name)
    if not recovery._security():
        found = _stored().get(account)
        return found if isinstance(found, str) else None
    result = recovery._keychain("find-generic-password", "-s", SERVICE, "-a", account, "-w")
    if result.returncode == recovery.NOT_FOUND:
        return None
    if result.returncode:
        raise Locked("couldn't read the address from the Keychain; unlock it (log in, or open "
                     "Keychain Access) and try again")
    return result.stdout.rstrip("\n")


def put(agent: str, name: str, value: str) -> None:
    """Save a secret, in place of the one there. `value` has only characters that need no
    quoting (`postgres.Address.url` escapes the rest)."""
    if not SAFE.fullmatch(value) or "\\" in value:
        raise ValueError("that value can't be kept")
    account = _account(agent, name)
    if not recovery._security():
        with _locked():
            _write({**_stored(), account: value})
        return
    # Through stdin (`-i`), so it's on no command line.
    line = (f'add-generic-password -U -s {SERVICE} -a "{account}" -l "tlon: {account}" '
            f'-w "{value}"\n')
    if len(line) > MAX_LINE:
        raise Locked("couldn't save the address in the Keychain: it's too long")
    recovery._keychain("-i", typed=line)
    if get(agent, name) != value:
        raise Locked("couldn't save the address in the Keychain")


def forget(agent: str, name: str) -> None:
    """Delete a secret, if it's there. Locked if that can't be done."""
    account = _account(agent, name)
    if not recovery._security():
        with _locked():
            stored = _stored()
            if stored.pop(account, None) is not None:
                _write(stored)
        return
    result = recovery._keychain("delete-generic-password", "-s", SERVICE, "-a", account)
    if result.returncode not in (0, recovery.NOT_FOUND):
        raise Locked("couldn't delete the address from the Keychain")


def _write(stored: dict) -> None:
    file = _file()
    tmp = file.with_name(f".{file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(stored, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, file)


@contextlib.contextmanager
def _locked():
    folder = _file().parent
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / ".secrets.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
