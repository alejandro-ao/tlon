"""`tlon`: create, run, resume, schedule and list autonomous agents."""

import argparse
import getpass
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from tlon import (
    AgentError,
    __version__,
    backups,
    catchup,
    connections,
    create,
    harnesses,
    home,
    ideas,
    jobs,
    paths,
    recovery,
    registry,
    remote,
    restores,
    runs,
    schedule,
    scheduler,
    search,
    server,
    service,
    status,
    subagents,
    vault,
)
from tlon.manifest import THINKING_LEVELS, Agent

RETRY_DELAY_SECONDS = 30
USAGE_ERROR = 2  # how a harness says it won't start with these options
BOX = "│"  # the sides of the box Tau draws around an error
STOP_SECONDS = 5  # for a run that took too long to end by itself
PROMPT_LIMIT = 4000  # characters of a headless run's prompt kept in runs.jsonl
RETRY_PROMPT = (
    "Your previous attempt stopped with an error before it finished ({harness} exited with "
    "{code}). Check what you already did, such as `git status` and partial edits, then finish "
    "the original task. You're still running unattended, so don't ask questions."
)


def _prompt(value: str) -> str:
    text = sys.stdin.read() if value == "-" else value
    if not text.strip():
        raise AgentError("empty prompt")
    return text


def _interactive(agent: Agent, harness_name: str, run_id: str, session_id: str | None,
                 cmd: list[str], discover: Callable[[], str | None] | None = None,
                 **record) -> int:
    harnesses.prepare(agent)
    runs.start(run_id, agent=agent.name, harness=harness_name, session_id=session_id, **record)
    code = 1
    try:
        env = subagents.environ(agent, harness_name, connections.environ(agent))
        code = subprocess.run(cmd, cwd=agent.path, env=env).returncode
    except FileNotFoundError:
        code = 127
        raise AgentError(f"{cmd[0]} not found on PATH") from None
    except KeyboardInterrupt:
        code = 130
    finally:
        found = discover() if discover else None
        runs.end(run_id, code, **({"session_id": found} if found else {}))
    if found or session_id:
        print(f"{agent.name}: continue with `tlon resume {run_id[:8]}`", file=sys.stderr)
    return code


def _headless(agent: Agent, harness: harnesses.Harness, run_id: str, session_id: str,
              cmd: list[str], as_json: bool, asks: bool = False, **record) -> int:
    """`asks`: the agent was told to leave ideas (`ideas`), so they're collected at the end."""
    log = runs.log_path(agent.name, run_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    if record.get("prompt"):
        record["prompt"] = record["prompt"][:PROMPT_LIMIT]
    harnesses.prepare(agent)
    if asks:
        ideas.prepare(agent)
    runs.start(run_id, agent=agent.name, harness=harness.name, session_id=session_id,
               log=str(log), **record)
    print(f"{agent.name}: run {run_id[:8]} started; log: {log}", file=sys.stderr)
    code, output = 1, []
    try:
        with log.open("w", encoding="utf-8") as out, subprocess.Popen(
            cmd, cwd=agent.path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
            env=subagents.environ(agent, harness.name, connections.environ(agent))
        ) as proc:
            for line in proc.stdout:
                out.write(line)
                out.flush()
                output.append(line)
            code = proc.wait()
    except FileNotFoundError:
        code = 127
        raise AgentError(f"{cmd[0]} not found on PATH") from None
    except KeyboardInterrupt:
        code = 130
    finally:
        usage = harness.usage("".join(output))
        if asks:  # before its end is recorded: apps look again then
            ideas.collect(agent, code == 0)
        runs.end(run_id, code, **({"usage": usage} if usage else {}))
    text = harness.final_text("".join(output))
    if as_json:
        print(json.dumps({"run_id": run_id, "agent": agent.name, "harness": harness.name,
                          "session_id": session_id, "text": text, "exit_code": code}))
    elif text:
        print(text)
    if code and not as_json:
        print(f"{agent.name}: {harness.name} exited with {code}; see {log}", file=sys.stderr)
    return code


def _new_ideas(agent: Agent, harness: harnesses.Harness, run_id: str, extra: list[str],
               as_json: bool, dry_run: bool) -> int:
    """A run that only writes ideas for what to ask the agent next: short, and not one of its
    conversations (`runs.history` leaves it out). It fails if it leaves none to read."""
    if not agent.ideas:
        raise AgentError(f"{agent.name}'s ideas are off: `ideas = false` in its agent.toml")
    prompt = ideas.run_prompt()
    cmd = harness.run(replace(agent, thinking="low"), run_id, prompt, extra)  # (Tau's alone)
    if dry_run:
        return _show(cmd)
    if ideas.busy(agent.name):
        raise AgentError(f"{agent.name} is already looking for ideas")
    log = runs.log_path(agent.name, run_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    harnesses.prepare(agent)
    ideas.prepare(agent)
    runs.start(run_id, agent=agent.name, harness=harness.name, session_id=run_id, log=str(log),
               mode=ideas.MODE, prompt=prompt[:PROMPT_LIMIT])
    code, error = 1, "It stopped before it was done."
    try:
        with log.open("wb") as out, tempfile.TemporaryFile() as err:
            options = {"cwd": agent.path, "stdout": out, "stderr": err, "env": subagents.environ(
                agent, harness.name, connections.environ(agent))}
            deadline = time.monotonic() + ideas.TIMEOUT
            code = _limited(cmd, ideas.TIMEOUT, **options)
            if code == USAGE_ERROR and harness.name == "tau" and not log.stat().st_size:
                # Tau refuses to start with `--thinking` on a model that has no such level, but
                # has made the session by then: the second try needs one of its own.
                err.seek(0)
                err.truncate()
                session_id = runs.new_id()
                runs.note(run_id, session_id=session_id)
                cmd = harness.run(replace(agent, thinking=None), session_id, prompt, extra)
                code = _limited(cmd, max(0, deadline - time.monotonic()), **options)
            err.seek(0)
            words = err.read().decode("utf-8", "replace")
        print(words, end="", file=sys.stderr)
        if code is None:
            minutes = ideas.TIMEOUT // 60
            code, error = 124, f"It took more than {minutes} minutes, so it was stopped."
        elif code:
            error = _why(harness, log, words) or f"{harness.name} exited with {code}"
    except FileNotFoundError:
        code, error = 127, f"{cmd[0]} not found on PATH"
    except KeyboardInterrupt:
        code = 130
    finally:
        if not ideas.collect(agent, code == 0) and code == 0:
            code, error = 1, "It ended without leaving any ideas that can be shown."
        usage = harness.usage(_read_log(log))
        runs.end(run_id, code, **({"usage": usage} if usage else {}),
                 **({"error": error[:ideas.ERROR_LIMIT]} if code else {}))
    if as_json:
        print(json.dumps({"run_id": run_id, "agent": agent.name, "harness": harness.name,
                          "exit_code": code, "ideas": ideas.view(agent)}))
    elif code:
        print(f"{agent.name}: {error}", file=sys.stderr)
    else:
        for idea in ideas.view(agent)["items"]:
            print(f"- {idea['prompt']}" + (f" ({idea['reason']})" if idea["reason"] else ""))
    return code


def _limited(cmd: list[str], limit: float, **options) -> int | None:
    """Run a command in a process group of its own, which ends with it: its exit code, or None
    if it took longer than `limit` seconds and was stopped."""
    def stop(signum, frame):  # the server stopping a run that's late: as Ctrl-C, end it too
        raise KeyboardInterrupt

    before = signal.signal(signal.SIGTERM, stop)
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True, **options)
        try:
            return proc.wait(limit)
        except subprocess.TimeoutExpired:
            return None
        finally:
            for sign in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sign)
                    proc.wait(STOP_SECONDS)
                except (OSError, subprocess.TimeoutExpired):  # it's over, or won't listen
                    pass
    finally:
        signal.signal(signal.SIGTERM, before)


