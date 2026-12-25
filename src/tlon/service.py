"""`tlon service`: keep `tlon serve` running in the background, so it outlives the terminal,
app or SSH connection that started it: as a systemd user service on Linux (it starts again at
boot, with lingering on), as a launchd LaunchAgent on macOS (at login). Apps install and query
it: every command is non-interactive, safe to repeat, and prints JSON with `--json`.

The unit is `~/.config/systemd/user/tlon-serve.service`, the LaunchAgent
`~/Library/LaunchAgents/com.alejandro.tlon-serve.plist`. Either runs `tlon serve --port <port>`
with the PATH of your login shell, so the harnesses you installed are found. The service opens
nothing to the network by itself (`remote` does, once you turn it on); clients read its URL and
token from `~/.tlon/.cache/serve.json`, over SSH for another machine's.
"""

import json
import os
import plistlib
import pwd
import subprocess
import sys
import time
from pathlib import Path

from tlon import AgentError, launchd, paths, systemd

UNIT = "tlon-serve.service"
DEFAULT_PORT = 7777
WAIT = 20.0  # seconds to wait for a started server to write serve.json
STOP_WAIT = 35.0  # and for a stopped one to end its chats and apps (launchd's ExitTimeOut is 30)
HEADER = "# Written by `tlon service install`; run it again to update this file."


def _mac() -> bool:
    return not os.environ.get("TLON_SYSTEMD_DIR") and sys.platform == "darwin"


def unit_file() -> Path:
    return launchd.serve_path() if _mac() else systemd.directory() / UNIT


def _shown(path: Path | str) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def check() -> None:
    """There must be something to run it: launchd (macOS) or systemd (Linux)."""
    if _mac():
        return
    if not os.environ.get("TLON_SYSTEMD_DIR") and not sys.platform.startswith("linux"):
        raise AgentError("`tlon service` runs tlon serve with launchd on macOS and systemd on "
                         "Linux, not here")
    systemd.check()


