"""The models Tau can use, for `GET /tau/models`: asked from a short-lived `tau --mode rpc`.

The process gets `get_state` (for Tau's default model) and `get_available_models`, then its
input ends and it exits. It never gets `set_model`, which would rewrite Tau's providers.json.

Tau's RPC mode always creates a session (an empty transcript, its lock and an index entry)
under `$TAU_HOME/sessions`, and has no flag to skip that. So the process runs with
`TAU_HOME` pointing at a temporary folder whose entries are links to the real ones, except
`sessions`, which is empty and deleted afterwards. A file Tau replaces in that folder (such
as credentials.json after it refreshes an OAuth token, which providers rotate) is moved back
into the real folder when the process has ended, unless that file changed meanwhile.

Answers are kept in memory per folder for five minutes; requests for the same folder while
one is asking share its process.
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tlon import AgentError, harnesses
from tlon.chat import _model, _tidy

TIMEOUT = 20.0  # seconds for Tau to start and answer
EXIT_GRACE = 5.0  # seconds for it to exit once its input ends
TTL = 300.0  # seconds an answer is reused
STDERR_TAIL = 2000  # characters of Tau's error output kept for errors


class Failed(AgentError):
    """Tau didn't start, or didn't answer in time; `stderr` is the end of its error output."""

    def __init__(self, message: str, stderr: str = ""):
        super().__init__(message)
        self.stderr = stderr


class _Ask:
    def __init__(self):
        self.done = threading.Event()
        self.result: dict | None = None
        self.error: Failed | None = None


_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict]] = {}
_ASKING: dict[str, _Ask] = {}


def clear() -> None:
    """Forget every kept answer (tests)."""
    with _LOCK:
        _CACHE.clear()


def models(folder: Path, refresh: bool = False) -> dict:
    """`{providers, default, cached}` for Tau run in `folder`. Raises Failed."""
    key = str(folder)
    with _LOCK:
        kept = _CACHE.get(key)
        if kept and not refresh and time.monotonic() - kept[0] < TTL:
            return {**kept[1], "cached": True}
        ask = _ASKING.get(key)
        mine = ask is None
        if mine:
            ask = _ASKING[key] = _Ask()
    if mine:
        try:
            ask.result = _ask(folder)
            with _LOCK:
                _CACHE[key] = (time.monotonic(), ask.result)
        except Failed as exc:
            ask.error = exc
        except Exception as exc:  # a bug: still let the requests waiting on it go
            ask.error = Failed(f"tlon failed asking Tau: {type(exc).__name__}")
        finally:
            with _LOCK:
                _ASKING.pop(key, None)
            ask.done.set()
    else:
        ask.done.wait()
    if ask.error is not None:
        raise Failed(str(ask.error), ask.error.stderr)
    return {**ask.result, "cached": False}


def group(state: dict, available: list) -> dict:
    """Tau's answers as `{providers, default}`: models grouped by provider in Tau's order,
    the provider of Tau's default model marked `default`."""
    current = _model(state.get("model"))
    default = {"provider": current["provider"], "id": current["id"]} if current else None
    groups: dict[str, list[dict]] = {}
    for wire in available:
        model = _model(wire)
        if not model:
            continue
        listed = groups.setdefault(model["provider"], [])
        if all(m["id"] != model["id"] for m in listed):
            listed.append({"id": model["id"], "name": model["name"]})
    providers = [{"name": name, "default": bool(default) and name == default["provider"],
                  "models": listed} for name, listed in groups.items()]
    return {"providers": providers, "default": default}