def _read_log(log) -> str:
    try:
        return log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _why(harness: harnesses.Harness, log, words: str) -> str:
    """Why a run failed, in one line: its last error, else what its stderr says last: a line, or
    the text of a box drawn around it, as Tau does."""
    errors = [s["text"] for s in harness.transcript(_read_log(log)) if s["kind"] == "error"]
    if errors:
        found = errors[-1].strip().splitlines()[:1]
    else:
        lines = [line.strip() for line in words.splitlines()]
        while lines and not any(c.isalnum() for c in lines[-1]):  # blank, or a box's border
            lines.pop()
        found = lines[-1:]
        while lines and lines.pop().startswith(BOX) and lines and lines[-1].startswith(BOX):
            found.insert(0, lines[-1])
        found = [line.strip(BOX + " ") for line in found]
    return " ".join(ideas.BAD.sub(" ", " ".join(found)).split())


def _show(cmd: list[str]) -> int:
    print(shlex.join(cmd))
    return 0


def cmd_new(args, extra) -> int:
    editor = None
    if args.edit:
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    agent, committed = create.create(
        args.name, mission=args.mission, description=args.description or "", path=args.path,
        dream=not args.no_dream, editor=editor, harness=args.harness, model=args.model,
        thinking=args.thinking, title=args.title or "")
    print(f"created {agent.name} in {agent.path} ({committed})")
    if agent.jobs:
        print(f"dream job: {agent.jobs['dream']['schedule']}")
        if scheduler.available():
            _sync_jobs()
        else:
            print(f"{scheduler.UNSUPPORTED}; skipped scheduling")
    hint = "it will ask what it's for" if not args.mission and not args.edit else "say hi"
    print(f"\nnext: `tlon chat {agent.name}`; {hint}")
    return 0


def cmd_add(args, extra) -> int:
    agent = registry.add(args.path)
    print(f"registered {agent.name} -> {agent.path}")
    return 0


def _sync_jobs() -> None:
    if scheduler.available():
        cmd_schedule(argparse.Namespace(dry_run=False), [])


def _forget_addresses(name: str, secrets: set[str]) -> None:
    """Delete the saved addresses of a removed agent's databases, saying which couldn't be."""
    if kept := connections.forget(name, secrets):
        print(f"tlon: couldn't delete {', '.join(kept)} of {name} (is the Keychain locked?); "
              f"delete them in Keychain Access, under {vault.SERVICE}", file=sys.stderr)


def cmd_remove(args, extra) -> int:
    folder = registry.home_agents().get(args.name)
    root = folder or registry.external().get(args.name)
    secrets = connections.secrets_in(root) if root else set()
    if folder is None:
        registry.remove(args.name)
        ideas.forget(args.name)
        print(f"removed {args.name} (its folder is untouched)")
        _forget_addresses(args.name, secrets)
        _sync_jobs()
        return 0
    loose = registry.uncommitted(args.name)
    if loose and not args.force:
        registry.delete(args.name)  # raises, listing the files
    if not args.yes:
        if not sys.stdin.isatty():
            raise AgentError(f"{args.name} lives in the tlon home; pass --yes to delete {folder}")
        extra_files = f" and {len(loose)} file(s) git doesn't have" if loose else ""
        reply = input(f"delete {folder}{extra_files}, and its jobs? "
                      "Its history stays in git. [y/N] ")
        if reply.strip().lower() not in {"y", "yes"}:
            print("nothing removed")
            return 1
    commit = registry.delete(args.name, force=args.force)
    ideas.forget(args.name)
    print(f"deleted {args.name} in {commit}; to bring it back: "
          f"`git -C {paths.home()} revert {commit}`")
    _forget_addresses(args.name, secrets)
    _sync_jobs()
    return 0


def _last_commit(agent_path) -> str:
    cmd = ["git", "-C", str(agent_path), "log", "-1", "--format=%cs %s", "--", "."]
    result = subprocess.run(cmd, capture_output=True, text=True)
    return result.stdout.strip()[:60] if result.returncode == 0 else "-"


def _table(rows: list[list[str]]) -> None:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())


def cmd_ls(args, extra) -> int:
    agents = registry.load()
    if not agents:
        print("no agents yet; create one with `tlon new <name>`")
        return 0
    rows = [["NAME", "HARNESS", "LAST COMMIT", "PATH"]]
    for name, path in sorted(agents.items()):
        try:
            agent = registry.get(name)
            rows.append([name, agent.harness, _last_commit(path), str(path)])
        except AgentError as exc:
            rows.append([name, "?", f"invalid: {exc}", str(path)])
    _table(rows)
    return 0


def cmd_chat(args, extra) -> int:
    agent = registry.get(args.name)
    harness = harnesses.get(args.harness or agent.harness)
    run_id = runs.new_id()
    cmd = harness.chat(agent, run_id, extra)
    if args.dry_run:
        return _show(cmd)
    if harness.presets_chat_session:
        return _interactive(agent, harness.name, run_id, run_id, cmd, mode="chat")
    before = set(harness.sessions(agent))

    def discover() -> str | None:
        # Not one a run made meanwhile: a job's, or a "New ideas" run's from the app.
        others = before | {r.get("session_id") for r in runs.history(ideas=True)}
        return next((s for s in harness.sessions(agent) if s not in others), None)

    return _interactive(agent, harness.name, run_id, None, cmd, discover, mode="chat")


