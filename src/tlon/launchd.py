"""Generate, install and remove the launchd jobs that run agents on a schedule (macOS).

One of the two scheduler backends (`scheduler`); `systemd` is the other. Both offer `NAME`,
`entry`, `install`, `reinstall`, `installed`, `remove`, `state`, `arguments`, `check` and
`note`."""

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

from tlon import AgentError, catchup, paths, schedule
from tlon.manifest import Agent

NAME = "launchd"
PREFIX = "com.alejandro.tlon."
# Fields that decide what a job does; other fields (PATH, log paths) may differ harmlessly.
DEFINING = ("ProgramArguments", "WorkingDirectory", "StartCalendarInterval", "RunAtLoad")


def directory() -> Path:
    return Path(os.environ.get("TLON_LAUNCH_AGENTS_DIR") or Path.home() / "Library/LaunchAgents")


def label(agent: str, job: str) -> str:
    return f"{PREFIX}{agent}.{job}"


def plist_path(agent: str, job: str) -> Path:
    return directory() / f"{label(agent, job)}.plist"


entry = plist_path  # the file that says a job is installed


def job_log(agent: str, job: str, stream: str) -> Path:
    return paths.logs_dir() / agent / f"{job}.{stream}.log"


def durable_path(path: str | None = None) -> str:
    """The current PATH (or `path`) with symlinks resolved (e.g. per-shell fnm dirs) and
    missing dirs dropped, so tools found now are still found when launchd runs the job."""
    seen: list[str] = []
    for entry in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep):
        real = os.path.realpath(entry) if entry else ""
        if real and os.path.isdir(real) and real not in seen:
            seen.append(real)
    for fallback in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if fallback not in seen:
            seen.append(fallback)
    return os.pathsep.join(seen)


def executable() -> str:
    """The `tlon` a scheduler (or a service) should run: the one on PATH, else the one running
    now (a non-interactive SSH shell often has no ~/.local/bin on PATH), else uv's usual
    place for it."""
    exe = shutil.which("tlon")
    if exe:
        return exe
    for candidate in (sys.argv[0] if Path(sys.argv[0]).name == "tlon" else "",
                      str(Path.home() / ".local/bin/tlon")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    raise AgentError("`tlon` isn't on PATH; install it with `uv tool install`")


def plist(agent: Agent, job: str, exe: str, path_env: str) -> dict:
    spec = agent.jobs[job]
    return {
        "Label": label(agent.name, job),
        # The prompt and retries are read from agent.toml when it runs; `--scheduled` lets a
        # paused job skip the run.
        "ProgramArguments": [exe, "run", agent.name, "--job", job, "--scheduled"],
        "WorkingDirectory": str(agent.path),
        "StartCalendarInterval": schedule.parse(spec["schedule"]).launchd(),
        # launchd runs a time missed during sleep on wake, but forgets one missed while the
        # Mac was off or logged out. Starting at every load (login) lets `--scheduled`
        # catch that up; it runs only when a time was missed (`catchup`).
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": path_env},
        "StandardOutPath": str(job_log(agent.name, job, "out")),
        "StandardErrorPath": str(job_log(agent.name, job, "err")),
        "ProcessType": "Background",
    }


def read(path: Path) -> dict | None:
    try:
        return plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException):
        return None


def same_job(existing: dict | None, wanted: dict) -> bool:
    """True if the installed job does what the manifest says. Which `tlon` it runs doesn't
    matter (an installed one or a dev checkout's), as long as that file still exists."""
    if existing is None:
        return False
    args, want = existing.get("ProgramArguments") or [], wanted.get("ProgramArguments") or []
    if not args or not Path(args[0]).exists() or args[1:] != want[1:]:
        return False
    return all(existing.get(k) == wanted.get(k) for k in DEFINING if k != "ProgramArguments")


def install(agent: Agent, job: str, exe: str, path_env: str, dry_run: bool = False) -> str | None:
    """Write the job's plist and load it: `add` or `update`, or None if it was up to date."""
    path = plist_path(agent.name, job)
    data = plistlib.dumps(plist(agent, job, exe, path_env))
    if path.exists() and path.read_bytes() == data:
        return None
    change = "update" if path.exists() else "add"
    if not dry_run:
        # Loading may start the job at once; times before now must not count (`catchup`).
        catchup.mark(agent.name, job, agent.jobs[job]["schedule"])
        path.parent.mkdir(parents=True, exist_ok=True)
        job_log(agent.name, job, "out").parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        load(path)
    return change


def reinstall(agent: Agent, job: str) -> bool:
    """Update an installed job after its agent.toml changed, keeping the `tlon` and PATH that
    `tlon schedule` gave it. A job that isn't installed is left alone. True if it changed."""
    path = plist_path(agent.name, job)
    existing = read(path) if path.exists() else None
    if existing is None:
        return False
    args = existing.get("ProgramArguments") or []
    exe = args[0] if args and Path(args[0]).exists() else executable()
    path_env = (existing.get("EnvironmentVariables") or {}).get("PATH") or durable_path()
    return install(agent, job, exe, path_env) is not None


