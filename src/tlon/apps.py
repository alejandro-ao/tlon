"""Apps: pages and small servers an agent declares in its `agent.toml` (`[apps.<id>]`), for
tlon-app's Apps tab.

A page is an HTML file in the agent's folder; its bytes come from `/raw`. A server is a command
that `tlon serve` starts only when asked (`Servers.start`), on a free port of 127.0.0.1, and
stops when asked, when nobody has used it for `IDLE_STOP_S`, or when `tlon serve` exits.
"""

import os
import shlex
import signal
import socket
import subprocess
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from tlon import AgentError, attachments, manifest, paths

KEYS = {"title", "description", "server", "page", "data"}
IDLE_STOP_S = 600  # a server stops this long after its last start or touch
READY_TIMEOUT_S = 30  # a server must accept connections on its port within this
STOP_GRACE_S = 5  # between SIGTERM and SIGKILL
POLL_S = 0.1  # how often a starting server's port is tried
TAIL = 200  # lines of a server's output kept in memory
FAILED_LINES = 20  # of those, how many a failed server's item shows
LOG_LINES = 200  # GET …/log's default
MAX_LOG_LINES = 2000
LOG_WINDOW = 512 * 1024  # bytes read from the end of a log file
LINE_BYTES = 64 * 1024  # longer output lines are split
LIVE = ("starting", "running")


class Refused(Exception):
    """A request about an app that can't be done: its HTTP status and `reason`."""

    def __init__(self, code: int, message: str, reason: str):
        super().__init__(message)
        self.code = code
        self.reason = reason


# Declaring apps


def parse(root: Path, table, file) -> dict[str, dict]:
    """`[apps.*]` of an agent.toml, checked: by id, its `title` (the id if unset),
    `description`, `data` (a list of ids) and one of `page` or `server`, as written.
    AgentError if one is wrong. A page that doesn't exist yet is fine; one outside the
    agent's folder isn't."""
    if not isinstance(table, dict):
        raise AgentError(f"{file}: `apps` must be a table of apps")
    found = {}
    for app_id, spec in table.items():
        where = f"{file}: apps.{app_id}"
        if not manifest.NAME.match(app_id) or not isinstance(spec, dict):
            raise AgentError(f"{where}: invalid app (its id uses lowercase letters, digits and "
                             "hyphens)")
        if set(spec) - KEYS:
            raise AgentError(f"{where}: unknown keys: {', '.join(sorted(set(spec) - KEYS))}")
        try:
            title = manifest.check_title(spec.get("title", ""))
        except AgentError as exc:
            raise AgentError(f"{where}: {exc}") from None
        description = spec.get("description", "")
        if not isinstance(description, str):
            raise AgentError(f"{where}: `description` must be a string")
        kinds = [k for k in ("page", "server") if k in spec]
        if len(kinds) != 1:
            raise AgentError(f"{where}: set either `page` (an HTML file in the agent's folder) "
                             "or `server` (a command), not both")
        kind = kinds[0]
        value = spec[kind]
        if not isinstance(value, str) or not value.strip():
            raise AgentError(f"{where}: `{kind}` must be a non-empty string")
        if kind == "server":
            try:
                if not shlex.split(value):
                    raise ValueError("it's empty")
            except ValueError as exc:
                raise AgentError(f"{where}: `server` isn't a command ({exc})") from None
        else:
            _check_page(root, value, where)
        data = spec.get("data", [])
        if not isinstance(data, list) or not all(isinstance(d, str) and d for d in data):
            raise AgentError(f"{where}: `data` must be a list of database ids")
        found[app_id] = {"title": title or app_id, "description": description, kind: value,
                         "data": list(data)}
    return found


def _check_page(root: Path, page: str, where: str) -> None:
    """A page path `/raw` would serve from the agent's folder: no `..` out of it, no `.git`,
    no link leading out. It needn't exist."""
    try:
        attachments.inside(root, root / attachments.relative(root, page))
    except attachments.Outside:
        raise AgentError(f"{where}: `page` must be a file in the agent's folder") from None
    except (OSError, RuntimeError):  # a NUL byte, a link loop: as good as missing
        pass


# Describing them