def cmd_run(args, extra) -> int:
    agent = registry.get(args.name)
    record = {}
    if args.ideas:
        if args.prompt is not None or args.job or args.scheduled or args.retries is not None:
            raise AgentError("--ideas is a run of its own: leave out -p, --job, --scheduled and "
                             "--retries")
        harness = harnesses.get(args.harness or agent.harness)
        return _new_ideas(agent, harness, args.run_id or runs.new_id(), extra, args.json,
                          args.dry_run)
    if args.scheduled:
        if not args.job:
            raise AgentError("--scheduled needs --job")
        if jobs.is_paused(agent.name, args.job):
            print(f"{agent.name}: {args.job} is paused, so this scheduled run was skipped; "
                  f"`tlon unpause {agent.name} {args.job}` resumes it", file=sys.stderr)
            return 0
        if args.job in agent.jobs:  # else the error below says it's gone
            due = catchup.check(agent, args.job, claim=not args.dry_run)
            if due.message:
                print(due.message, file=sys.stderr)
            if not due.run:
                return 0
            record = due.record()
    if args.prompt is not None:
        prompt = _prompt(args.prompt)
    elif not args.job:
        raise AgentError("pass the task with -p, or run one of the agent's jobs with --job")
    elif args.job not in agent.jobs:
        raise AgentError(f"{agent.name} has no job {args.job!r}; pass its task with -p")
    else:
        prompt = agent.jobs[args.job]["prompt"]
    harness = harnesses.get(args.harness or agent.harness)
    return _run(agent, harness, args.run_id or runs.new_id(), prompt, args.job, args.retries,
                extra, args.json, args.dry_run, own_job=args.prompt is None, **record)


def _run(agent: Agent, harness: harnesses.Harness, run_id: str, prompt: str, job: str | None,
         retries: int | None, extra: list[str], as_json: bool, dry_run: bool,
         own_job: bool = False, **record) -> int:
    """A headless run, resumed up to `retries` times if it fails (default: the job's
    `retries`, else none). `own_job`: it's one of the agent's jobs with the job's own prompt,
    so it's asked to leave ideas at the end (`ideas`), and so are its retries."""
    asks = own_job and agent.ideas
    cmd = harness.run(agent, run_id, prompt, extra, ideas=asks)
    if dry_run:
        return _show(cmd)
    code = _headless(agent, harness, run_id, run_id, cmd, as_json, asks, mode="run", job=job,
                     prompt=prompt, **record)
    if retries is None:
        retries = agent.jobs.get(job, {}).get("retries", 1) if job else 0
    previous = run_id
    for _ in range(retries):
        if code in (0, 130):
            break
        # A failed run is usually a transient provider error: continue the same session once
        # more, so the agent sees its partial work instead of starting over.
        print(f"{agent.name}: resuming run {previous[:8]} in {RETRY_DELAY_SECONDS}s to retry",
              file=sys.stderr)
        # Status reports the failed run as `retrying` until the retry starts, so apps wait for
        # the last attempt before saying the job failed.
        runs.note(previous, retry_at=(datetime.now(UTC) + timedelta(seconds=RETRY_DELAY_SECONDS))
                  .isoformat(timespec="seconds"))
        time.sleep(RETRY_DELAY_SECONDS)
        retry_id = runs.new_id()
        runs.note(previous, retried_by=retry_id)
        retry_prompt = RETRY_PROMPT.format(harness=harness.name, code=code)
        cmd = harness.resume(agent, run_id, retry_prompt, extra, ideas=asks)
        code = _headless(agent, harness, retry_id, run_id, cmd, as_json, asks, mode="resume",
                         job=job, resumed_from=previous, retry=True, prompt=retry_prompt)
        previous = retry_id
    return code


def cmd_resume(args, extra) -> int:
    previous = runs.find(args.run, args.agent)
    prompt = _prompt(args.prompt) if args.prompt is not None else None
    return _resume(previous, prompt, extra, args.json, args.dry_run,
                   args.run_id or runs.new_id())


def _resume(previous: dict, prompt: str | None, extra: list[str], as_json: bool,
            dry_run: bool, run_id: str, **record) -> int:
    """Continue `previous`'s session: headless with `prompt`, else in the interface."""
    agent = registry.get(previous["agent"])
    harness = harnesses.get(previous["harness"])
    session_id = previous.get("session_id")
    if not session_id:
        raise AgentError(f"run {previous['run_id'][:8]} has no recorded session to resume")
    cmd = harness.resume(agent, session_id, prompt, extra)
    if dry_run:
        return _show(cmd)
    record = {"mode": "resume", "resumed_from": previous["run_id"], **record}
    if prompt is None:
        return _interactive(agent, harness.name, run_id, session_id, cmd, **record)
    return _headless(agent, harness, run_id, session_id, cmd, as_json, prompt=prompt, **record)


def first_attempt(run: dict) -> dict:
    """The run an automatic retry retried (following retries of retries)."""
    by_id = {r["run_id"]: r for r in runs.history()}
    seen = {run["run_id"]}
    while run.get("retry") and run.get("resumed_from") in by_id \
            and run["resumed_from"] not in seen:
        run = by_id[run["resumed_from"]]
        seen.add(run["run_id"])
    return run


def retry_plan(run: dict) -> tuple[dict, str | None]:
    """What retrying `run` does: (the run whose prompt is sent again, the job to run instead,
    if it's one of the agent's jobs). Raises AgentError if it can't be retried."""
    short = run["run_id"][:8]
    if status.run_summary(run, datetime.now().astimezone(), read_log=False)["status"] \
            == "running":
        raise AgentError(f"run {short} is still running")
    first = first_attempt(run)
    agent = registry.get(first["agent"])
    mode, job = first.get("mode"), first.get("job")
    if mode == "run" and job in agent.jobs:
        return first, job
    if mode not in ("run", "resume") or not first.get("prompt"):
        raise AgentError(f"run {short} is a {mode or 'run'} without a task to send again; "
                         f"continue it with `tlon resume {short}`")
    if len(first["prompt"]) >= PROMPT_LIMIT:
        raise AgentError(f"run {short}'s task was longer than tlon keeps "
                         f"({PROMPT_LIMIT} characters); start it again with `tlon run`")
    return first, None


def cmd_retry(args, extra) -> int:
    run = runs.find(args.run, args.agent)
    first, job = retry_plan(run)
    agent = registry.get(first["agent"])
    run_id = args.run_id or runs.new_id()
    record = {"retry_of": run["run_id"]}
    if job:  # the job as agent.toml defines it now, with its own retries
        harness = harnesses.get(first.get("harness") or agent.harness)
        return _run(agent, harness, run_id, agent.jobs[job]["prompt"], job, None, extra,
                    args.json, args.dry_run, own_job=True, **record)
    if first.get("mode") == "resume":  # a follow-up failed: send it again in that session
        return _resume(first, first["prompt"], extra, args.json, args.dry_run, run_id, **record)
    harness = harnesses.get(first.get("harness") or agent.harness)
    return _run(agent, harness, run_id, first["prompt"], first.get("job"), 0, extra, args.json,
                args.dry_run, **record)


