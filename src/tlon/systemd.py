"""Generate, install and remove the systemd user timers that run agents on a schedule (Linux).

The other scheduler backend (`scheduler`), with the same functions as `launchd`. Each job is
two user units in `~/.config/systemd/user`: `tlon.<agent>.<job>.service`, which runs
`tlon run <agent> --job <job> --scheduled` once in the agent's folder, and a `.timer` that
starts it at the job's times. A user's timers run while their systemd user manager does:
after logout too only with lingering on (`loginctl enable-linger`).

`Persistent=true` starts the job at the next boot when a time passed while the machine was
off, as launchd does on wake (and at login, with `RunAtLoad`). It can also start it when the
timer starts again, as `install` does with `systemctl restart`. Either way the run is
`--scheduled`, so `catchup.check` decides: it runs once, for the latest missed time, unless
it already ran since, the next time is less than an hour away, or the time came before the
job was installed (`install` stamps that first, so a restart never runs it).
"""

import getpass
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from tlon import AgentError, catchup, launchd, paths, schedule
from tlon.manifest import Agent

NAME = "systemd"
PREFIX = "tlon."
HEADER = "# Written by tlon; `tlon schedule` rewrites it from agent.toml."
LINGER_HINT = ("jobs run only while you're logged in until lingering is on: "
               "`sudo loginctl enable-linger {user}`")


def directory() -> Path:
    if os.environ.get("TLON_SYSTEMD_DIR"):
        return Path(os.environ["TLON_SYSTEMD_DIR"])
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config) / "systemd" / "user"


def unit(agent: str, job: str) -> str:
    """The units' name without its suffix (agent and job names have no dots)."""
    return f"{PREFIX}{agent}.{job}"


def timer_path(agent: str, job: str) -> Path:
    return directory() / f"{unit(agent, job)}.timer"


def service_path(agent: str, job: str) -> Path:
    return directory() / f"{unit(agent, job)}.service"


entry = timer_path  # the file that says a job is installed


def escape(value: str) -> str:
    """A value with systemd's `%` specifiers turned off."""
    return value.replace("%", "%%")


def quote(arg: str, command: bool = True) -> str:
    """One word of a unit line, double-quoted; in a command line `$` is literal too."""
    text = arg.replace("\\", "\\\\").replace('"', '\\"')
    if command:
        text = text.replace("$", "$$")
    return f'"{escape(text)}"'


def unquote(value: str) -> list[str]:
    """The words of a command line `quote` wrote."""
    return shlex.split(value.replace("%%", "%").replace("$$", "$"))


def _environment(path_env: str) -> list[str]:
    lines = [f"Environment={quote('PATH=' + path_env, command=False)}"]
    if os.environ.get("TLON_HOME"):  # the same tlon home as the `tlon schedule` that wrote it
        lines.append(f"Environment={quote('TLON_HOME=' + str(paths.home()), command=False)}")
    return lines


def service(agent: Agent, job: str, exe: str, path_env: str) -> str:
    # The prompt and retries are read from agent.toml when it runs; `--scheduled` lets a
    # paused job skip the run.
    args = [exe, "run", agent.name, "--job", job, "--scheduled"]
    return "\n".join([
        HEADER,
        "[Unit]",
        f"Description=tlon: {agent.name} {job}",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={escape(str(agent.path))}",
        *_environment(path_env),
        f"ExecStart={' '.join(quote(a) for a in args)}",
        f"StandardOutput=append:{escape(str(launchd.job_log(agent.name, job, 'out')))}",
        f"StandardError=append:{escape(str(launchd.job_log(agent.name, job, 'err')))}",
        "",
    ])


def timer(agent: Agent, job: str) -> str:
    spec = agent.jobs[job]["schedule"]
    return "\n".join([
        HEADER,
        "[Unit]",
        f"Description=tlon: {agent.name} {job} ({escape(spec)})",
        "",
        "[Timer]",
        f"OnCalendar={schedule.parse(spec).systemd()}",
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])


