"""What every agent is up to: health, runs, jobs, git and context files.

`collect` gathers it as plain data (what `tlon status --json` prints, and what a UI can read);
`overview` and `detail` render it as text.
"""

import functools
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import (
    AgentError,
    backups,
    harnesses,
    home,
    jobs,
    look,
    registry,
    runs,
    schedule,
    scheduler,
    skills,
)
from tlon.manifest import Agent

# A run with no recorded end after this long was killed (machine slept, process lost). One
# whose recorded process is gone is lost at once.
RUNNING_LIMIT = timedelta(hours=12)
RECENT_RUNS = 5
RECENT_COMMITS = 5
HEALTH_ORDER = ("invalid", "failing", "running", "attention", "new", "ok")


def collect(name: str | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    known = registry.load()
    if name is not None and name not in known:
        raise AgentError(f"unknown agent {name!r}; see `tlon ls`")
    history = runs.history(ideas=True)
    try:
        exe = scheduler.executable()
    except AgentError:
        exe = None
    names = [name] if name else sorted(known)
    paused = jobs.paused()
    owners = skills.owners()
    return {"generated_at": _iso(now),
            "agents": [_agent(n, known[n], history, now, exe, paused.get(n, []), owners)
                       for n in names]}


def _agent(name: str, path: Path, history: list[dict], now: datetime, exe: str | None,
           paused: list[str] | tuple[str, ...] = (),
           owners: dict[str, list[str]] | None = None) -> dict:
    try:
        agent = registry.get(name)
    except AgentError as exc:
        parts, saved = look.of_folder(name, path)
        return {"name": name, "title": name, "path": str(path), "health": "invalid",
                "problems": [str(exc)], "look": parts, "look_saved": saved,
                "has_mission": home.has_mission(path)}
    everything = [r for r in history if r.get("agent") == name]
    # A run that only asks for ideas isn't its work: it counts in the week's tokens alone.
    mine = [r for r in everything if r.get("mode") != runs.IDEAS]
    recent = [run_summary(r, now) for r in reversed(mine[-RECENT_RUNS:])]
    jobs = [_job(agent, job, mine, now, exe, job in paused) for job in sorted(agent.jobs)]
    git = git_status(agent.path)
    week = _totals([run_summary(r, now) for r in everything
                    if _parse(r["started_at"]) >= now - timedelta(days=7)])
    running = any(run_summary(r, now, read_log=False)["status"] == "running"
                  for r in mine if "exit_code" not in r)
    problems, failing = _problems(jobs, recent, git)
    backup = backups.agent_state(name, agent.private, now=now)
    if backup and backup["failing"]:
        problems.append(f"backup failing since {backup['since'][:10]}; see "
                        "`tlon backup status`")
    if running:
        health = "running"
    elif failing:
        health = "failing"
    elif problems:
        health = "attention"
    elif not mine:
        health = "new"
    else:
        health = "ok"
    return {
        "name": name,
        "title": agent.title,
        "path": str(agent.path),
        "description": agent.description,
        "harness": agent.harness,
        "chat": harnesses.get(agent.harness).driver is not None,
        "model": agent.models.get(agent.harness),
        "last_model": next((r["usage"]["model"] for r in recent
                            if r.get("usage", {}).get("model")), None),
        "look": look.shown(name, agent.description, agent.look),
        "look_saved": bool(agent.look),
        "has_mission": home.has_mission(agent.path),
        "health": health,
        "paused": bool(jobs) and all(j["paused"] for j in jobs),
        "problems": problems,
        "last_run": recent[0] if recent else None,
        "recent_runs": recent,
        "week": week,
        "jobs": jobs,
        "git": git,
        "context": [_file(agent.path, f) for f in agent.loaded],
        "workspace_prompt": agent.workspace_prompt,
        "ideas": agent.ideas,
        "backup": backup,
        "skills": _skills(agent, owners),
    }


def run_summary(run: dict, now: datetime, read_log: bool = True) -> dict:
    """A run as status reports it. Usage comes from runs.jsonl, else (with `read_log`) from
    the run's log, for runs recorded before tlon kept it."""
    code = run.get("exit_code")
    started = _parse(run["started_at"])
    if code is None:
        status = "running" if now - started < RUNNING_LIMIT \
            and runs.alive(run.get("pid"), run.get("pid_start")) else "lost"
    else:
        status = {0: "ok", 130: "stopped"}.get(code, "failed")
    ended = _parse(run["ended_at"]) if run.get("ended_at") else None
    summary = {
        "run_id": run["run_id"],
        "kind": run.get("job") or run.get("mode") or "-",
        "job": run.get("job"),
        "mode": run.get("mode"),
        "retry": bool(run.get("retry")),
        # Failed, and the automatic retry that follows hasn't started yet (its process, which
        # waits to start it, is still there).
        "retrying": status == "failed" and bool(run.get("retry_at")) \
            and not run.get("retried_by") and runs.alive(run.get("pid"), run.get("pid_start")),
        "harness": run.get("harness"),
        "started_at": run["started_at"],
        "ended_at": run.get("ended_at"),
        "duration_s": int((ended - started).total_seconds()) if ended else None,
        "exit_code": code,
        "status": status,
        "log": run.get("log"),
        # Scheduled runs: `schedule` at the job's time, `catch-up` late, after the machine
        # was off; `scheduled_for` is the time it ran for. None for other runs.
        "trigger": run.get("trigger"),
        "scheduled_for": run.get("scheduled_for"),
    }
    for key in ("resumed_from", "retry_of", "retried_by"):
        if run.get(key):
            summary[key] = run[key]
    usage = run.get("usage") or (_usage_from_log(run) if read_log else {})
    if usage:
        summary["usage"] = usage
    return summary


def _usage_from_log(run: dict) -> dict:
    log = run.get("log")
    if not log or run.get("harness") not in harnesses.ADAPTERS:
        return {}
    try:
        stat = Path(log).stat()
    except OSError:
        return {}
    return dict(_log_usage(log, run["harness"], stat.st_mtime_ns, stat.st_size))


@functools.lru_cache(maxsize=512)
def _log_usage(log: str, harness: str, mtime_ns: int, size: int) -> tuple:
    """Parsed once per log version, so a dashboard that refreshes doesn't re-read old logs."""
    try:
        text = Path(log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    return tuple(harnesses.get(harness).usage(text).items())


def job_state(agent: Agent, job: str, exe: str | None) -> str:
    """`scheduled`, `not scheduled`, `out of date` (manifest changed since `tlon schedule`),
    or `unknown` when `tlon` isn't on PATH to compare against."""
    return scheduler.state(agent, job, exe)


def job_summary(agent: Agent, job: str, now: datetime | None = None) -> dict:
    """One job as status reports it."""
    now = now or datetime.now(UTC)
    mine = [r for r in runs.history() if r.get("agent") == agent.name]
    try:
        exe = scheduler.executable()
    except AgentError:
        exe = None
    return _job(agent, job, mine, now, exe, jobs.is_paused(agent.name, job))


def _job(agent: Agent, job: str, mine: list[dict], now: datetime, exe: str | None,
         paused: bool = False) -> dict:
    spec = agent.jobs[job]
    last = next((r for r in reversed(mine) if r.get("job") == job), None)
    upcoming = schedule.parse(spec["schedule"]).next_run(now.astimezone())
    return {
        "name": job,
        "schedule": spec["schedule"],
        "prompt": spec["prompt"],
        "retries": spec.get("retries", 1),
        "paused": paused,
        "state": job_state(agent, job, exe),
        "next_run": _iso(upcoming),
        "last_run": run_summary(last, now) if last else None,
    }


def _problems(jobs: list[dict], recent: list[dict], git: dict | None) -> tuple[list[str], bool]:
    """Human-readable problems, and whether any is a failed job (health `failing`)."""
    problems, failing = [], False
    for job in jobs:
        last = job["last_run"]
        if last and last["status"] == "failed":
            failing = True
            problems.append(f"{job['name']} failed (exit {last['exit_code']}) in run "
                            f"{last['run_id'][:8]}")
        elif last and last["status"] == "lost":
            failing = True
            problems.append(f"{job['name']} run {last['run_id'][:8]} never recorded an end")
        if job["state"] in ("not scheduled", "out of date"):
            problems.append(f"{job['name']} is {job['state']}; run `tlon schedule`")
    if recent and not recent[0]["job"] and recent[0]["status"] == "failed":
        problems.append(f"last run {recent[0]['run_id'][:8]} failed "
                        f"(exit {recent[0]['exit_code']})")
    if git:
        loose = git["uncommitted"]
        if loose:
            more = f" (+{len(loose) - 1} more)" if len(loose) > 1 else ""
            problems.append(f"{len(loose)} uncommitted file(s): {loose[0]}{more}")
        if git["unpushed"]:
            problems.append(f"{git['unpushed']} commit(s) not pushed")
    return problems, failing


def _git(path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)


def git_status(path: Path) -> dict | None:
    """The agent folder's own git state (its folder only, even inside a shared repo)."""
    top = _git(path, "rev-parse", "--show-toplevel")
    if top.returncode:
        return None
    root = Path(top.stdout.strip()).resolve()
    prefix = path.resolve().relative_to(root).as_posix()
    prefix = "" if prefix == "." else prefix + "/"
    status = _git(path, "status", "--porcelain", "--untracked-files=all", "--", ".")
    loose = [line[3:].strip('"').removeprefix(prefix) for line in status.stdout.splitlines()]
    log = _git(path, "log", f"-{RECENT_COMMITS}", "--format=%h%x09%cI%x09%s", "--", ".")
    commits = []
    for line in log.stdout.splitlines():
        sha, date, subject = line.split("\t", 2)
        commits.append({"sha": sha, "date": date, "subject": subject})
    ahead = _git(path, "rev-list", "--count", "@{upstream}..HEAD", "--", ".")
    return {
        "repo": str(root),
        "uncommitted": loose,
        "unpushed": int(ahead.stdout) if ahead.returncode == 0 else None,
        "commits": commits,
    }


def _file(root: Path, file: Path) -> dict:
    stat = file.stat()
    name = file.relative_to(root).as_posix() if file.is_relative_to(root) else str(file)
    modified = datetime.fromtimestamp(stat.st_mtime, UTC)
    return {"file": name, "bytes": stat.st_size, "modified": _iso(modified)}


def _skills(agent: Agent, owners: dict[str, list[str]] | None = None) -> list[dict]:
    """The agent's skills: `link` for one that's a link, `shared_by` the other agents whose
    skill is the same folder."""
    if not agent.skills or not agent.skills.is_dir():
        return []
    owners = skills.owners() if owners is None else owners
    return [{"name": d.name, "link": str(d.readlink()) if d.is_symlink() else None,
             "shared_by": skills.shared_by(agent.name, d, owners)}
            for d in sorted(agent.skills.iterdir()) if (d / "SKILL.md").is_file()]


def _totals(summaries: list[dict]) -> dict:
    usages = [s.get("usage", {}) for s in summaries]
    summaries = [s for s in summaries if s["mode"] != runs.IDEAS]
    return {
        "runs": len(summaries),
        "failed": sum(s["status"] in ("failed", "lost") for s in summaries),
        "tokens": sum(u.get("tokens", 0) for u in usages),
        "cost_usd": round(sum(u.get("cost_usd", 0.0) for u in usages), 4),
    }


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


# Text rendering


def _ago(stamp: str, now: datetime) -> str:
    seconds = int((now - _parse(stamp)).total_seconds())
    return "just now" if seconds < 60 else f"{_span(seconds)} ago"


def _until(stamp: str, now: datetime) -> str:
    return f"in {_span(int((_parse(stamp) - now).total_seconds()))}"


def _span(seconds: int) -> str:
    seconds = max(seconds, 0)
    if seconds < 3600:
        return f"{max(seconds // 60, 1)}m"
    if seconds < 2 * 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "-"
    return f"{seconds}s" if seconds < 120 else f"{seconds // 60}m"


def _tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    return f"{count // 1000}k" if count >= 1000 else str(count)


def _cost(usage: dict) -> str:
    return f"${usage['cost_usd']:.2f}" if usage.get("cost_usd") else ""


def _kind(run: dict) -> str:
    return run["kind"] + (" (retry)" if run["retry"] else "") \
        + (" (catch-up)" if run.get("trigger") == "catch-up" else "")


def _run_line(run: dict, now: datetime) -> str:
    kind = _kind(run)
    extras = [_duration(run["duration_s"])]
    usage = run.get("usage", {})
    if usage.get("tokens"):
        extras.append(f"{_tokens(usage['tokens'])} tokens")
    if usage.get("cost_usd"):
        extras.append(_cost(usage))
    return f"{kind} {run['status']}, {_ago(run['started_at'], now)} ({', '.join(extras)})"


def _week(week: dict) -> str:
    if not week["runs"]:
        return "-"
    parts = [f"{week['runs']} run{'s' if week['runs'] != 1 else ''}"]
    if week["failed"]:
        parts.append(f"{week['failed']} failed")
    if week["cost_usd"]:
        parts.append(f"${week['cost_usd']:.2f}")
    return ", ".join(parts)


def _next_job(agent: dict, now: datetime) -> str:
    active = sorted((j for j in agent.get("jobs", []) if not j.get("paused")),
                    key=lambda j: j["next_run"])
    if active:
        return f"{active[0]['name']} {_until(active[0]['next_run'], now)}"
    return "paused" if agent.get("jobs") else "-"


def _model(agent: dict) -> str:
    return agent.get("model") or agent.get("last_model") or "default"


def table(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
            for row in rows]


def overview(data: dict) -> str:
    now = _parse(data["generated_at"])
    agents = data["agents"]
    if not agents:
        return "no agents yet; create one with `tlon new <name>`"
    rows = [["AGENT", "HEALTH", "HARNESS", "LAST RUN", "NEXT", "LAST 7 DAYS"]]
    for a in agents:
        if a["health"] == "invalid":
            rows.append([a["name"], "invalid", "?", "-", "-", "-"])
            continue
        last = _run_line(a["last_run"], now) if a["last_run"] else "-"
        rows.append([a["name"], a["health"], f"{a['harness']} ({_model(a)})", last,
                     _next_job(a, now), _week(a["week"])])
    lines = table(rows)
    flagged = [a for a in agents if a["problems"]]
    if flagged:
        lines.append("")
        lines += [f"{a['name']}: {p}" for a in flagged for p in a["problems"]]
    return "\n".join(lines)


def detail(data: dict) -> str:
    now = _parse(data["generated_at"])
    a = data["agents"][0]
    lines = [f"{a['name']}  {a['health']}"]
    if a["health"] == "invalid":
        return "\n".join([*lines, *(f"  {p}" for p in a["problems"])])
    if a["description"]:
        lines.append(f"  {a['description']}")
    lines.append(f"  path     {a['path']}")
    harness = f"  harness  {a['harness']}, model {a['model'] or 'default'}"
    if a["last_model"] and a["last_model"] not in (a["model"] or ""):
        harness += f" (last run used {a['last_model']})"
    lines.append(harness)
    if a["problems"]:
        lines += ["", "Problems", *(f"  - {p}" for p in a["problems"])]
    if a["jobs"]:
        rows = [["JOB", "SCHEDULE", "NEXT", "STATE", "LAST RUN"]]
        for j in a["jobs"]:
            last = j["last_run"]
            last_text = (f"{last['status']} {_ago(last['started_at'], now)} "
                         f"({last['run_id'][:8]})") if last else "-"
            nxt = _parse(j["next_run"]).astimezone()
            upcoming = "paused" if j.get("paused") else \
                f"{nxt:%a %d %b %H:%M} ({_until(j['next_run'], now)})"
            rows.append([j["name"], j["schedule"], upcoming, j["state"], last_text])
        lines += ["", "Jobs", *(f"  {row}" for row in table(rows))]
    if a["recent_runs"]:
        rows = [["RUN", "KIND", "STATUS", "STARTED", "TOOK", "TOKENS", "COST", "MODEL"]]
        for r in a["recent_runs"]:
            usage = r.get("usage", {})
            started = _parse(r["started_at"]).astimezone()
            rows.append([r["run_id"][:8], _kind(r),
                         r["status"], f"{started:%a %d %b %H:%M}", _duration(r["duration_s"]),
                         _tokens(usage["tokens"]) if usage.get("tokens") else "-",
                         _cost(usage) or "-", usage.get("model", "-")])
        lines += ["", "Recent runs", *(f"  {row}" for row in table(rows)),
                  f"  last 7 days: {_week(a['week'])}"]
    git = a["git"]
    if git:
        unpushed = "unknown (no upstream)" if git["unpushed"] is None else git["unpushed"]
        lines += ["", f"Git ({git['repo']})", f"  not pushed: {unpushed}"]
        lines += [f"  uncommitted: {f}" for f in git["uncommitted"]]
        lines += [f"  {c['sha']}  {c['date'][:10]}  {c['subject'][:72]}" for c in git["commits"]]
    if a["context"]:
        rows = [[c["file"], f"{c['bytes'] / 1000:.1f} KB", f"edited {_ago(c['modified'], now)}"]
                for c in a["context"]]
        lines += ["", "Context", *(f"  {row}" for row in table(rows))]
    if a["skills"]:
        names = [s["name"] + (f" -> {s['link']}" if s["link"] else "") for s in a["skills"]]
        lines += ["", "Skills", *(f"  {n}" for n in names)]
    return "\n".join(lines)