def _iso(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")


def _clock() -> float:
    return time.time()


def _spec(agent: manifest.Agent, app_id: str) -> dict:
    spec = agent.apps.get(app_id)
    if spec is None:
        raise Refused(404, f"{agent.name} has no app {app_id!r}", "unknown_app")
    return spec


def _server(agent: manifest.Agent, app_id: str) -> dict:
    spec = _spec(agent, app_id)
    if "server" not in spec:
        raise Refused(400, f"{app_id!r} is a page, not a server: fetch it with /raw",
                      "not_server")
    return spec


def describe(agent: manifest.Agent, app_id: str, proc: "Process | None" = None) -> dict:
    """An app as the API lists it."""
    spec = _spec(agent, app_id)
    item = {"id": app_id, "title": spec["title"], "description": spec["description"],
            "kind": "server" if "server" in spec else "page", "data": list(spec["data"])}
    if "page" in spec:
        item["page"] = spec["page"]
        try:
            info = attachments.resolve(agent.path, spec["page"]).stat()
        except (OSError, attachments.Outside):
            item["exists"] = False
        else:
            item.update(exists=True, mtime=_iso(info.st_mtime))
        return item
    item["command"] = spec["server"]
    if proc is None:
        item.update(status="stopped", port=None, started_at=None, last_used=None,
                    exit_code=None)
    else:
        item.update(proc.state())
    return item


def log_path(agent: str, app_id: str) -> Path:
    """A server app's output, rewritten at each start; next to its agent's run logs."""
    return paths.logs_dir() / agent / "apps" / f"{app_id}.log"


def _last_lines(file: Path, count: int) -> list[str]:
    try:
        with file.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - LOG_WINDOW))
            text = stream.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return []
    lines = text.splitlines()
    if size > LOG_WINDOW and lines:
        lines = lines[1:]  # the first may be cut
    return lines[-count:]


# Running servers


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def environ(agent: manifest.Agent, port: int) -> dict[str, str]:
    """`tlon serve`'s environment for a server app, with where to listen, whose it is and the
    addresses of its agent's databases; never tlon's token."""
    from tlon import connections  # (it imports what imports this)

    env = connections.environ(agent)
    env.pop("TLON_SERVE_TOKEN", None)
    env.update(PORT=str(port), HOST="127.0.0.1", TLON_AGENT=agent.name)
    return env