def read(path: Path) -> dict[str, str] | None:
    """A unit file's `Key=value` lines (the last of each key), or None if it can't be read."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.startswith(("#", ";", "[")):
            key, value = key.strip(), value.strip()
            # Environment= lines add up; for other keys the last one wins.
            found[key] = f"{found[key]} {value}" if key == "Environment" and key in found \
                else value
    return found


def _wanted(agent: Agent, job: str, exe: str) -> tuple[list[str], str, str]:
    return ([exe, "run", agent.name, "--job", job, "--scheduled"], str(agent.path),
            schedule.parse(agent.jobs[job]["schedule"]).systemd())


def same_job(agent: Agent, job: str, exe: str) -> bool:
    """True if the installed units do what the manifest says. Which `tlon` they run doesn't
    matter, as long as that file still exists."""
    svc, tmr = read(service_path(agent.name, job)), read(timer_path(agent.name, job))
    if svc is None or tmr is None:
        return False
    try:
        args = unquote(svc.get("ExecStart", ""))
    except ValueError:
        return False
    want, folder, calendar = _wanted(agent, job, exe)
    if not args or not Path(args[0]).exists() or args[1:] != want[1:]:
        return False
    return (svc.get("WorkingDirectory", "").replace("%%", "%") == folder
            and tmr.get("OnCalendar") == calendar)


def _env() -> dict:
    """The environment for `systemctl --user`: a non-interactive SSH command may come without
    XDG_RUNTIME_DIR, which systemctl needs to find the user's manager."""
    env = dict(os.environ)
    runtime = f"/run/user/{os.getuid()}"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(runtime):
        env["XDG_RUNTIME_DIR"] = runtime
    return env


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                              env=_env(), timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def systemctl(*args: str) -> subprocess.CompletedProcess:
    """`systemctl --user …`, raising AgentError with its words if it fails."""
    result = _systemctl(*args)
    if result.returncode:
        words = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        raise AgentError(f"systemctl --user {' '.join(args)} failed: {words}")
    return result


def install(agent: Agent, job: str, exe: str, path_env: str, dry_run: bool = False) -> str | None:
    """Write the job's units and start its timer: `add` or `update`, or None if they were up
    to date."""
    svc_file, tmr_file = service_path(agent.name, job), timer_path(agent.name, job)
    svc, tmr = service(agent, job, exe, path_env), timer(agent, job)
    if all(f.is_file() and f.read_text(encoding="utf-8", errors="replace") == text
           for f, text in ((svc_file, svc), (tmr_file, tmr))):
        return None
    change = "update" if tmr_file.exists() else "add"
    if not dry_run:
        # Restarting a Persistent timer may start the job at once; times before now must not
        # count (`catchup`).
        catchup.mark(agent.name, job, agent.jobs[job]["schedule"])
        directory().mkdir(parents=True, exist_ok=True)
        launchd.job_log(agent.name, job, "out").parent.mkdir(parents=True, exist_ok=True)
        svc_file.write_text(svc, encoding="utf-8")
        tmr_file.write_text(tmr, encoding="utf-8")
        systemctl("daemon-reload")
        systemctl("enable", tmr_file.name)
        systemctl("restart", tmr_file.name)  # starts it, or picks up a new OnCalendar
    return change


def reinstall(agent: Agent, job: str) -> bool:
    """Update an installed job after its agent.toml changed, keeping the `tlon` and PATH that
    `tlon schedule` gave it. A job that isn't installed is left alone. True if it changed."""
    if not timer_path(agent.name, job).exists():
        return False
    svc = read(service_path(agent.name, job)) or {}
    try:
        args = unquote(svc.get("ExecStart", ""))
    except ValueError:
        args = []
    exe = args[0] if args and Path(args[0]).exists() else launchd.executable()
    path_env = ""
    env = svc.get("Environment", "")
    try:
        words = shlex.split(env)
    except ValueError:
        words = []
    for word in words:
        if word.startswith("PATH="):
            path_env = word.removeprefix("PATH=").replace("%%", "%")
    return install(agent, job, exe, path_env or launchd.durable_path()) is not None


def installed() -> list[Path]:
    return sorted(directory().glob(f"{PREFIX}*.timer"))


