"""Whether a scheduled run runs now, so a job catches up once after the machine was off.

The scheduler starts `tlon run <agent> --job <job> --scheduled` at the job's times. It also
starts it when a time was missed: launchd at login (`RunAtLoad`) and on wake, systemd at boot
(`Persistent=true`). Every such start asks `check` first. It runs the job only for its
latest time L (at or before now), and only if no run of the job has started since L, so a
daily job missed for four days runs once, and a second start right after a run does nothing.

- **Install stamps.** Times before the job was installed, its schedule changed or it was
  unpaused don't count. `mark` stamps that moment in `.cache/schedules.json`, every time tlon
  writes the job's plist or units (loading them starts the job at once; the stamp turns that
  start into a skip) and every time the job is unpaused. A job installed by an older tlon has
  no stamp: it counts from when its plist or timer was last written.
- **Late runs.** A run more than `LATE_AFTER` past L is a catch-up, recorded with
  `trigger: "catch-up"` and `scheduled_for: L` (an on-time one with `trigger: "schedule"`).
  It's skipped when the next time is less than `CATCH_UP_GAP` away: that one runs soon.
- **Failed runs.** Any run of the job that started at or after L counts, a manual or a failed
  one too: a failed run already had the job's `retries`.

`check` claims L under a lock before it answers, so two starts at once run the job once.
"""

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import AgentError, paths, runs, schedule
from tlon.manifest import Agent

LATE_AFTER = timedelta(minutes=5)  # a run this long after its time is a catch-up
BACKUP = ("~tlon", "backup")  # the daily backup's stamps; `~` can't start an agent's name
CATCH_UP_GAP = timedelta(hours=1)  # skip a catch-up when the next time is closer than this


@dataclass(frozen=True)
class Decision:
    run: bool
    message: str = ""  # one line for the job's log: why it's skipped, or that it's late
    scheduled_for: datetime | None = None  # L, the time this run is for
    late: bool = False  # a catch-up: more than LATE_AFTER past L

    def record(self) -> dict:
        """What the run's record says: `trigger` (`schedule`, or `catch-up` for a late run)
        and `scheduled_for`, the time it ran for."""
        if self.scheduled_for is None:
            return {}
        return {"trigger": "catch-up" if self.late else "schedule",
                "scheduled_for": self.scheduled_for.astimezone(UTC).isoformat(timespec="seconds")}


def file() -> Path:
    return paths.cache_dir() / "schedules.json"


def _now() -> datetime:
    return datetime.now().astimezone()


def _read() -> dict:
    try:
        data = json.loads(file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    target = file()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)  # readers never see a half-written file


@contextmanager
def _locked():
    from tlon import jobs  # imported here: jobs imports the schedulers, which import this

    with jobs._locked("schedules"):
        yield


def _entry(data: dict, agent: str, job: str) -> dict:
    mine = data.get(agent)
    found = mine.get(job) if isinstance(mine, dict) else None
    return dict(found) if isinstance(found, dict) else {}


def _store(data: dict, agent: str, job: str, entry: dict) -> None:
    if not isinstance(data.get(agent), dict):
        data[agent] = {}
    data[agent][job] = entry
    _write(data)


def mark(agent: str, job: str, spec: str | None = None) -> None:
    """Count the job's times from now on: it was just installed or unpaused. `spec` is the
    schedule just installed, which `check` follows even if agent.toml changes later."""
    with _locked():
        data = _read()
        entry = _entry(data, agent, job)
        entry["since"] = _now().isoformat()
        if spec:
            entry["schedule"] = spec
        _store(data, agent, job, entry)


def _stamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()


def _written_at(agent: str, job: str) -> datetime | None:
    """When tlon last wrote the job's plist or timer, for jobs installed without a stamp."""
    from tlon import scheduler  # imported here: the schedulers import this module

    backend = scheduler.backend()
    try:
        modified = backend.entry(agent, job).stat().st_mtime if backend else None
    except OSError:
        return None
    return None if modified is None else datetime.fromtimestamp(modified).astimezone()


