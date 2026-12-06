"""`tlon serve`: the local API that apps (tlon-app) use to read and, later, drive agents.

Every route is under `/api/v1` and needs the token printed at startup, sent as
`Authorization: Bearer <token>` (or `?token=` where headers can't be set, such as
EventSource). See docs/reference/api.md for the routes and their JSON.

It binds to 127.0.0.1 and rejects other Host headers (DNS rebinding). CORS allows any
origin: the token, not the origin, is what grants access, and no cookies are involved.
"""

import functools
import hmac
import json
import os
import secrets
import signal
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from tlon import AgentError, __version__, harnesses, paths, registry, runs, status

API = "v1"
RUNS_LIMIT = 100


class NotFound(LookupError):
    pass


class BadRequest(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _known(name: str) -> None:
    if name not in registry.load():
        raise NotFound(f"unknown agent {name!r}")


def agent_status(name: str) -> dict:
    _known(name)
    return status.collect(name)["agents"][0]


def agent_runs(name: str, limit: int = RUNS_LIMIT) -> list[dict]:
    _known(name)
    now = _now()
    mine = [r for r in runs.history() if r.get("agent") == name]
    return [status.run_summary(r, now) for r in reversed(mine[-limit:])]


def agent_threads(name: str) -> list[dict]:
    """The agent's conversations: runs grouped by harness session, newest first. A run, its
    retries and later resumes share one session, so they are one thread."""
    _known(name)
    now = _now()
    groups: dict[str, list[dict]] = {}
    for run in runs.history():
        if run.get("agent") == name and run.get("session_id"):
            groups.setdefault(run["session_id"], []).append(run)
    threads = []
    for session_id, group in groups.items():
        first, last = group[0], status.run_summary(group[-1], now)
        title = _first_line(first.get("prompt")) or _opening(first.get("harness"), session_id) \
            or first.get("job") or first.get("mode") or "-"
        threads.append({
            "session_id": session_id,
            "harness": first.get("harness"),
            "title": title,
            "kinds": sorted({r.get("job") or r.get("mode") or "-" for r in group}),
            "runs": len(group),
            "started_at": first["started_at"],
            "last_at": last["ended_at"] or last["started_at"],
            "last_status": last["status"],
        })
    return sorted(threads, key=lambda t: t["last_at"], reverse=True)


def _first_line(text: str | None) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0][:80] if lines else ""


def _opening(harness_name: str | None, session_id: str) -> str:
    """The first message of a saved session: the title of a chat, which has no prompt."""
    harness = harnesses.ADAPTERS.get(harness_name or "")
    file = harness.session_file(session_id) if harness else None
    if not file:
        return ""
    stat = file.stat()
    return _opening_of(harness_name, str(file), stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=256)
def _opening_of(harness_name: str, file: str, mtime_ns: int, size: int) -> str:
    """Cached per file version: a session is parsed again only when it changes."""
    text = Path(file).read_text(encoding="utf-8", errors="replace")
    steps = harnesses.ADAPTERS[harness_name].thread(text)
    return next((_first_line(s["text"]) for s in steps if s["kind"] == "user"), "")


def thread(session_id: str, since: int = 0) -> dict:
    """A conversation as the harness saved it, with the tlon runs that took part. `since`
    skips steps the client already has, so a live view can fetch only what's new."""
    now = _now()
    group = [r for r in runs.history() if r.get("session_id") == session_id]
    if not group:
        raise NotFound(f"no run recorded session {session_id!r}")
    harness = harnesses.ADAPTERS.get(group[0].get("harness", ""))
    file = harness.session_file(session_id) if harness else None
    steps = harness.thread(file.read_text(encoding="utf-8", errors="replace")) if file else []
    summaries = [status.run_summary(r, now) for r in group]
    return {
        "session_id": session_id,
        "agent": group[0].get("agent"),
        "harness": group[0].get("harness"),
        "file": str(file) if file else None,
        "runs": summaries,
        "live": any(s["status"] == "running" for s in summaries),
        "total": len(steps),
        "since": since,
        "steps": steps[since:],
    }


def run_detail(ref: str) -> dict:
    try:
        run = runs.find(ref)
    except AgentError as exc:
        raise NotFound(str(exc)) from None
    detail = status.run_summary(run, _now())
    detail.update(agent=run.get("agent"), prompt=run.get("prompt"),
                  session_id=run.get("session_id"), final_text="", transcript=[])
    log = Path(run["log"]) if run.get("log") else None
    harness = harnesses.ADAPTERS.get(run.get("harness", ""))
    if log and log.is_file() and harness:
        output = log.read_text(encoding="utf-8", errors="replace")
        detail["final_text"] = harness.final_text(output)
        detail["transcript"] = harness.transcript(output)
    return detail