def login_path() -> str:
    """The PATH your login shell sets up (where uv, npm or a harness's installer put their
    tools), which a non-interactive SSH command usually lacks. Empty if it can't be read."""
    try:
        shell = os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell or "/bin/sh"
    except KeyError:
        shell = "/bin/sh"
    try:
        result = subprocess.run([shell, "-l", "-i", "-c", "env"], capture_output=True,
                                text=True, timeout=10, stdin=subprocess.DEVNULL,
                                errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [line for line in result.stdout.splitlines() if line.startswith("PATH=")]
    return lines[-1].removeprefix("PATH=") if lines else ""


def service_path(exe: str) -> str:
    """The PATH the service runs with: your login shell's, then this command's, then the
    folder `tlon` is in and ~/.local/bin, each folder once."""
    extra = [os.path.dirname(exe), str(Path.home() / ".local/bin")]
    joined = os.pathsep.join(p for p in (login_path(), os.environ.get("PATH", ""), *extra) if p)
    return launchd.durable_path(joined)


def unit(exe: str, port: int, path_env: str) -> str:
    environment = [f"Environment={systemd.quote('PATH=' + path_env, command=False)}"]
    if os.environ.get("TLON_HOME"):
        environment.append(
            f"Environment={systemd.quote('TLON_HOME=' + str(paths.home()), command=False)}")
    if os.environ.get("XDG_DATA_HOME"):  # where `remote`'s files are: the CLI's and its own
        value = f"XDG_DATA_HOME={os.environ['XDG_DATA_HOME']}"
        environment.append(f"Environment={systemd.quote(value, command=False)}")
    args = [exe, "serve", "--port", str(port)]
    return "\n".join([
        HEADER,
        "[Unit]",
        f"Description=tlon serve: the tlon API on 127.0.0.1:{port}",
        "",
        "[Service]",
        f"ExecStart={' '.join(systemd.quote(a) for a in args)}",
        f"WorkingDirectory={systemd.escape(str(Path.home()))}",
        *environment,
        "Restart=on-failure",
        "RestartSec=5",
        # Only tlon serve gets the stop signal: runs it started outlive it, as on a Mac.
        "KillMode=process",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])


def _property(name: str) -> str:
    result = systemd._systemctl("show", UNIT, f"--property={name}", "--value")
    return result.stdout.strip() if result.returncode == 0 else ""


def _serve_info() -> dict | None:
    try:
        return json.loads((paths.cache_dir() / "serve.json").read_text())
    except (OSError, ValueError):
        return None


def _port_of(text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            try:
                args = systemd.unquote(line.removeprefix("ExecStart="))
            except ValueError:
                return None
            if "--port" in args[:-1]:
                value = args[args.index("--port") + 1]
                return int(value) if value.isdigit() else None
    return None


def state(warnings: list[str] | None = None, changed: str | None = None) -> dict:
    """What `tlon service status` reports."""
    if _mac():
        return _mac_state(warnings, changed)
    file = unit_file()
    installed = file.is_file()
    text = file.read_text(encoding="utf-8", errors="replace") if installed else ""
    active = systemd._systemctl("is-active", UNIT).stdout.strip() if installed else ""
    enabled = systemd._systemctl("is-enabled", UNIT).stdout.strip() if installed else ""
    pid = _property("MainPID") if active == "active" else ""
    info = _serve_info()
    served = info if info and pid.isdigit() and info.get("pid") == int(pid) else None
    return {
        "unit": UNIT,
        "file": _shown(file),
        "installed": installed,
        "enabled": enabled == "enabled",
        "running": active == "active",
        "state": active or ("not installed" if not installed else "unknown"),
        "changed": changed,
        "port": _port_of(text),
        "pid": int(pid) if pid.isdigit() and int(pid) > 0 else None,
        "url": served.get("url") if served else None,
        "serve_json": _shown(paths.cache_dir() / "serve.json"),
        "linger": None if os.environ.get("TLON_SYSTEMD_DIR") else systemd.linger(),
        "warnings": warnings or [],
    }


def _mac_state(warnings: list[str] | None = None, changed: str | None = None) -> dict:
    """`state` with launchd, in systemd's words."""
    file = unit_file()
    plist = launchd.read(file)
    job = launchd.loaded(launchd.SERVE_LABEL) if plist else None
    pid = job["pid"] if job else None
    info = _serve_info()
    served = info if info and pid and info.get("pid") == pid else None
    args = (plist or {}).get("ProgramArguments") or []
    port = args[args.index("--port") + 1] if "--port" in args[:-1] else ""
    return {
        "unit": launchd.SERVE_LABEL,
        "file": _shown(file),
        "installed": plist is not None,
        "enabled": plist is not None and launchd.enabled(launchd.SERVE_LABEL),
        "running": pid is not None,
        "state": ("not installed" if plist is None else "active" if pid
                  else "failed" if job and job["failed"] else "inactive"),
        "changed": changed,
        "port": int(port) if port.isdigit() else None,
        "pid": pid,
        "url": served.get("url") if served else None,
        "serve_json": _shown(paths.cache_dir() / "serve.json"),
        "linger": None,
        "warnings": warnings or [],
    }


def _mac_stop() -> None:
    """Unload it and wait until it's gone: launchd refuses to load a job that's still ending."""
    launchd.unload(launchd.serve_path())
    deadline = time.monotonic() + STOP_WAIT
    while launchd.loaded(launchd.SERVE_LABEL) and time.monotonic() < deadline:
        time.sleep(0.2)


def _mac_start(wait: float, again: bool = False) -> list[str]:
    """Load it if it isn't running (or `again`), and wait for its server; what went wrong."""
    job = launchd.loaded(launchd.SERVE_LABEL)
    if again or not (job and job["pid"]):
        _mac_stop()
        launchd.enable(launchd.SERVE_LABEL)
        launchd.load(launchd.serve_path())
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        job, info = launchd.loaded(launchd.SERVE_LABEL), _serve_info()
        if job and job["pid"] and info and info.get("pid") == job["pid"]:
            return []
        if job and job["failed"]:
            break
        time.sleep(0.2)
    return [f"tlon serve didn't start; see {_shown(launchd.serve_log())}"]


def _mac_install(port: int, wait: float) -> dict:
    exe = launchd.executable()
    data = plistlib.dumps(launchd.serve_plist(exe, port, service_path(exe)))
    file = unit_file()
    old = file.read_bytes() if file.is_file() else None
    changed = None if old == data else ("updated" if old is not None else "installed")
    if changed:
        file.parent.mkdir(parents=True, exist_ok=True)
        launchd.serve_log().parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    return _mac_state(_mac_start(wait, again=changed is not None), changed)


def _wait_for_server(deadline: float) -> bool:
    """Wait until the service's tlon serve has written serve.json; True once it has."""
    while time.monotonic() < deadline:
        pid = _property("MainPID")
        info = _serve_info()
        if pid.isdigit() and int(pid) > 0 and info and info.get("pid") == int(pid):
            return True
        if systemd._systemctl("is-active", UNIT).stdout.strip() in ("failed", "inactive"):
            return False
        time.sleep(0.2)
    return False


def _linger(warnings: list[str]) -> None:
    """Turn lingering on if this user may (polkit often allows it for yourself), so the
    service starts at boot and survives logout; else say how."""
    if os.environ.get("TLON_SYSTEMD_DIR") or systemd.linger() is not False:
        return
    try:
        subprocess.run(["loginctl", "--no-ask-password", "enable-linger", systemd.user()],
                       capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if systemd.linger() is False:
        warnings.append("lingering is off, so tlon serve stops when you log out and doesn't "
                        f"start at boot; turn it on with `sudo loginctl enable-linger "
                        f"{systemd.user()}`")


def _started(warnings: list[str], wait: float) -> None:
    if not _wait_for_server(time.monotonic() + wait):
        warnings.append("tlon serve didn't start; see `journalctl --user -u tlon-serve`")


def install(port: int = DEFAULT_PORT, wait: float = WAIT) -> dict:
    """Write the unit (if it changed), enable it and make sure it runs. Repeating it changes
    nothing: `changed` is `installed`, `updated` or None."""
    check()
    if not 0 < port < 65536:
        raise AgentError("--port must be from 1 to 65535: clients find the server by it")
    if _mac():
        return _mac_install(port, wait)
    exe = launchd.executable()
    text = unit(exe, port, service_path(exe))
    file = unit_file()
    old = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else None
    changed = None if old == text else ("updated" if old is not None else "installed")
    if changed:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        systemd.systemctl("daemon-reload")
    systemd.systemctl("enable", UNIT)
    warnings: list[str] = []
    _linger(warnings)
    if changed == "updated":
        systemd.systemctl("restart", UNIT)
    elif systemd._systemctl("is-active", UNIT).stdout.strip() != "active":
        systemd.systemctl("start", UNIT)
    _started(warnings, wait)
    return state(warnings, changed)


def _installed() -> None:
    check()
    if not unit_file().is_file():
        raise AgentError("tlon serve isn't installed as a service; run `tlon service install`")


def start(wait: float = WAIT) -> dict:
    _installed()
    if _mac():
        return _mac_state(_mac_start(wait))
    systemd.systemctl("start", UNIT)
    warnings: list[str] = []
    _started(warnings, wait)
    return state(warnings)


def stop() -> dict:
    _installed()
    if _mac():
        _mac_stop()
        return _mac_state()
    systemd.systemctl("stop", UNIT)
    return state()


def restart(wait: float = WAIT) -> dict:
    _installed()
    if _mac():
        return _mac_state(_mac_start(wait, again=True))
    systemd.systemctl("restart", UNIT)
    warnings: list[str] = []
    _started(warnings, wait)
    return state(warnings)


def status() -> dict:
    check()
    return state()


def uninstall() -> dict:
    """Stop and disable the service and delete its unit; a no-op if it isn't installed."""
    check()
    file = unit_file()
    if not file.is_file():
        return state(changed=None)
    if _mac():
        _mac_stop()
        file.unlink(missing_ok=True)
        return _mac_state(changed="removed")
    systemd._systemctl("disable", "--now", UNIT)
    file.unlink(missing_ok=True)
    systemd._systemctl("daemon-reload")
    return state(changed="removed")


def describe(data: dict) -> str:
    """The human version of `state`'s JSON."""
    if not data["installed"]:
        lines = ["tlon serve isn't installed as a service"
                 + ("" if data["changed"] != "removed" else " (removed)"),
                 "install it with `tlon service install`"]
    else:
        did = {"installed": "installed and started", "updated": "updated and restarted"}
        head = f"tlon serve: {data['state']}"
        if data["changed"] in did:
            head += f" ({did[data['changed']]})"
        lines = [head, f"unit: {data['file']} ({'enabled' if data['enabled'] else 'disabled'})"]
        if data["url"]:
            lines.append(f"url: {data['url']} (token in {data['serve_json']})")
    lines += [f"warning: {w}" for w in data["warnings"]]
    if data["installed"] and data["linger"] is False and not data["warnings"]:
        lines.append(f"note: {systemd.LINGER_HINT.format(user=systemd.user())}")
    return "\n".join(lines)