def remove(path: Path) -> None:
    """Stop and disable an installed job's timer and delete its units."""
    _systemctl("disable", "--now", path.name)  # fine if it wasn't loaded
    path.unlink(missing_ok=True)
    path.with_suffix(".service").unlink(missing_ok=True)
    _systemctl("daemon-reload")


# The daily backup (`backups`): tlon's own units, outside `PREFIX`, so `installed` never
# lists them and `tlon schedule` leaves them alone.
BACKUP_UNIT = "tlon-backup"


def backup_path() -> Path:
    return directory() / f"{BACKUP_UNIT}.timer"


def install_backup(spec: str, exe: str, path_env: str) -> None:
    """Write and start the timer that runs `tlon backup --scheduled` at `spec`'s times."""
    svc = "\n".join([
        "# Written by tlon; `tlon backup connect` rewrites it.",
        "[Unit]",
        "Description=tlon: back up agents' data",
        "",
        "[Service]",
        "Type=oneshot",
        f"WorkingDirectory={escape(str(paths.home()))}",
        *_environment(path_env),
        f"ExecStart={' '.join(quote(a) for a in (exe, 'backup', '--scheduled'))}",
        f"StandardOutput=append:{escape(str(launchd.backup_log('out')))}",
        f"StandardError=append:{escape(str(launchd.backup_log('err')))}",
        "",
    ])
    tmr = "\n".join([
        "# Written by tlon; `tlon backup connect` rewrites it.",
        "[Unit]",
        f"Description=tlon: back up agents' data ({escape(spec)})",
        "",
        "[Timer]",
        f"OnCalendar={schedule.parse(spec).systemd()}",
        "Persistent=true",
        "",
        "[Install]",
        "WantedBy=timers.target",
        "",
    ])
    tmr_file = backup_path()
    svc_file = tmr_file.with_suffix(".service")
    if all(f.is_file() and f.read_text(encoding="utf-8", errors="replace") == text
           for f, text in ((svc_file, svc), (tmr_file, tmr))):
        return
    directory().mkdir(parents=True, exist_ok=True)
    paths.logs_dir().mkdir(parents=True, exist_ok=True)
    svc_file.write_text(svc, encoding="utf-8")
    tmr_file.write_text(tmr, encoding="utf-8")
    systemctl("daemon-reload")
    systemctl("enable", tmr_file.name)
    systemctl("restart", tmr_file.name)


def remove_backup() -> None:
    if backup_path().exists() or backup_path().with_suffix(".service").exists():
        remove(backup_path())


def state(agent: Agent, job: str, exe: str | None) -> str:
    """`scheduled`, `not scheduled`, `out of date` (manifest changed since `tlon schedule`),
    or `unknown` when `tlon` isn't on PATH to compare against."""
    if not timer_path(agent.name, job).exists():
        return "not scheduled"
    if exe is None:
        return "unknown"
    return "scheduled" if same_job(agent, job, exe) else "out of date"


def arguments(agent: str, job: str) -> list[str] | None:
    """The command an installed job runs; None if it isn't installed."""
    svc = read(service_path(agent, job))
    if svc is None:
        return None
    try:
        return unquote(svc.get("ExecStart", ""))
    except ValueError:
        return []


def check() -> None:
    """systemctl must be there (unless TLON_SYSTEMD_DIR points elsewhere, as in tests)."""
    if not os.environ.get("TLON_SYSTEMD_DIR") and not shutil.which("systemctl"):
        raise AgentError("scheduled jobs on Linux need systemd, and `systemctl` isn't on "
                         "this machine")


def user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return str(os.getuid())


def linger() -> bool | None:
    """Whether this user's systemd manager keeps running after they log out; None if
    loginctl can't tell."""
    try:
        result = subprocess.run(["loginctl", "show-user", user(), "--property=Linger",
                                 "--value"], capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    if result.returncode or value not in ("yes", "no"):
        # No session and no lingering: logind doesn't know the user yet.
        return False if "not logged in" in result.stderr or "No such" in result.stderr \
            else None
    return value == "yes"


def note() -> str | None:
    """What `tlon schedule` should add: how to keep jobs running after logout."""
    if os.environ.get("TLON_SYSTEMD_DIR"):
        return None
    return LINGER_HINT.format(user=user()) if linger() is False else None
