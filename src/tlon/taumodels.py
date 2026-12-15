"""The models Tau can use, for `GET /tau/models`: asked from a short-lived `tau --mode rpc`.

The process gets `get_state` (for Tau's default model) and `get_available_models`, then its
input ends and it exits. It never gets `set_model`, which would rewrite Tau's providers.json.

It runs with `TAU_OFFLINE=1`: Tau then answers from its own caches and makes no network call,
so it never refreshes a sign-in (providers rotate OAuth refresh tokens, and a rotated one must
land nowhere but the real credentials.json).

Tau's RPC mode always creates a session (an empty transcript, its lock and an index entry)
under `$TAU_HOME/sessions`, and has no flag to skip that. So it runs with `TAU_HOME` set to a
temporary folder (see `_scratch_home`) holding copies of the real one's files, deleted
afterwards. tlon never writes to the real Tau folder.

If the RPC fails (say Tau's default provider isn't signed in, or its offline cache lacks the
default model), `tau providers` is asked instead: its static list of the providers it's signed
in to, marked `partial`. Answers are kept in memory per folder for five minutes; one Tau is
asked at a time, and requests for the same folder share its answer.
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tlon import AgentError, harnesses
from tlon.chat import _model, _tidy

TIMEOUT = 20.0  # seconds for Tau to start and answer
EXIT_GRACE = 5.0  # seconds for it to exit once its input ends
TTL = 300.0  # seconds an answer is reused
STDERR_TAIL = 2000  # characters of Tau's error output kept for errors
PREFIX = "tlon-tau-"  # temporary Tau folders
STALE = 3600.0  # seconds after which a temporary Tau folder left by a killed tlon is removed
# Folders Tau writes as it runs start empty in the temporary folder. `state` (extension
# settings, such as a local llama.cpp provider) is copied; other folders hold what Tau reads
# (extensions, prompts, themes) and are linked.
FRESH = ("sessions", "logs", "cache")
COPIED = ("state",)
PARTIAL_NOTE = ("Tau's full list wasn't available, so these are the providers it's signed in "
                "to, with their built-in models")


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
_ONE = threading.Lock()  # one Tau asked at a time, for any folder
_CACHE: dict[str, tuple[float, dict]] = {}
_ASKING: dict[str, _Ask] = {}


def clear() -> None:
    """Forget every kept answer (tests)."""
    with _LOCK:
        _CACHE.clear()


def models(folder: Path, refresh: bool = False) -> dict:
    """`{providers, default, cached}` (plus `partial` and `note` from the fallback) for Tau
    run in `folder`. Raises Failed."""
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
            with _ONE:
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
            entry = {"id": model["id"], "name": model["name"]}
            entry.update(_thinking(wire))
            listed.append(entry)
    providers = [{"name": name, "default": bool(default) and name == default["provider"],
                  "models": listed} for name, listed in groups.items()]
    return {"providers": providers, "default": default}


def _thinking(wire: dict) -> dict:
    """A model's thinking levels and the level a session started on it uses, from Tau's
    `thinkingLevels` and `thinkingDefault` (since huggingface/tau#837). Nothing from an older
    Tau, or for a model whose levels Tau doesn't know."""
    levels = wire.get("thinkingLevels")
    if not isinstance(levels, list) or not all(isinstance(x, str) for x in levels):
        return {}
    default = wire.get("thinkingDefault")
    return {"thinking_levels": levels,
            "thinking_default": default if isinstance(default, str) and default in levels
            else None}


def providers_table(text: str) -> dict:
    """`tau providers` output as `{providers, default}`: one tab-separated row per provider
    (`*` for Tau's default, name, kind, default model, models, key variable, credential
    status, ...), keeping those whose credential isn't `missing`. A provider's default model
    comes first; models have no names there, so a name is the id. `default` is null when
    Tau's default provider isn't signed in."""
    providers, default = [], None
    for line in text.splitlines():
        fields = [f.strip() for f in line.split("\t")]
        if len(fields) < 7 or not fields[1]:
            continue
        marker, name, _, first, listed, _, credential = fields[:7]
        if credential == "missing":
            continue
        ids: list[str] = []
        for model in [first, *listed.split(",")]:
            if model and model not in ids:
                ids.append(model)
        mine = marker == "*"
        if mine and first:
            default = {"provider": name, "id": first}
        providers.append({"name": name, "default": mine,
                          "models": [{"id": i, "name": i} for i in ids]})
    return {"providers": providers, "default": default}


def _ask(folder: Path) -> dict:
    real = harnesses.tau_home()
    _sweep()
    requests = [{"id": "tlon-state", "type": "get_state"},
                {"id": "tlon-models", "type": "get_available_models"}]
    with _scratch_home(real) as tau_home:
        env = {**os.environ, "TAU_HOME": str(tau_home), "TAU_OFFLINE": "1"}
        replies, stderr = _run(harnesses.Tau().models_rpc(folder), folder, env, requests)
        error = _problem(requests, replies, _clean(stderr, tau_home, real))
        if error is None:
            state = replies["tlon-state"].get("data") or {}
            available = (replies["tlon-models"].get("data") or {}).get("models") or []
            return group(state if isinstance(state, dict) else {},
                         available if isinstance(available, list) else [])
        table = _table(folder, env)
    if table is None or not table["providers"]:
        raise error
    return {**table, "partial": True, "note": PARTIAL_NOTE}


def _problem(requests: list[dict], replies: dict | None, stderr: str) -> Failed | None:
    if replies is None:
        return Failed(f"tau didn't answer in {TIMEOUT:g}s", stderr)
    if any(r["id"] not in replies for r in requests):
        detail = _tidy(stderr)
        return Failed("tau stopped before it answered" + (f": {detail}" if detail else ""),
                      stderr)
    for request in requests:
        reply = replies[request["id"]]
        if not reply.get("success"):
            error = str(reply.get("error") or "failed")
            return Failed(f"tau couldn't answer `{request['type']}`: {error}", stderr)
    return None


def _clean(stderr: str, scratch: Path, real: Path) -> str:
    """Tau's error output as if it had run in the real Tau folder, its end only."""
    for spelling in (os.path.realpath(scratch), str(scratch)):
        stderr = stderr.replace(spelling, str(real))
    return stderr[-STDERR_TAIL:]


def _table(folder: Path, env: dict) -> dict | None:
    """`tau providers`, parsed; None if it fails."""
    try:
        result = subprocess.run(["tau", "providers"], cwd=folder, env=env, timeout=TIMEOUT,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return providers_table(result.stdout) if result.returncode == 0 else None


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


# A TAU_HOME of our own


@contextmanager
def _scratch_home(real: Path) -> Iterator[Path]:
    """A temporary TAU_HOME, private to you (0700): copies of the real one's files and of
    `state`, empty `sessions`, `logs` and `cache`, and links to its other folders (what Tau
    reads: extensions, prompts, themes). Deleted afterwards; nothing goes back."""
    with tempfile.TemporaryDirectory(prefix=PREFIX) as tmp:
        home = Path(tmp) / "tau"
        home.mkdir()
        for name in FRESH:
            (home / name).mkdir()
        if real.is_dir():
            for entry in real.iterdir():
                if entry.name in FRESH:
                    continue
                target = home / entry.name
                try:
                    if entry.is_file():  # following a link: the copy is a plain file
                        shutil.copy2(entry, target)
                    elif entry.is_dir() and entry.name in COPIED:
                        shutil.copytree(entry, target, symlinks=True)
                    elif entry.is_dir():
                        target.symlink_to(entry)
                except OSError:
                    pass  # unreadable: Tau goes without it
        yield home
        # TemporaryDirectory removes links, never what they point to.


def _sweep() -> None:
    """Remove temporary Tau folders a killed tlon left (over an hour old): they hold copies
    of Tau's credentials. Links in them are removed, never followed."""
    root = Path(tempfile.gettempdir())
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not entry.name.startswith(PREFIX) or entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if now - entry.lstat().st_mtime >= STALE:
                shutil.rmtree(entry)
        except OSError:
            pass
