"""`tlon ui`: a read-only dashboard served on localhost.

One static page (`ui.html`) reads a small JSON API built on `status`:

    GET /api/status                    every agent, as `tlon status --json`
    GET /api/agents/<name>/runs        that agent's runs, newest first
    GET /api/agents/<name>/file?path=  one of its context files or skills' SKILL.md
    GET /api/runs/<id>                 a run: summary, prompt, final reply and transcript

It binds to 127.0.0.1 and rejects other Host headers, so other sites in the browser can't
read it (DNS rebinding). Nothing in it changes an agent.
"""

import json
import sys
import threading
import webbrowser
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from tlon import AgentError, harnesses, registry, runs, status

RUNS_LIMIT = 100


def agent_runs(name: str) -> list[dict]:
    if name not in registry.load():
        raise LookupError(f"unknown agent {name!r}")
    now = datetime.now(UTC)
    mine = [r for r in runs.history() if r.get("agent") == name]
    return [status.run_summary(r, now) for r in reversed(mine[-RUNS_LIMIT:])]


def run_detail(ref: str) -> dict:
    try:
        run = runs.find(ref)
    except AgentError as exc:
        raise LookupError(str(exc)) from None
    detail = status.run_summary(run, datetime.now(UTC))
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
        raise LookupError(str(exc)) from None
    allowed = {f.relative_to(agent.path).as_posix() if f.is_relative_to(agent.path) else str(f): f
               for f in agent.context}
    if agent.skills and agent.skills.is_dir():
        for skill in sorted(agent.skills.iterdir()):
            file = skill / "SKILL.md"
            if file.is_file():
                allowed[f"skills/{skill.name}/SKILL.md"] = file
    if relative not in allowed:
        raise LookupError(f"{relative!r} isn't one of {name}'s context files or skills")
    file = allowed[relative]
    return {"path": relative, "file": str(file), "text": file.read_text(encoding="utf-8")}


class Handler(BaseHTTPRequestHandler):
    server_version = "tlon-ui"

    def log_message(self, format, *args):  # quiet: one line per request is noise here
        pass

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def do_GET(self):
        port = self.server.server_address[1]
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return self._json(403, {"error": "tlon ui only answers on localhost"})
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.strip("/").split("/") if p]
        try:
            if not parts:
                page = resources.files("tlon").joinpath("ui.html").read_bytes()
                return self._send(200, page, "text/html; charset=utf-8")
            if parts == ["api", "status"]:
                return self._json(200, status.collect())
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "runs":
                return self._json(200, agent_runs(parts[2]))
            if len(parts) == 4 and parts[:2] == ["api", "agents"] and parts[3] == "file":
                path = parse_qs(url.query).get("path", [""])[0]
                return self._json(200, agent_file(parts[2], path))
            if len(parts) == 3 and parts[:2] == ["api", "runs"]:
                return self._json(200, run_detail(parts[2]))
            return self._json(404, {"error": "not found"})
        except LookupError as exc:
            return self._json(404, {"error": str(exc).strip("'\"")})
        except (AgentError, OSError) as exc:
            return self._json(500, {"error": str(exc)})


def make_server(port: int) -> ThreadingHTTPServer:
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise AgentError(f"can't listen on port {port} ({exc.strerror}); "
                         "pick another with --port") from None


def serve(port: int, open_browser: bool) -> int:
    server = make_server(port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"tlon ui: {url} (read-only; Ctrl-C to stop)", file=sys.stderr)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