def cmd_pause(args, extra) -> int:
    agent = registry.get(args.name)
    names = jobs.set_paused(agent, args.jobs or None, True)
    print(f"paused {agent.name}: {', '.join(names)}; scheduled runs are skipped until "
          f"`tlon unpause {agent.name}`")
    warning = jobs.pause_warning(agent, names)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    return 0


def cmd_unpause(args, extra) -> int:
    agent = registry.get(args.name)
    names = jobs.set_paused(agent, args.jobs or None, False)
    print(f"unpaused {agent.name}: {', '.join(names)}; they run on schedule again")
    return 0


def _local(stamp: str | None) -> str:
    if not stamp:
        return "-"
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")


def cmd_runs(args, extra) -> int:
    history = [r for r in runs.history(ideas=True) if not args.name or r.get("agent") == args.name]
    history = history[-args.limit:]
    if args.json:
        for run in history:
            print(json.dumps(run))
        return 0
    if not history:
        print("no runs recorded yet")
        return 0
    rows = [["RUN", "AGENT", "KIND", "HARNESS", "STARTED", "EXIT"]]
    for r in history:
        kind = r.get("job") or r.get("mode", "-")
        if r.get("retry"):
            kind += " (retry)"
        if r.get("trigger") == "catch-up":
            kind += " (catch-up)"
        rows.append([r["run_id"][:8], r.get("agent", "-"), kind, r.get("harness", "-"),
                     _local(r.get("started_at")), _exit(r)])
    _table(rows)
    return 0


def _exit(run: dict) -> str:
    """A run's exit code, else `running`, or `lost` if it can't still be running."""
    if "exit_code" in run:
        return str(run["exit_code"])
    return status.run_summary(run, datetime.now().astimezone(), read_log=False)["status"]


def _all_jobs() -> list[tuple[Agent, str]]:
    found = []
    for name in sorted(registry.load()):
        agent = registry.get(name)
        found += [(agent, job) for job in sorted(agent.jobs)]
    return found


def cmd_schedule(args, extra) -> int:
    backend = scheduler.require()
    exe, path_env = scheduler.executable(), scheduler.durable_path()
    wanted = set()
    changes = 0
    for agent, job in _all_jobs():
        wanted.add(backend.entry(agent.name, job))
        change = backend.install(agent, job, exe, path_env, args.dry_run)
        if change:
            changes += 1
            print(f"{change}: {agent.name} {job} ({agent.jobs[job]['schedule']})")
    for path in backend.installed():
        if path not in wanted:
            changes += 1
            print(f"remove: {path.stem}")
            if not args.dry_run:
                backend.remove(path)
    if not changes:
        print(f"{len(wanted)} job(s) scheduled; nothing to change")
    hint = backend.note() if wanted and not args.dry_run else None
    if hint:
        print(f"note: {hint}")
    return 0


def cmd_jobs(args, extra) -> int:
    listed = _all_jobs()
    if not listed:
        print("no jobs; add [jobs.<name>] to an agent.toml, then run `tlon schedule`")
        return 0
    history = runs.history()
    exe, now = scheduler.executable(), datetime.now()
    rows = [["AGENT", "JOB", "SCHEDULE", "NEXT", "LAST RUN", "EXIT", "STATE"]]
    for agent, job in listed:
        spec = agent.jobs[job]
        state = status.job_state(agent, job, exe)
        last = next((r for r in reversed(history)
                     if r.get("agent") == agent.name and r.get("job") == job), None)
        last_run = f"{last['run_id'][:8]} {_local(last['started_at'])}" if last else "-"
        if last and last.get("trigger") == "catch-up":
            last_run += f" (catch-up for {_local(last.get('scheduled_for'))})"
        exit_code = _exit(last) if last else "-"
        upcoming = "paused" if jobs.is_paused(agent.name, job) else \
            schedule.parse(spec["schedule"]).next_run(now).strftime("%a %d %b %H:%M")
        rows.append([agent.name, job, spec["schedule"], upcoming, last_run, exit_code, state])
    _table(rows)
    if any(row[-1] != "scheduled" for row in rows[1:]):
        print("\nrun `tlon schedule` to install or update jobs")
    return 0


def cmd_status(args, extra) -> int:
    data = status.collect(args.name)
    if args.json:
        print(json.dumps(data["agents"][0] if args.name else data, indent=2))
    else:
        print(status.detail(data) if args.name else status.overview(data))
    return 0


def cmd_service(args, extra) -> int:
    try:
        if args.action == "install":
            data = service.install(args.port)
        else:
            data = getattr(service, args.action)()
    except AgentError as exc:
        if not args.json:
            raise
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(data, indent=2) if args.json else service.describe(data))
    wanted = {"install": True, "start": True, "restart": True}.get(args.action)
    return 1 if wanted and not data["running"] else 0


def cmd_serve(args, extra) -> int:
    if args.max_upload <= 0:
        raise AgentError("--max-upload must be at least 1 (MB)")
    if args.idle_limit < 0:
        raise AgentError("--idle-limit must be 0 (never) or more minutes")
    return server.serve(args.port, args.max_upload * 1024 * 1024, args.idle_limit * 60)


# Remote access


def _remote_state() -> dict:
    """What the running `tlon serve` says, or the files if none is running."""
    found = remote.ask("GET", "/remote")
    if found is not None:
        return {"serving": True, **found}
    settings = remote.config()
    return {"serving": False, **settings, "listening": False, "error": None,
            "name": remote.machine_name(), "addresses": [], "fingerprint": None,
            "devices": [{**d, "connected": False} for d in remote.Devices().listing()]}


def _remote_ports(data: dict) -> str:
    phones = data.get("phone_port") or data["port"]
    return (f"port {data['port']}" + " on this machine only" * bool(data.get("local"))
            + f", {phones} for phones" * (phones != data["port"]))


def _remote_on(args) -> int:
    given = {"port": args.port, "local": args.local, "phone_port": args.phone_port}
    changes = {"on": True, **{k: v for k, v in given.items() if v is not None}}
    if args.phone_port == "auto":
        changes["phone_port"] = None
    if args.phone_address is not None:
        changes["phone_addresses"] = [a for a in args.phone_address if a != "auto"]
    changes = remote.checked(changes)
    data = remote.ask("PUT", "/remote", changes)
    if data is None:
        remote.certificate()  # say now if it can't be made
        remote.save_config(**changes)
        data = remote.config()
        print(f"remote access is on, {_remote_ports(data)}; it starts with `tlon serve`, which "
              "isn't running (`tlon service install` keeps it running)")
    else:
        print(f"remote access is on, {_remote_ports(data)}")
    if data.get("local"):
        print("let phones reach it through Tailscale: tailscale serve --bg "
              f"--tcp={data['phone_port'] or data['port']} tcp://127.0.0.1:{data['port']}")
    print("a paired phone can do what you can do in tlon-app, and agents run commands on this "
          "machine: pair only your own")
    print("pair one with `tlon remote pair`")
    return 0