def installed() -> list[Path]:
    return sorted(directory().glob(f"{PREFIX}*.plist"))


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def load(path: Path) -> None:
    _launchctl("bootout", _domain(), str(path))  # fine if it wasn't loaded
    result = _launchctl("bootstrap", _domain(), str(path))
    if result.returncode:
        raise AgentError(f"launchctl couldn't load {path.name}: {result.stderr.strip()}")


def unload(path: Path) -> None:
    _launchctl("bootout", _domain(), str(path))


def remove(path: Path) -> None:
    """Unload an installed job and delete its plist."""
    unload(path)
    path.unlink(missing_ok=True)


# The daily backup (`backups`): one job of tlon's own, not an agent's. Its label is outside
# `PREFIX`, so `installed` never lists it and `tlon schedule` leaves it alone.
BACKUP_LABEL = "com.alejandro.tlon-backup"


def backup_path() -> Path:
    return directory() / f"{BACKUP_LABEL}.plist"


def backup_log(stream: str) -> Path:
    return paths.logs_dir() / f"backup.{stream}.log"


def install_backup(spec: str, exe: str, path_env: str) -> None:
    """Write and load the job that runs `tlon backup --scheduled` at `spec`'s times (and at
    login, to catch up: see `plist`)."""
    env = {"PATH": path_env}
    if os.environ.get("TLON_HOME"):
        env["TLON_HOME"] = str(paths.home())
    data = plistlib.dumps({
        "Label": BACKUP_LABEL,
        "ProgramArguments": [exe, "backup", "--scheduled"],
        "WorkingDirectory": str(paths.home()),
        "StartCalendarInterval": schedule.parse(spec).launchd(),
        "RunAtLoad": True,
        "EnvironmentVariables": env,
        "StandardOutPath": str(backup_log("out")),
        "StandardErrorPath": str(backup_log("err")),
        "ProcessType": "Background",
    })
    path = backup_path()
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    load(path)


def remove_backup() -> None:
    if backup_path().exists():
        remove(backup_path())


# `tlon serve` in the background (`service`): one job of tlon's own too, outside `PREFIX`.
SERVE_LABEL = "com.alejandro.tlon-serve"


def serve_path() -> Path:
    return directory() / f"{SERVE_LABEL}.plist"


def serve_log() -> Path:
    return paths.logs_dir() / "serve.err.log"


def serve_plist(exe: str, port: int, path_env: str) -> dict:
    env = {"PATH": path_env}
    if os.environ.get("TLON_HOME"):
        env["TLON_HOME"] = str(paths.home())
    if os.environ.get("XDG_DATA_HOME"):  # where `remote`'s files are: the CLI's and its own
        env["XDG_DATA_HOME"] = os.environ["XDG_DATA_HOME"]
    return {
        "Label": SERVE_LABEL,
        "ProgramArguments": [exe, "serve", "--port", str(port)],
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # start again if it fails, not when stopped
        "AbandonProcessGroup": True,  # runs it started outlive it
        "SoftResourceLimits": {"NumberOfFiles": 4096},  # launchd's 256 is few for a server
        "ExitTimeOut": 30,  # it ends its chats and apps first
        "EnvironmentVariables": env,
        "StandardOutPath": "/dev/null",  # its first line has the token: never in a log
        "StandardErrorPath": str(serve_log()),
        "ProcessType": "Interactive",  # you're waiting for its answers: no throttling
    }


def loaded(name: str) -> dict | None:
    """What launchd knows of a job by its label: its `pid` (None if it isn't running) and
    whether its last run `failed`. None if the job isn't loaded."""
    result = _launchctl("print", f"{_domain()}/{name}")
    if result.returncode:
        return None
    pid = re.search(r"^\tpid = (\d+)$", result.stdout, re.MULTILINE)
    code = re.search(r"^\tlast exit code = (\d+)", result.stdout, re.MULTILINE)
    return {"pid": int(pid[1]) if pid else None, "failed": bool(code and int(code[1]))}


def enabled(name: str) -> bool:
    """False if it's switched off, as in System Settings › Login Items."""
    listed = _launchctl("print-disabled", _domain()).stdout
    return not re.search(rf'"{re.escape(name)}" => (disabled|true)', listed)


def enable(name: str) -> None:
    _launchctl("enable", f"{_domain()}/{name}")


def state(agent: Agent, job: str, exe: str | None) -> str:
    """`scheduled`, `not scheduled`, `out of date` (manifest changed since `tlon schedule`),
    or `unknown` when `tlon` isn't on PATH to compare against."""
    path = plist_path(agent.name, job)
    if not path.exists():
        return "not scheduled"
    if exe is None:
        return "unknown"
    return "scheduled" if same_job(read(path), plist(agent, job, exe, "")) else "out of date"


def arguments(agent: str, job: str) -> list[str] | None:
    """The command an installed job runs; None if it isn't installed."""
    installed_job = read(plist_path(agent, job))
    return None if installed_job is None else list(installed_job.get("ProgramArguments") or [])


def check() -> None:
    """Nothing to check: launchd is always there on macOS."""


def note() -> str | None:
    """Nothing to add after `tlon schedule`: launchd runs jobs whenever the Mac is on."""
    return None