def _schedule(entry: dict, agent: Agent, job: str) -> schedule.Schedule:
    """The schedule installed (the one that starts the job), else agent.toml's."""
    if isinstance(entry.get("schedule"), str):
        try:
            return schedule.parse(entry["schedule"])
        except AgentError:
            pass
    return schedule.parse(agent.jobs[job]["schedule"])


def _ran_since(agent: str, job: str, when: datetime) -> dict | None:
    """The latest run of the job that started at or after `when`."""
    for run in reversed(runs.history()):
        if run.get("agent") != agent or run.get("job") != job:
            continue
        started = _stamp(run.get("started_at"))
        if started is not None and started >= when:
            return run
    return None


def mark_backup(spec: str) -> None:
    """Count the daily backup's times (`backups`) from now on: it was just installed."""
    mark(*BACKUP, spec)


def check_backup(spec: str, last_run: datetime | None, now: datetime | None = None) -> Decision:
    """`check` for the daily backup: whether this scheduled start runs it now. `last_run` is
    when the last backup of every agent started, whoever started it."""
    now = (now or _now()).astimezone()
    times = schedule.parse(spec)
    with _locked():
        data = _read()
        entry = _entry(data, *BACKUP)
        local = now.replace(tzinfo=None)
        last = times.previous_run(local).astimezone()
        upcoming = times.next_run(local).astimezone()
        since, claimed = _stamp(entry.get("since")), _stamp(entry.get("claimed"))
        if since is not None and last < since:
            why = "came before backups were set up"
        elif (last_run is not None and last_run >= last) \
                or (claimed is not None and claimed >= last):
            why = "was already backed up"
        elif now - last > LATE_AFTER and upcoming - now < CATCH_UP_GAP:
            why = "was missed, but the next one is soon"
        else:
            entry["claimed"] = last.isoformat()
            _store(data, *BACKUP, entry)
            return Decision(True, scheduled_for=last, late=now - last > LATE_AFTER)
    return Decision(False, f"backup: {show(last)} {why}, so this scheduled backup was skipped; "
                    f"next: {show(upcoming)}", last)


def show(when: datetime) -> str:
    return when.astimezone().strftime("%a %d %b %H:%M")


def check(agent: Agent, job: str, now: datetime | None = None, claim: bool = True) -> Decision:
    """Whether a scheduled start of this job runs it now, and why not. With `claim`, a
    positive answer also records that L was taken, so a second start skips it."""
    now = (now or _now()).astimezone()
    who = f"{agent.name}: {job}"
    with _locked():
        data = _read()
        entry = _entry(data, agent.name, job)
        spec = _schedule(entry, agent, job)
        local = now.replace(tzinfo=None)
        last = spec.previous_run(local).astimezone()  # naive local, read with this zone's rules
        upcoming = spec.next_run(local).astimezone()
        since = _stamp(entry.get("since")) or _written_at(agent.name, job)
        if since is not None and last < since:
            return Decision(False, f"{who}'s last time ({show(last)}) was before it was "
                            f"installed, changed or unpaused ({show(since)}), so this "
                            f"scheduled run was skipped; next: {show(upcoming)}", last)
        done = _ran_since(agent.name, job, last)
        if done is not None:
            started = _stamp(done["started_at"]) or last
            return Decision(False, f"{who} already ran since its last time ({show(last)}): "
                            f"run {done['run_id'][:8]} at {show(started)}, so this scheduled "
                            "run was skipped", last)
        claimed = _stamp(entry.get("claimed"))
        if claimed is not None and claimed >= last:
            return Decision(False, f"{who} was already started for {show(last)}, so this "
                            "scheduled run was skipped", last)
        late = now - last > LATE_AFTER
        if late and upcoming - now < CATCH_UP_GAP:
            minutes = int(CATCH_UP_GAP.total_seconds() // 60)
            return Decision(False, f"{who} missed {show(last)}, but its next time "
                            f"({show(upcoming)}) is less than {minutes} minutes away, so "
                            "this catch-up was skipped", last, late)
        if claim:
            entry["claimed"] = last.isoformat()
            _store(data, agent.name, job, entry)
    message = f"{who} missed {show(last)}; running it now to catch up" if late else ""
    return Decision(True, message, last, late)