def _remote_off(args) -> int:
    if remote.ask("PUT", "/remote", {"on": False}) is None:
        remote.save_config(on=False)
    print("remote access is off; paired devices stay paired for next time")
    return 0


def _remote_status(args) -> int:
    data = _remote_state()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    if not data["on"]:
        print("remote access is off; turn it on with `tlon remote on`")
    elif data["listening"]:
        print(f"remote access is on, {_remote_ports(data)}: "
              + (", ".join(data["addresses"]) or "no address for phones; is Tailscale running?"))
    else:
        print(f"remote access is on, {_remote_ports(data)}, but nothing is listening: "
              + (data["error"] or "`tlon serve` isn't running"))
    count = len(data["devices"])
    print(f"{count} paired device{'s' * (count != 1)}")
    return 0


def _remote_pair(args) -> int:
    """The code goes to stdout, for you or a QR encoder; everything else to stderr."""
    data = remote.ask("POST", "/remote/pair")
    if data is None:
        raise AgentError("`tlon serve` isn't running: a phone pairs with it")
    if args.json:
        print(json.dumps(data))
        return 0
    print(data["text"], flush=True)
    print("open this on your phone within 5 minutes; it works once, for whoever has it",
          file=sys.stderr)
    if not sys.stdout.isatty():
        return 0
    try:
        while (found := remote.ask("GET", "/remote/pair") or {}).get("state") == "waiting":
            time.sleep(1)
    except KeyboardInterrupt:
        remote.ask("DELETE", "/remote/pair")
        print("\ncancelled: the code no longer works", file=sys.stderr)
        return 130
    if found.get("state") != "paired":
        raise AgentError("the code no longer works; run `tlon remote pair` for a new one")
    print(f"paired with {found['device']['name']}", file=sys.stderr)
    return 0


def _remote_devices(args) -> int:
    devices = _remote_state()["devices"]
    if args.json:
        print(json.dumps(devices, indent=2))
    elif devices:
        _table([["ID", "NAME", "PAIRED", "LAST SEEN"],
                *([d["id"], d["name"], _local(d["paired_at"]),
                   "now" if d["connected"] else _local(d["last_seen"])] for d in devices)])
    else:
        print("no paired devices; pair one with `tlon remote pair`")
    return 0


def _remote_remove(args) -> int:
    if not re.fullmatch(r"[0-9a-f]+", args.id):
        raise AgentError("no paired device has that id; see `tlon remote devices`")
    if remote.ask("DELETE", f"/remote/devices/{args.id}") is None \
            and not remote.Devices().remove(args.id):
        raise AgentError("no paired device has that id; see `tlon remote devices`")
    print(f"removed {args.id}: it can't connect any more")
    return 0


_REMOTE = {"on": _remote_on, "off": _remote_off, "status": _remote_status,
           "pair": _remote_pair, "devices": _remote_devices, "remove": _remote_remove}


def cmd_remote(args, extra) -> int:
    return _REMOTE[args.action](args)


def _port_or_auto(text: str) -> int | str:
    return text if text == "auto" else int(text)


def _remote_parser(sub) -> None:
    s = sub.add_parser("remote", help="let your phone reach this machine's agents over the "
                       "network (off by default)")
    s.set_defaults(func=cmd_remote)
    actions = s.add_subparsers(dest="action", required=True)
    a = actions.add_parser("on", help="listen for paired phones, with TLS")
    a.add_argument("--port", type=int, metavar="N",
                   help=f"port to listen on (default {remote.DEFAULT_PORT}, or the last one)")
    a.add_argument("--local", action=argparse.BooleanOptionalAction,
                   help="listen on this machine only, for `tailscale serve` to pass phones on "
                   "(--no-local: on every address again)")
    a.add_argument("--phone-port", type=_port_or_auto, metavar="N",
                   help="port phones connect to, if it isn't --port (`auto`: it is)")
    a.add_argument("--phone-address", action="append", metavar="ADDRESS",
                   help="address or name phones connect to, instead of those tlon finds; "
                   "repeat it for more (`auto`: those tlon finds)")
    actions.add_parser("off", help="stop listening, and end every phone's connections")
    a = actions.add_parser("status", help="whether it's on, where it listens and how many "
                           "devices are paired")
    a.add_argument("--json", action="store_true", help="print everything as JSON")
    a = actions.add_parser("pair", help="show a one-time code that pairs a phone")
    a.add_argument("--json", action="store_true", help="print the code and its text as JSON")
    a = actions.add_parser("devices", help="list the paired devices")
    a.add_argument("--json", action="store_true", help="print them as JSON")
    a = actions.add_parser("remove", help="unpair a device, ending its connections at once")
    a.add_argument("id")


SPEAKERS = {"user": "you", "steer": "you", "reply": "agent", "note": "agent", "tool": "tool",
            "tool_output": "output"}


def cmd_search(args, extra) -> int:
    if args.limit < 1:
        raise AgentError("--limit must be at least 1")
    try:
        found = search.search(" ".join(args.query), limit=args.limit, agent=args.agent)
    except search.QueryError as exc:
        raise AgentError(str(exc)) from None
    except search.sqlite3.Error as exc:  # the index is locked (a long rebuild) or broken
        raise AgentError(f"search index error: {exc}") from None
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    bold = sys.stdout.isatty()
    for hit in found["results"]:
        where = f"run {hit['run_id'][:8]}, turn {hit['turn']}" if hit["run_id"] else ""
        print(" · ".join(x for x in (hit["agent"], hit["title"], _local(hit["at"]), where) if x))
        print(f"  {SPEAKERS.get(hit['piece'], hit['piece']):<7}{_marked(hit, bold)}")
    total, chats = found["total_messages"], found["total_conversations"]
    if not total:
        print("no matches")
    else:
        more = f"; showing {len(found['results'])}" if total > len(found["results"]) else ""
        print(f"\n{total} message{'s' * (total != 1)} in {chats} "
              f"conversation{'s' * (chats != 1)}{more} · {found['took_ms']} ms")
    outputs = found["tool_output_matches"]
    if outputs and "in" not in found["filters"]:
        print(f"+ {outputs} match{'es' * (outputs != 1)} in tool output: add in:tools")
    return 0


def _marked(hit: dict, bold: bool) -> str:
    """A snippet with its matches in bold on a terminal. Offsets are UTF-16 code units."""
    text = hit["snippet"]
    if not bold or not hit["highlights"]:
        return text
    units = text.encode("utf-16-le")
    out, last = [], 0
    for start, end in hit["highlights"]:
        out += [units[last * 2:start * 2].decode("utf-16-le"), "\033[1m",
                units[start * 2:end * 2].decode("utf-16-le"), "\033[0m"]
        last = end
    return "".join(out) + units[last * 2:].decode("utf-16-le")