def _ask(folder: Path) -> dict:
    cmd = harnesses.Tau().models_rpc(folder)
    requests = [{"id": "tlon-state", "type": "get_state"},
                {"id": "tlon-models", "type": "get_available_models"}]
    real = harnesses.tau_home()
    with _overlay(real) as tau_home:
        replies, stderr = _run(cmd, folder, {**os.environ, "TAU_HOME": str(tau_home)},
                               requests)
    for spelling in (os.path.realpath(tau_home), str(tau_home)):
        stderr = stderr.replace(spelling, str(real))
    stderr = stderr[-STDERR_TAIL:]
    if replies is None:
        raise Failed(f"tau didn't answer in {TIMEOUT:g}s", stderr)
    if any(r["id"] not in replies for r in requests):
        detail = _tidy(stderr)
        raise Failed("tau stopped before it answered" + (f": {detail}" if detail else ""),
                     stderr)
    for request in requests:
        reply = replies[request["id"]]
        if not reply.get("success"):
            error = str(reply.get("error") or "failed")
            raise Failed(f"tau couldn't answer `{request['type']}`: {error}", stderr)
    state = replies["tlon-state"].get("data") or {}
    available = (replies["tlon-models"].get("data") or {}).get("models") or []
    return group(state if isinstance(state, dict) else {},
                 available if isinstance(available, list) else [])


def _run(cmd: list[str], cwd: Path, env: dict, requests: list[dict]
         ) -> tuple[dict | None, str]:
    """Send the requests, end Tau's input, and collect its replies by id. The replies are
    None if it didn't answer them all in time (it's then stopped)."""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
    except FileNotFoundError:
        raise Failed("tau not found on PATH") from None
    except OSError as exc:
        raise Failed(f"couldn't start tau: {exc.strerror or type(exc).__name__}") from None
    replies: dict[str, dict] = {}
    wanted = {r["id"] for r in requests}
    answered = threading.Event()
    errors: list[str] = []

    def read_out() -> None:
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type") == "response" \
                    and event.get("id") in wanted:
                replies[event["id"]] = event
                if wanted <= replies.keys():
                    answered.set()
        answered.set()  # it ended: nothing more will come

    def read_err() -> None:
        for line in proc.stderr:
            errors.append(line)
            if len(errors) > 200:
                del errors[:100]

    readers = [threading.Thread(target=read_out, daemon=True),
               threading.Thread(target=read_err, daemon=True)]
    for reader in readers:
        reader.start()
    try:
        proc.stdin.write("".join(json.dumps(r) + "\n" for r in requests))
        proc.stdin.close()  # Tau answers what it has read, then exits
    except OSError:
        pass  # it has already exited: its stderr says why
    in_time = answered.wait(TIMEOUT)
    try:
        proc.wait(timeout=EXIT_GRACE if in_time else 0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
    for reader in readers:
        reader.join(timeout=2)
    stderr = "".join(errors)
    if not in_time:
        return None, stderr
    return replies, stderr


# A TAU_HOME without sessions


def _stamp(path: Path) -> tuple | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size)


@contextmanager
def _overlay(real: Path) -> Iterator[Path]:
    """A temporary TAU_HOME: links to the real one's entries, and its own empty `sessions`.
    Afterwards, files Tau wrote there go back to the real folder (see the module notes)."""
    with tempfile.TemporaryDirectory(prefix="tlon-tau-") as tmp:
        home = Path(tmp) / "tau"
        (home / "sessions").mkdir(parents=True)
        before: dict[str, tuple | None] = {}
        if real.is_dir():
            for entry in real.iterdir():
                if entry.name != "sessions":
                    (home / entry.name).symlink_to(entry)
                    before[entry.name] = _stamp(entry)
        try:
            yield home
        finally:
            if real.is_dir():
                _keep_writes(home, real, before)
        # The folder is removed with its links, never what they point to.


def _keep_writes(home: Path, real: Path, before: dict[str, tuple | None]) -> None:
    for entry in home.iterdir():
        name = entry.name
        if name == "sessions" or entry.is_symlink() or name.startswith(".") \
                or name.endswith(".lock"):
            continue
        target = real / name
        if _stamp(target) != before.get(name):
            continue  # changed meanwhile (another Tau): that one stands
        try:
            if entry.is_dir():
                if not target.exists():
                    shutil.move(entry, target)
            elif entry.is_file() and not target.is_dir():
                tmp = real / f".{name}.tlon-{uuid.uuid4().hex}"
                try:
                    shutil.copy2(entry, tmp)
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
        except OSError:
            pass
