# agents

A thin CLI for running Alejandro's autonomous, specialized agents (content-bot, impact-bot, video-producer, and more) on any coding-agent harness: Tau first, then pi and Claude Code.

It is not a framework. Each agent keeps its identity in its own git repository. This CLI only knows how to **launch, resume, schedule, and list** agents.

> Status: steps 1 and 2 are done: `add`, `remove`, `ls`, `chat`, `run`, `runs`, `resume`, `jobs` and `schedule`, with the Tau adapter. `new` and the pi and Claude Code adapters come next.

## Install

```bash
uv tool install --editable ~/repos/alejandro-ao/agents
agents add ~/repos/alejandro-ao/content-bot
agents chat content-bot
```

## Concepts

**An agent is a folder plus `agent.toml`.** The folder is a git repository with the agent's identity files:

| File | Purpose |
| --- | --- |
| `AGENTS.md` | How the agent operates. Read automatically by Tau and pi. Claude Code reads it through `CLAUDE.md`. |
| `MISSION.md` | Goals and standing workflow rules. |
| `MEMORY.md` | Verified lessons, with dates and evidence. |
| `USER.md` | Who Alejandro is. One shared file, linked into every agent. |
| `.agents/skills/` | Procedures, including the `dreaming` skill. |
| `agent.toml` | What this CLI reads: harness, models, context files, jobs. |

Agents edit their own files freely and commit and push every change. Git is the backup and the undo. A daily **dream** job consolidates those files and ends in one `DREAM: <summary>` commit.

## Manifest

```toml
name = "content-bot"
description = "Posts and resurfaces content on X and LinkedIn"
harness = "tau"                       # default; --harness overrides
context = ["MISSION.md", "~/agents/USER.md", "MEMORY.md"]   # appended to the system prompt
skills = ".agents/skills"

[models]
tau = "openai-codex/gpt-6.2-sol"
claude = "opus"
pi = "openai-codex/gpt-6.2-sol"

[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream: follow the dreaming skill."
```

## Commands (v1)

| Command | Does |
| --- | --- |
| `agents add <folder>` / `agents remove <name>` | Register or unregister an existing agent folder (the folder is untouched). |
| `agents new <name>` | Create an agent from the template (identity files, dreaming skill, `.gitignore`, `agent.toml`), link the shared `USER.md`, and register it. |
| `agents chat <name>` | Open the harness's own interactive interface with the agent's context loaded. Replaces per-agent shell functions. |
| `agents run <name> -p "task" [--json]` | Run one task headless and record the run. `-p -` reads the task from stdin. |
| `agents runs [name]` | List recent runs: id, agent, job, harness, start time, exit code, log. |
| `agents resume <run-id \| --last> [-p "follow-up"]` | Continue a run's conversation: interactive by default, headless with `-p`. |
| `agents ls` | List registered agents with their harness and last commit. |
| `agents jobs` | One table of every agent's jobs: schedule, next run, last run and its exit code, and whether launchd has the current version. Only agent jobs are listed. |
| `agents schedule [--dry-run]` | Sync launchd with the manifests: add or update `~/Library/LaunchAgents/com.alejandro.agents.<name>.<job>.plist` and load it, and remove plists for jobs that no longer exist. Jobs are defined only in `agent.toml`; plists are generated. |

Arguments after `--` go to the harness unchanged, so no harness feature is hidden. `--dry-run` on `chat`, `run` and `resume` prints the harness command instead of running it.

## Jobs

A job is a schedule plus a prompt in `agent.toml`:

```toml
[jobs.dream]
schedule = "daily 07:00"     # or weekdays 09:30, weekends 10:00, mon 09:00, mon,thu 18:00
prompt = "Dream: follow the dreaming skill."
```

At that time, launchd runs `agents run <name> --job <job> -p "<prompt>"`. That's an ordinary headless run: it's recorded in `agents runs`, its log is kept, and `agents resume <run>` continues its conversation. Times are local. If the Mac is asleep, launchd runs the job when it wakes.

`agents schedule` saves the current `PATH`, with symlinks resolved (so per-shell fnm folders become stable node folders), into each plist. That lets the harness and the tools it calls be found under launchd. Re-run `agents schedule` after changing a job or installing new tools. Output from the `agents` command itself goes to `~/.local/state/agents/logs/<name>/<job>.out.log` and `.err.log`.

## Conversations and sessions

Every run, whether interactive, headless, or a scheduled job, gets a run id. Headless runs pass it to the harness as the session id (`--session-id`). Tau doesn't accept a preset id in its interactive interface, so for `chat` the CLI compares `tau sessions` before and after and records the new session's id. The CLI appends one record per run to `~/.local/state/agents/runs.jsonl`:

```json
{"run_id": "…", "agent": "content-bot", "harness": "tau", "session_id": "…", "mode": "run",
 "job": "dream", "started_at": "…", "exit_code": 0, "log": "~/.local/state/agents/logs/content-bot/<run_id>.jsonl"}
```

So you can:

- **Chat with an agent:** `agents chat content-bot` opens the harness's interactive interface.
- **Pick up a job's conversation:** `agents runs content-bot`, then `agents resume <run-id>` opens that session in the harness's interface, with the job's full history.
- **Follow up headless:** `agents resume <run-id> -p "…"` continues the same session and returns JSON. The Slack gateway (#3) uses this.

A session belongs to the harness that started it. `resume` always reuses that harness.

## Harness adapters

Each adapter is a small function that turns a manifest and a request into a command line.

| | Tau | pi | Claude Code |
| --- | --- | --- | --- |
| Working dir | `--cwd` | run in the repo | run in the repo |
| Extra context | `--append-system-prompt FILE`, repeated | `--append-system-prompt`, repeated | files joined, one `--append-system-prompt` |
| `AGENTS.md` | automatic | automatic | via `CLAUDE.md` |
| Skills | from the repo | `--skill <dir>` | `.claude/skills` symlinks |
| Headless | `-p --mode json` | `-p --mode json` | `-p --output-format json` |
| New session id | `--session-id` (print mode only; for chats the CLI reads the new id from `tau sessions`) | `--session-id` | `--session-id <uuid>` |
| Resume | `--session` | `--session` | `--resume` |

Headless runs always use the harness's JSON event stream. It is saved as the run's log, and the adapter pulls the last reply out of it. With `--json`, every run returns the same shape:

```json
{"run_id": "…", "agent": "…", "harness": "…", "session_id": "…", "text": "…", "exit_code": 0}
```

## Shared state

- `~/agents/USER.md`: the one shared description of Alejandro.
- `~/.config/agents/registry.toml`: name → path of each registered agent.
- `~/.local/state/agents/runs.jsonl`: run history.
- `~/.local/state/agents/logs/<name>/<run_id>.jsonl`: the harness's event stream for each headless run.
- `~/.local/state/agents/logs/<name>/<job>.{out,err}.log`: launchd output of each job.

## Stack

Python, installed with `uv tool install`.

## Out of scope for v1

- Agents messaging each other. That belongs to a higher layer: the Slack gateway (#3).
- Memory backends. Memory stays as files in git.
- Evals (#2).
- Ephemeral agents (#1).

## Build order

1. ~~CLI with the Tau adapter: `chat`, `run`, `runs`, `resume`, `ls`. Register content-bot and retire its zsh function.~~ Done.
2. ~~Jobs: `schedule` and `jobs`. Move content-bot's dream job here.~~ Done.
3. `agents new impact-bot`, the first agent created by the CLI.
4. pi and Claude Code adapters. Check one headless dream on each.