# Backups


def cmd_backup(args, extra) -> int:
    def stop(signum, frame):  # as Ctrl-C: end the commands it runs, and clear its copies
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        return _BACKUP[args.action](args)
    except KeyboardInterrupt:
        print("\ntlon: stopped; earlier copies are as they were", file=sys.stderr)
        return 130


def _backup_now(args) -> int:
    results = backups.run(args.agents, args.scheduled, lambda line: print(line, flush=True))
    if not results and not args.scheduled:
        print("nothing to back up: no agent is on (`tlon backup on <agent>`)")
    return 1 if any(results.values()) else 0


def _backup_status(args) -> int:
    data = backups.overview()
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    place = data["place"]
    if not place:
        print("backups are off; set them up with `tlon backup connect`")
        return 0
    state = {"ok": "on", "running": "backing up now", "failing": "failing"}[data["state"]]
    print(f"{state} · {place['to']} · as {place['machine']}")
    print(f"every day at {data['time']} · keeps {data['keep']} days of databases"
          + ("" if data["next"] else " · not scheduled: run `tlon backup connect` again"))
    if data["error"]:
        print(f"problem since {_local(data['error']['since'])}: {data['error']['message']}")
    if not data["agents"]:
        return 0
    print()
    rows = [["AGENT", "BACKUP", "DATABASES", "FILES", "SIZE", "LAST GOOD COPY", "PROBLEM"]]
    for a in data["agents"]:
        rows.append([a["name"], _switch(a, data["has_key"]), str(a["databases"]),
                     str(a["files"]), backups.size_text(a["bytes"]), _local(a["last_ok"]),
                     a["error"]["message"] if a["error"] else "-"])
    _table(rows)
    for a in data["agents"]:
        if a["plain_copies"]:
            print(f"\n{a['name']} is private now, but {a['plain_copies']} earlier copies aren't "
                  f"encrypted; delete them with `tlon backup delete-plain {a['name']}`")
    return 0


def _switch(agent: dict, has_key: bool) -> str:
    if agent["on"]:
        return "encrypted" if agent["private"] else "on"
    return "off (private)" if agent["private"] else "off"


def _yes(question: str, args, needed: str = "pass --yes") -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise AgentError(f"this needs a yes; {needed}")
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}


def _backup_connect(args) -> int:
    if args.command:
        if args.place:
            raise AgentError("pass a place or --command, not both")
        place = {"kind": "command", "command": args.command,
                 "restore_command": args.restore_command}
    elif not args.place:
        raise AgentError("where to? `hf` (a private Hugging Face bucket), a folder's path, or "
                         "--command")
    elif args.restore_command:
        raise AgentError("--restore-command goes with --command")
    elif args.place == "hf" or args.place.startswith("hf://"):
        place = {"kind": "hf", "to": "" if args.place == "hf" else args.place}
    else:
        place = {"kind": "folder", "to": os.path.abspath(os.path.expanduser(args.place))}
    before = backups.overview()
    known = {a["name"]: a for a in before["agents"]}
    if args.agents:
        names = [n.strip() for n in args.agents.split(",") if n.strip()]
    else:
        names = [a["name"] for a in before["agents"] if a["on"]]
        if args.yes and not args.all and not before["place"]:
            raise AgentError("say which agents with --agents a,b, or --all")
    for name in names:
        if name not in known:
            raise AgentError(f"unknown agent {name!r}; see `tlon ls`")
    rows = [["AGENT", "BACKUP", "DATABASES", "FILES", "SIZE"]]
    for name, a in known.items():
        chosen = name in names or (bool(before["place"]) and a["on"])
        rows.append([name, _switch({**a, "on": chosen}, before["has_key"]), str(a["databases"]),
                     str(a["files"]), backups.size_text(a["bytes"])])
    if known:
        _table(rows)
        print()
    where = place.get("to") or place.get("command") or "a private bucket on Hugging Face"
    if not _yes(f"back these up to {where}, now and every day at {backups.TIME}?", args,
                "pass --yes, with --agents a,b or --all"):
        print("nothing changed")
        return 1
    body = {"place": place, "agents": dict.fromkeys(names, True)}
    if args.keep is not None:
        body["keep"] = args.keep
    if args.no_new_agents:
        body["new_agents"] = False
    warning = backups.configure(body)
    print(f"connected: {backups.read()['place']['to']}")
    if warning:
        print(f"tlon: {warning}", file=sys.stderr)
    results = backups.run(say=lambda line: print(line, flush=True))
    return 1 if any(results.values()) else 0


def _backup_disconnect(args) -> int:
    where = (backups.read()["place"] or {}).get("to")
    if not where:
        print("backups are already off")
        return 0
    backups.disconnect()
    print(f"backups are off; the copies stay in {where}")
    return 0


def _backup_switch(args) -> int:
    on = args.action == "on"
    if on and not backups.read()["place"]:
        raise backups.NoPlace()
    backups.configure({"agents": {args.name: on}})
    print(f"{args.name}: backup {'on' if on else 'off; its copies stay'}")
    if not on:
        return 0
    return 1 if any(backups.run([args.name], say=print).values()) else 0


def _with_key(work, machine: str | None):
    """`work()`, asking for the recovery key if it needs one that isn't here."""
    try:
        return work()
    except backups.Error as exc:
        if exc.reason != "key" or not sys.stdin.isatty():
            raise
        print(f"tlon: {exc}", file=sys.stderr)
    own = (backups.read()["place"] or {}).get("machine")
    other = machine if machine and machine != own else None
    recovery.remember(getpass.getpass("recovery key (not shown): "), other)
    return work()


def _backup_copies(args) -> int:
    found = _with_key(lambda: restores.copies(args.name, args.machine), args.machine)
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    rows = [["DATABASE", "COPY", "WHEN", "SIZE", "TABLES"]]
    for store in found["databases"]:
        for c in store["copies"]:
            rows.append([store["id"], c["id"], _local(c["at"]), backups.size_text(c["size"]),
                         "-" if c["tables"] is None else str(c["tables"])])
    if len(rows) > 1:
        _table(rows)
    if found["files"]:
        files = found["files"]
        print(f"{backups.count(files['count'], 'file')}, {backups.size_text(files['bytes'])}, "
              f"as of {_local(files['at'])}")
    if len(rows) == 1 and not found["files"]:
        print(f"no copies of {args.name} from {found['machine']}")
    others = [m for m in found["machines"] if m != found["machine"]]
    if others:
        print(f"also from: {', '.join(others)} (--machine)")
    return 0