class Process:
    """One start of a server app: its process group, port, state and last lines.

    `status` goes `starting` → `running` (its port accepts a connection) → `stopped` (asked
    to stop, or it exited 0) or `failed` (it exited otherwise, or wasn't ready in time). The
    group is signalled only while its leader is unreaped (`reaped`), so its id can't have been
    reused by then."""

    def __init__(self, agent: manifest.Agent, app_id: str, command: str):
        self.agent, self.app_id, self.command = agent, app_id, command
        self.status = "starting"
        self.port: int | None = None
        self.started_at = self.last_used = _clock()
        self.exit_code: int | None = None
        self.tail: deque[str] = deque(maxlen=TAIL)
        self.cond = threading.Condition()  # everything above, and the flags below
        self.popen: subprocess.Popen | None = None
        self.exited = False  # its leader ended (not reaped yet)
        self.reaped = False
        self.stopping = False  # asked to stop: ends `stopped`, not `failed`
        self.timed_out = False
        self._out = None  # the log file
        self._out_lock = threading.Lock()

    @property
    def settled(self) -> bool:
        return self.status not in LIVE

    def state(self) -> dict:
        with self.cond:
            state = {"status": self.status, "port": None if self.settled else self.port,
                     "started_at": _iso(self.started_at), "last_used": _iso(self.last_used),
                     "exit_code": self.exit_code}
            if self.status == "failed":
                state["last_lines"] = list(self.tail)[-FAILED_LINES:]
            return state

    def touch(self) -> None:
        with self.cond:
            if not self.settled:
                self.last_used = _clock()

    def _note(self, text: str) -> None:
        """A line of tlon's own in the log and the last lines."""
        line = f"tlon: {text}"
        with self._out_lock:
            if self._out and not self._out.closed:
                self._out.write(f"{line}\n".encode())
                self._out.flush()
        with self.cond:
            self.tail.append(line)

    def launch(self) -> None:
        """Start the command: no shell, in the agent's folder, in a process group of its
        own, its output to the log. Readiness and the end are watched in the background."""
        file = log_path(self.agent.name, self.app_id)
        file.parent.mkdir(parents=True, exist_ok=True)
        self._out = file.open("wb")
        with self.cond:
            if self.stopping:  # stopped before it started
                self._finish("stopped", None)
                return
            argv = shlex.split(self.command)
            self.port = free_port()
            self._note(f"starting {self.command} on port {self.port}")
            try:
                self.popen = subprocess.Popen(
                    argv, cwd=self.agent.path, env=environ(self.agent, self.port),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=True)
            except OSError as exc:
                self._note(f"couldn't start {argv[0]}: {exc.strerror or type(exc).__name__}")
                self._finish("failed", 127 if isinstance(exc, FileNotFoundError) else 126)
                return
        reader = threading.Thread(target=self._read, daemon=True)
        reader.start()
        threading.Thread(target=self._watch, args=(reader,), daemon=True).start()

    def _finish(self, status: str, code: int | None) -> None:
        with self.cond:
            self.status, self.exit_code = status, code
            self.cond.notify_all()
        with self._out_lock:
            if self._out:
                self._out.close()

    def _read(self) -> None:
        for raw in iter(lambda: self.popen.stdout.readline(LINE_BYTES), b""):
            with self._out_lock:
                if not self._out.closed:
                    self._out.write(raw)
                    self._out.flush()
            with self.cond:
                self.tail.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
        self.popen.stdout.close()

    def _ended(self) -> bool:
        """Whether the leader has exited, without reaping it."""
        try:
            return os.waitid(os.P_PID, self.popen.pid,
                             os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True

    def _watch(self, reader: threading.Thread) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while not self._ended():
            with self.cond:
                if self.stopping:
                    break
            if _accepts(self.port):
                with self.cond:
                    if self.status == "starting":
                        self.status = "running"
                        self.cond.notify_all()
                break
            if time.monotonic() >= deadline:
                self._note(f"not listening on port {self.port} after {READY_TIMEOUT_S:g}s: "
                           "stopping it")
                with self.cond:
                    self.timed_out = True
                threading.Thread(target=self._terminate, daemon=True).start()
                break
            time.sleep(POLL_S)
        try:
            os.waitid(os.P_PID, self.popen.pid, os.WEXITED | os.WNOWAIT)
        except ChildProcessError:
            pass
        with self.cond:
            self.exited = True
            self._signal(signal.SIGKILL)  # whatever it left running in its group
            self.reaped = True
            self.cond.notify_all()
        code = self.popen.wait()
        reader.join(timeout=2)
        with self.cond:
            ready = self.status == "running"
            if self.stopping:
                status = "stopped"
            elif self.timed_out or not ready or code != 0:
                status = "failed"
            else:
                status = "stopped"
        if status == "stopped":
            self._note("stopped")
        elif not self.timed_out:
            self._note(f"exited with {code}" + ("" if ready else " before it was ready"))
        self._finish(status, code)

    def _signal(self, sig: int) -> None:
        """Signal its whole group (hold `cond`)."""
        if self.popen is not None and not self.reaped:
            try:
                os.killpg(self.popen.pid, sig)
            except OSError:  # gone already
                pass

    def _terminate(self) -> None:
        with self.cond:
            self._signal(signal.SIGTERM)
        self._end(time.monotonic() + STOP_GRACE_S)

    def ask_stop(self) -> bool:
        """SIGTERM its group, as a stop; False if it isn't running."""
        with self.cond:
            if self.settled:
                return False
            self.stopping = True
            self._signal(signal.SIGTERM)
            self.cond.notify_all()
            return True

    def _end(self, until: float) -> None:
        """After SIGTERM: SIGKILL the group if its leader is still there at `until`, then
        wait for it to be settled."""
        with self.cond:
            if not self.cond.wait_for(lambda: self.exited or self.settled,
                                      max(0.0, until - time.monotonic())):
                self._note(f"still running {STOP_GRACE_S:g}s after SIGTERM: killing it")
                self._signal(signal.SIGKILL)
            self.cond.wait_for(lambda: self.settled, STOP_GRACE_S)

    def stop(self) -> None:
        if self.ask_stop():
            self._end(time.monotonic() + STOP_GRACE_S)

    def wait_started(self) -> None:
        with self.cond:
            self.cond.wait_for(lambda: self.status != "starting",
                               READY_TIMEOUT_S + 2 * STOP_GRACE_S)


class Servers:
    """The server apps one `tlon serve` has started, by agent and app id. None starts on its
    own; each stops after `IDLE_STOP_S` without a start or touch, and all stop with
    `stop_all` (when `tlon serve` exits)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._procs: dict[tuple[str, str], Process] = {}
        self._closed = False
        self._done = threading.Event()
        self._reaper: threading.Thread | None = None

    def _get(self, agent: str, app_id: str) -> Process | None:
        with self._lock:
            return self._procs.get((agent, app_id))

    def items(self, agent: manifest.Agent) -> list[dict]:
        return [describe(agent, app_id, self._get(agent.name, app_id)) for app_id in agent.apps]

    def item(self, agent: manifest.Agent, app_id: str) -> dict:
        return describe(agent, app_id, self._get(agent.name, app_id))

    def start(self, agent: manifest.Agent, app_id: str) -> dict:
        """Start a server app, or touch it if it's already starting or running; its item
        once it's running or has failed."""
        spec = _server(agent, app_id)
        with self._lock:
            if self._closed:
                raise Refused(503, "tlon serve is stopping", "stopping")
            proc = self._procs.get((agent.name, app_id))
            fresh = proc is None or proc.settled
            if fresh:
                proc = self._procs[(agent.name, app_id)] = Process(
                    agent, app_id, spec["server"])
                if self._reaper is None:
                    self._reaper = threading.Thread(target=self._reap, daemon=True)
                    self._reaper.start()
            else:
                proc.touch()
        if fresh:
            try:
                proc.launch()
            except BaseException:  # its log can't be written, say: don't leave it starting
                proc._finish("failed", None)
                raise
        proc.wait_started()
        return self.item(agent, app_id)

    def stop(self, agent: manifest.Agent, app_id: str) -> dict:
        _server(agent, app_id)
        proc = self._get(agent.name, app_id)
        if proc:
            proc.stop()
        return self.item(agent, app_id)

    def touch(self, agent: manifest.Agent, app_id: str) -> dict:
        _server(agent, app_id)
        proc = self._get(agent.name, app_id)
        if proc:
            proc.touch()
        return self.item(agent, app_id)

    def port(self, agent: manifest.Agent, app_id: str) -> int:
        """Where a running server app listens; asking counts as using it."""
        _server(agent, app_id)
        proc = self._get(agent.name, app_id)
        if proc is None or proc.status != "running":
            raise Refused(409, f"{app_id!r} isn't running: start it first", "not_running")
        proc.touch()
        return proc.port

    def log(self, agent: manifest.Agent, app_id: str, count: int = LOG_LINES) -> dict:
        """The last lines of a server app's output, from its latest start."""
        _server(agent, app_id)
        proc = self._get(agent.name, app_id)
        return {"id": app_id, "status": proc.state()["status"] if proc else "stopped",
                "lines": _last_lines(log_path(agent.name, app_id), count)}

    def idle(self, now: float | None = None) -> list[Process]:
        """Running servers nobody has started or touched for `IDLE_STOP_S`."""
        now = _clock() if now is None else now
        with self._lock:
            procs = list(self._procs.values())
        return [p for p in procs if p.status == "running" and now - p.last_used >= IDLE_STOP_S]

    def reap(self, now: float | None = None) -> None:
        for proc in self.idle(now):
            proc._note(f"unused for {IDLE_STOP_S / 60:g} minutes: stopping it")
            proc.stop()

    def _reap(self) -> None:
        while not self._done.wait(min(60, IDLE_STOP_S / 4)):
            self.reap()

    def stop_all(self) -> None:
        """Stop every server, at once: SIGTERM, then SIGKILL what's left after
        `STOP_GRACE_S`. No more start after this."""
        with self._lock:
            self._closed = True
            procs = list(self._procs.values())
        self._done.set()
        asked = [p for p in procs if p.ask_stop()]
        until = time.monotonic() + STOP_GRACE_S
        for proc in asked:
            proc._end(until)
