"""`tlon`: create, run, resume, schedule and list autonomous agents."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from tlon import (
    AgentError,
    __version__,
    catchup,
    create,
    harnesses,
    home,
    jobs,
    paths,
    registry,
    runs,
    schedule,
    scheduler,
    search,
    server,
    service,
    status,
    subagents,
)
from tlon.manifest import THINKING_LEVELS, Agent

RETRY_DELAY_SECONDS = 30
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
        env = subagents.environ(agent, harness_name)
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
              cmd: list[str], as_json: bool, **record) -> int:
    log = runs.log_path(agent.name, run_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    if record.get("prompt"):
        record["prompt"] = record["prompt"][:PROMPT_LIMIT]
    harnesses.prepare(agent)
    runs.start(run_id, agent=agent.name, harness=harness.name, session_id=session_id,
               log=str(log), **record)
    print(f"{agent.name}: run {run_id[:8]} started; log: {log}", file=sys.stderr)
    code, output = 1, []
    try:
        with log.open("w", encoding="utf-8") as out, subprocess.Popen(
            cmd, cwd=agent.path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
            env=subagents.environ(agent, harness.name)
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


def cmd_remove(args, extra) -> int:
    folder = registry.home_agents().get(args.name)
    if folder is None:
        registry.remove(args.name)
        print(f"removed {args.name} (its folder is untouched)")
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
    print(f"deleted {args.name} in {commit}; to bring it back: "
          f"`git -C {paths.home()} revert {commit}`")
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
        return next((s for s in harness.sessions(agent) if s not in before), None)

    return _interactive(agent, harness.name, run_id, None, cmd, discover, mode="chat")


def cmd_run(args, extra) -> int:
    agent = registry.get(args.name)
    record = {}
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
                extra, args.json, args.dry_run, **record)


def _run(agent: Agent, harness: harnesses.Harness, run_id: str, prompt: str, job: str | None,
         retries: int | None, extra: list[str], as_json: bool, dry_run: bool,
         **record) -> int:
    """A headless run, resumed up to `retries` times if it fails (default: the job's
    `retries`, else none)."""
    cmd = harness.run(agent, run_id, prompt, extra)
    if dry_run:
        return _show(cmd)
    code = _headless(agent, harness, run_id, run_id, cmd, as_json, mode="run", job=job,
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
        cmd = harness.resume(agent, run_id, retry_prompt, extra)
        code = _headless(agent, harness, retry_id, run_id, cmd, as_json, mode="resume",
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
                    args.json, args.dry_run, **record)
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
    history = [r for r in runs.history() if not args.name or r.get("agent") == args.name]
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

    s = sub.add_parser("service", help="run tlon serve in the background as a systemd user "
                       "service (Linux), for apps that connect over SSH")
    s.add_argument("action", choices=("install", "start", "stop", "restart", "status",
                                      "uninstall"),
                   help="install (or update) and start it; start, stop or restart it; show "
                        "its status; or remove it. Each is safe to repeat")
    s.add_argument("--port", type=int, default=service.DEFAULT_PORT,
                   help="with install: the port on 127.0.0.1 (default 7777)")
    s.add_argument("--json", action="store_true",
                   help="print the result as JSON (for apps), errors too")
    s.set_defaults(func=cmd_service)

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

    s = sub.add_parser("schedule", help="install, update or remove scheduled jobs from manifests")
    s.add_argument("--dry-run", action="store_true", help="show changes without making them")
    s.set_defaults(func=cmd_schedule)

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