def _backup_restore(args) -> int:
    name, machine = args.name, args.machine
    found = _with_key(lambda: restores.copies(name, machine), machine)
    stores = {s["id"]: s for s in found["databases"]}
    if args.copy and not args.database:
        if len(stores) != 1:
            raise AgentError("--copy needs --database")
        args.database = next(iter(stores))
    if args.database and args.database not in stores:
        raise AgentError(f"there are no copies of {args.database!r}; see "
                         f"`tlon backup copies {name}`")
    wanted = [args.database] if args.database else [] if args.files else list(stores)
    plan = []
    for id_ in wanted:
        copy = next((c for c in stores[id_]["copies"] if args.copy in (None, c["id"])), None)
        if copy is None:
            raise AgentError(f"{id_} has no copy {args.copy!r}")
        plan.append((id_, copy["id"]))
        print(f"{id_}: the copy of {_local(copy['at'])} ({backups.size_text(copy['size'])}); "
              "what's there now is kept beside it")
    files = bool(found["files"]) and (args.files or not args.database)
    if files:
        print("files: only the ones that aren't here; nothing is replaced")
    if not plan and not files:
        print(f"no copies of {name} from {found['machine']}")
        return 1
    if not _yes(f"restore {name} from {found['machine']}?", args):
        print("nothing changed")
        return 1
    for id_, copy in plan:
        kept = restores.restore_database(name, id_, copy, machine)["kept"]
        print(f"{id_}: restored" + (f"; the one before is {kept}" if kept else ""))
    if files:
        done = restores.restore_files(name, machine)
        print(f"files: {done['restored']} put back, {done['different']} different ones left "
              "as they are")
    return 0


def _backup_key(args) -> int:
    if args.enter or args.machine:
        typed = getpass.getpass("recovery key (not shown): ") if sys.stdin.isatty() \
            else sys.stdin.readline()
        recovery.remember(typed, args.machine)
        print("saved")
        return 0
    print(recovery.ensure())
    print("Save it somewhere safe, away from this machine: without it nobody can open the "
          "backups of private agents.", file=sys.stderr)
    return 0


def _backup_delete_plain(args) -> int:
    if not _yes(f"delete {args.name}'s copies that aren't encrypted? They can't be brought "
                "back.", args):
        print("nothing deleted")
        return 1
    backups.delete_plain(args.name)
    print(f"{args.name}: its unencrypted copies are deleted")
    return 0


_BACKUP = {None: _backup_now, "status": _backup_status, "connect": _backup_connect,
           "disconnect": _backup_disconnect, "on": _backup_switch, "off": _backup_switch,
           "copies": _backup_copies, "restore": _backup_restore, "key": _backup_key,
           "delete-plain": _backup_delete_plain}


def _backup_parser(sub) -> None:
    s = sub.add_parser("backup", help="back up agents' databases and files, now and every day, "
                       "and restore them")
    s.add_argument("--agent", action="append", dest="agents", metavar="NAME",
                   help="only this agent (repeatable); without it, every agent that's on")
    s.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_backup)
    actions = s.add_subparsers(dest="action", metavar="ACTION")
    a = actions.add_parser("status", help="where backups go, and each agent's last good copy")
    a.add_argument("--json", action="store_true", help="print the API's JSON")
    a = actions.add_parser("connect", help="choose where backups go, and start")
    a.add_argument("place", nargs="?", help="`hf` for a private Hugging Face bucket (or "
                   "hf://buckets/you/name), or a folder's path, such as on another disk")
    a.add_argument("--command", help="your own command instead, with {folder} where the folder "
                   "to copy goes, and {agent}")
    a.add_argument("--restore-command", help="the command that copies back into {folder}")
    which = a.add_mutually_exclusive_group()
    which.add_argument("--agents", metavar="A,B", help="only these agents")
    which.add_argument("--all", action="store_true", help="every agent that isn't private")
    a.add_argument("--keep", type=int, metavar="DAYS",
                   help=f"days of dated copies to keep (default {backups.KEEP})")
    a.add_argument("--no-new-agents", action="store_true",
                   help="leave out agents made later, until you turn them on")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")
    actions.add_parser("disconnect", help="stop; the copies stay where they are")
    for name, words in (("on", "back up this agent too, starting now"),
                        ("off", "stop backing up this agent; its copies stay")):
        a = actions.add_parser(name, help=words)
        a.add_argument("name", metavar="agent")
    a = actions.add_parser("copies", help="list an agent's copies")
    a.add_argument("name", metavar="agent")
    a.add_argument("--machine", help="copies made on another machine")
    a.add_argument("--json", action="store_true", help="print the API's JSON")
    a = actions.add_parser("restore", help="bring back an agent's databases and missing files")
    a.add_argument("name", metavar="agent")
    a.add_argument("--database", metavar="ID", help="only this database")
    a.add_argument("--copy", metavar="ID", help="this copy of it (default: the newest)")
    a.add_argument("--files", action="store_true", help="only the files that aren't here")
    a.add_argument("--machine", help="from copies made on another machine")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")
    a = actions.add_parser("key", help="show the recovery key of private agents' backups, "
                           "making it the first time")
    a.add_argument("--enter", action="store_true", help="type in a key you already have")
    a.add_argument("--machine", help="type in the key of another machine's backups")
    a = actions.add_parser("delete-plain", help="delete a private agent's copies made before "
                           "it was private")
    a.add_argument("name", metavar="agent")
    a.add_argument("-y", "--yes", action="store_true", help="don't ask")