def agent_file(name: str, relative: str) -> dict:
    """Only files the agent loads: its context files and its skills' SKILL.md."""
    try:
        agent = registry.get(name)
    except AgentError as exc:
        raise NotFound(str(exc)) from None
    allowed = {f.relative_to(agent.path).as_posix() if f.is_relative_to(agent.path) else str(f): f
               for f in agent.context}
    if agent.skills and agent.skills.is_dir():
        for skill in sorted(agent.skills.iterdir()):
            file = skill / "SKILL.md"
            if file.is_file():
                allowed[f"skills/{skill.name}/SKILL.md"] = file
    if relative not in allowed:
        raise NotFound(f"{relative!r} isn't one of {name}'s context files or skills")
    file = allowed[relative]
    return {"path": relative, "file": str(file), "text": file.read_text(encoding="utf-8")}


def _int(query: dict, key: str, default: int, low: int, high: int) -> int:
    raw = query.get(key, [str(default)])[0]
    try:
        value = int(raw)
    except ValueError:
        raise BadRequest(f"`{key}` must be a whole number") from None
    if not low <= value <= high:
        raise BadRequest(f"`{key}` must be from {low} to {high}")
    return value


def route(parts: list[str], query: dict):
    """The JSON for a GET under /api/v1; `parts` are the path segments after it."""
    match parts:
        case []:
            return {"name": "tlon", "api": API, "version": __version__}
        case ["status"]:
            return status.collect()
        case ["agents", name]:
            return agent_status(name)
        case ["agents", name, "runs"]:
            return agent_runs(name, _int(query, "limit", RUNS_LIMIT, 1, 1000))
        case ["agents", name, "threads"]:
            return agent_threads(name)
        case ["agents", name, "files"]:
            return agent_file(name, query.get("path", [""])[0])
        case ["runs", ref]:
            return run_detail(ref)
        case ["threads", session_id]:
            return thread(session_id, _int(query, "since", 0, 0, 10**7))
    raise NotFound("not found")


class Handler(BaseHTTPRequestHandler):
    server_version = "tlon"
    token = ""  # set by make_server

    def log_message(self, format, *args):
        pass

    def _send(self, code: int, data) -> None:
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _token_ok(self, query: dict) -> bool:
        header = self.headers.get("Authorization", "")
        given = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
        given = given or query.get("token", [""])[0]
        return bool(given) and hmac.compare_digest(given, self.token)

    def do_OPTIONS(self):  # CORS preflight: no token needed to ask what's allowed
        if not self._host_ok():
            return self._send(403, {"error": "tlon only answers on localhost"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "tlon only answers on localhost"})
        url = urlparse(self.path)
        query = parse_qs(url.query)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        if parts[:2] != ["api", API]:
            return self._send(404, {"error": f"the API is under /api/{API}"})
        if not self._token_ok(query):
            return self._send(401, {"error": "missing or wrong token"})
        try:
            return self._send(200, route(parts[2:], query))
        except NotFound as exc:
            return self._send(404, {"error": str(exc).strip("'\"")})
        except BadRequest as exc:
            return self._send(400, {"error": str(exc)})
        except (AgentError, OSError) as exc:
            return self._send(500, {"error": str(exc)})


def make_server(port: int, token: str) -> ThreadingHTTPServer:
    handler = type("TokenHandler", (Handler,), {"token": token})
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError as exc:
        raise AgentError(f"can't listen on port {port} ({exc.strerror}); "
                         "pick another with --port") from None


def info_file() -> Path:
    """Where a running server leaves its URL and token, so an app can attach to it."""
    return paths.cache_dir() / "serve.json"


def serve(port: int) -> int:
    token = os.environ.get("TLON_SERVE_TOKEN") or secrets.token_urlsafe(24)
    server = make_server(port, token)
    info = {"url": f"http://127.0.0.1:{server.server_address[1]}/api/{API}", "token": token,
            "api": API, "pid": os.getpid()}
    file = info_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(info, out)
    # One JSON line on stdout for a parent process (the app) to read; the rest on stderr.
    print(json.dumps(info), flush=True)
    print(f"tlon serve: {info['url']} (token in {file}; Ctrl-C to stop)", file=sys.stderr)

    def stop(signum, frame):  # an app stops its server with SIGTERM: clean up as for Ctrl-C
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if json.loads(file.read_text()).get("pid") == os.getpid():
                file.unlink()
        except (OSError, ValueError):
            pass
    return 0