def _run_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise argparse.ArgumentTypeError("not a run id") from None


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tlon", description=__doc__,
        epilog="Arguments after `--` go to the harness unchanged.")
    p.add_argument("--version", action="version", version=f"tlon {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("new", help="create an agent from the template")
    s.add_argument("name", help="lowercase letters, digits and hyphens")
    mission = s.add_mutually_exclusive_group()
    mission.add_argument("--mission", help="what the agent is for (default: it asks you)")
    mission.add_argument("--edit", action="store_true", help="write MISSION.md in $EDITOR first")
    s.add_argument("--description", help="one line shown in listings")
    s.add_argument("--title", help="the name apps show, any text (default: the name); the "
                                   "name stays the agent's id and folder")
    s.add_argument("--path", help="create it here instead of the home's agents/ folder")
    s.add_argument("--no-dream", action="store_true", help="don't add the daily dream job")
    s.add_argument("--harness", choices=harnesses.NAMES,
                   help="the harness it runs on (default: config.toml's, or tau)")
    s.add_argument("--model", help="its model, e.g. huggingface/moonshotai/Kimi-K3 for Tau "
                                   "(default: config.toml's, else the harness's)")
    s.add_argument("--thinking", choices=THINKING_LEVELS,
                   help="Tau's thinking level (default: Tau's for the model)")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("add", help="register an agent folder outside the home folder")
    s.add_argument("path")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("remove", help="delete an agent in the home, or unregister an external "
                       "one (its folder is untouched); drops its jobs")
    s.add_argument("name")
    s.add_argument("-y", "--yes", action="store_true", help="delete without asking")
    s.add_argument("--force", action="store_true",
                   help="also delete files git doesn't have (changed, untracked or ignored)")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("status", help="each agent's health, last run, next job and problems; "
                       "with a name, that agent in detail")
    s.add_argument("name", nargs="?")
    s.add_argument("--json", action="store_true",
                   help="print everything as JSON (for scripts and UIs)")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("serve", help="serve the local API that apps such as tlon-app use")
    s.add_argument("--port", type=int, default=7777,
                   help="port on 127.0.0.1 (default 7777; 0 picks a free one)")
    s.add_argument("--max-upload", type=int, default=100, metavar="MB",
                   help="largest file apps can attach to a message (default 100 MB)")
    s.add_argument("--idle-limit", type=int, default=30, metavar="MIN",
                   help="end a chat's harness process after this many idle minutes "
                        "(default 30; 0 never)")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("service", help="keep tlon serve running in the background, with "
                       "launchd (macOS) or systemd (Linux)")
    s.add_argument("action", choices=("install", "start", "stop", "restart", "status",
                                      "uninstall"),
                   help="install (or update) and start it; start, stop or restart it; show "
                        "its status; or remove it. Each is safe to repeat")
    s.add_argument("--port", type=int, default=service.DEFAULT_PORT,
                   help="with install: the port on 127.0.0.1 (default 7777)")
    s.add_argument("--json", action="store_true",
                   help="print the result as JSON (for apps), errors too")
    s.set_defaults(func=cmd_service)

    _remote_parser(sub)

    s = sub.add_parser("ls", help="list registered agents")
    s.set_defaults(func=cmd_ls)

    s = sub.add_parser("chat", help="open the harness's interactive interface for an agent")
    s.add_argument("name")
    s.add_argument("--harness", choices=harnesses.NAMES)
    s.add_argument("--dry-run", action="store_true", help="print the command instead")
    s.set_defaults(func=cmd_chat)

    s = sub.add_parser("run", help="run one task headless and record it")
    s.add_argument("name")
    s.add_argument("-p", "--prompt",
                   help="the task, or - to read stdin (default with --job: the job's prompt)")
    s.add_argument("--harness", choices=harnesses.NAMES)
    s.add_argument("--job", help="run this job of the agent, or record the run under this name")
    s.add_argument("--ideas", action="store_true",
                   help="only look for up to three ideas for what to ask it next, to show on "
                        "its page (it changes nothing else, and stops after 5 minutes)")
    s.add_argument("--scheduled", action="store_true",
                   help="run only if the job is due: not paused, and not run since its last "
                        "time (scheduled jobs pass this)")
    s.add_argument("--retries", type=int, choices=range(6), metavar="N",
                   help="if it fails, resume the session up to N times "
                        "(default: the job's `retries`, 1; 0 without --job)")
    s.add_argument("--json", action="store_true", help="print the result as JSON")
    s.add_argument("--dry-run", action="store_true", help="print the command instead")
    s.add_argument("--run-id", type=_run_id, help=argparse.SUPPRESS)  # set by `tlon serve`
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("resume", help="continue a run's conversation")
    s.add_argument("run", help="run id or prefix, or `last`")
    s.add_argument("--agent", help="with `last`: the newest run of this agent")
    s.add_argument("-p", "--prompt", help="follow up headless instead of opening the interface")
    s.add_argument("--json", action="store_true", help="print the result as JSON")
    s.add_argument("--dry-run", action="store_true", help="print the command instead")
    s.add_argument("--run-id", type=_run_id, help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("retry", help="run a finished run's task again: a job runs as defined "
                       "now, a one-off with the same prompt")
    s.add_argument("run", help="run id or prefix, or `last`")
    s.add_argument("--agent", help="with `last`: the newest run of this agent")
    s.add_argument("--json", action="store_true", help="print the result as JSON")
    s.add_argument("--dry-run", action="store_true", help="print the command instead")
    s.add_argument("--run-id", type=_run_id, help=argparse.SUPPRESS)
    s.set_defaults(func=cmd_retry)

    s = sub.add_parser("jobs", help="list every agent's scheduled jobs")
    s.set_defaults(func=cmd_jobs)

    s = sub.add_parser("pause", help="skip an agent's scheduled runs (all its jobs, or these) "
                       "until `tlon unpause`; the scheduler keeps them")
    s.add_argument("name")
    s.add_argument("jobs", nargs="*", metavar="job")
    s.set_defaults(func=cmd_pause)

    s = sub.add_parser("unpause", help="run paused jobs on schedule again")
    s.add_argument("name")
    s.add_argument("jobs", nargs="*", metavar="job")
    s.set_defaults(func=cmd_unpause)

    s = sub.add_parser(
        "schedule", help="install, update or remove scheduled jobs for all agents",
        description="Sync jobs for all agents. Preview with `tlon schedule --dry-run` first.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Add a job in agent.toml, for example:

  [jobs.digest]
  schedule = "weekdays 08:00"
  prompt = "Summarize yesterday's work in outputs/digest.md."

Use local time on this machine (24-hour HH:MM). Choose daily, weekdays,
weekends or days from mon to sun, e.g. "mon,thu 18:00".

After adding, removing or rescheduling a job, check the preview for
unrelated changes. Run `tlon schedule` to apply and `tlon jobs` to verify.
Changes to just the prompt or retries take effect on the next run.""")
    s.add_argument("--dry-run", action="store_true", help="show changes without making them")
    s.set_defaults(func=cmd_schedule)

    _backup_parser(sub)

    s = sub.add_parser("search", help="search the conversations tlon started")
    s.add_argument("query", nargs="+", help='words, "exact phrases" and filters such as '
                   "from:me, after:2026-12-01, in:tools, is:failed, kind:chat")
    s.add_argument("--agent", help="only this agent's conversations")
    s.add_argument("-n", "--limit", type=int, default=20, help="how many matches (default 20)")
    s.add_argument("--json", action="store_true", help="print the API's JSON")
    s.set_defaults(func=cmd_search)

    s = sub.add_parser("runs", help="list recent runs")
    s.add_argument("name", nargs="?", help="only this agent's runs")
    s.add_argument("-n", "--limit", type=int, default=20)
    s.add_argument("--json", action="store_true", help="one JSON object per run")
    s.set_defaults(func=cmd_runs)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, extra = argv[:split], argv[split + 1:]
    args = parser().parse_args(argv)
    try:
        home.ensure()
        return args.func(args, extra)
    except AgentError as exc:
        print(f"tlon: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
