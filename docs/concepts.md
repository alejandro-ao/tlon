# Concepts

Nine ideas explain everything tlon does. To see how its programs work together first, read [How the pieces fit](how-it-fits.md).

## Agent

An **agent** is a folder, usually a git repository, that holds a specialist's identity. A typical agent looks like this:

```text
content-bot/
├── agent.toml          ← read by the CLI
├── AGENTS.md           ← how the agent operates (read by the harness automatically)
├── MISSION.md          ← what it's for: goals and standing rules
├── MEMORY.md           ← what it has learned, with dates and evidence
├── USER.md             ← who you are and what you like
├── .agents/skills/     ← step-by-step procedures, e.g. dreaming
├── apps/               ← code of the apps it made for you, if any
├── data/               ← its databases, if any (not in git)
└── outputs/            ← plots, exports and one-off pages (not in git)
```

Only `agent.toml` is required by the CLI. The Markdown files are a convention that works well:

| File | Holds | Changes |
| --- | --- | --- |
| `AGENTS.md` | Operating rules, git workflow, local setup | Rarely |
| `MISSION.md` | Goals, standing workflow rules | When the job evolves |
| `USER.md` | Your preferences and background | When the agent learns about you |
| `MEMORY.md` | Verified lessons and results | Often |
| Skills | Procedures for specific tasks | When a procedure improves |

Agents are meant to **edit their own files** and commit every change. Git is both their backup and the undo button (for databases and made files, there's [`tlon backup`](guides/backups.md)): `git log` shows what an agent learned and when, and `git revert` takes it back.

`tlon new` (or **New agent** in tlon-app, through [`POST /agents`](reference/api.md#create-an-agent)) creates all of these from a template. If you don't give a mission, `MISSION.md` starts empty and the agent interviews you the first time you chat with it.

## The tlon home

The **tlon home** is the folder where your agents live: `~/.tlon` by default, or wherever `TLON_HOME` points. The CLI creates it the first time it runs.

```text
~/.tlon/
├── config.toml          ← default harness and model; agents kept elsewhere
├── USER.md              ← about you, shared by every agent
├── shared/skills/       ← skills every agent can use, e.g. dreaming
├── agents/
│   ├── reading-buddy/   ← found automatically, no registering
│   └── content-bot/
├── runs.jsonl, logs/    ← run history (not in git)
└── .git
```

The whole home is **one git repository**. Each agent commits only its own folder, with its name as the message prefix (`reading-buddy: add two links`), so `git log -- agents/reading-buddy` is that agent's history. `USER.md` and the dreaming skill are symlinks into the shared files, so a change to them reaches every agent.

**Back it up** by giving the home a private remote, for example `gh repo create <you>/tlon-home --private --source ~/.tlon --push`. Once the home tracks a remote, agents push after every commit, and so does `tlon` after its own (`new`, `remove`, `add`). If someone else pushed first, `tlon` rebases once and retries; if the push still fails, it warns and keeps the commit.

**Bring in an existing agent** with its history: `tlon remove <name>` if it was registered, then `git -C ~/.tlon subtree add --prefix=agents/<name> <its repo> main`, then `tlon schedule`. Update its git rules to commit only its own folder.

Daily dreams are **staggered** (07:00, 07:15, 07:30, …) so two agents never commit to the shared repository at the same moment.

**Agents can also live elsewhere.** `tlon new --path <folder>` creates one in its own git repository, and `tlon add <folder>` registers an existing one. Both are listed in `config.toml`. Since a symlink can't point into another repository and stay meaningful in git, such an agent gets its own **copy** of the dreaming skill; it won't see later changes to the shared one. Its `USER.md` still links to the shared file.

## `agent.toml`

The **manifest** is the one file the CLI reads. It names the agent and says how to launch it:

```toml
name = "content-bot"
harness = "tau"
context = ["MISSION.md", "USER.md", "MEMORY.md"]

[models]
tau = "openai-codex/gpt-6.2-sol"

[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream: follow the dreaming skill."
```

The CLI checks it every time it's used and stops with a clear message if something is off, such as a missing context file or a typo in a schedule. See the [full reference](reference/agent-toml.md).

## Harness

The **harness** is the coding agent that actually reads files, runs commands and talks to the model: Tau, pi or Claude Code. `tlon` doesn't replace it. It just launches it with the right working folder, model, context files and skills. Pick one with `harness` in `agent.toml`, or `--harness` on `tlon new`, `chat` and `run`.

Each harness loads an agent a little differently:

| | Tau | pi | Claude Code |
| --- | --- | --- | --- |
| `AGENTS.md` | Reads it itself | Reads it itself | Added to the system prompt, unless there's a `CLAUDE.md` |
| Context files | `--append-system-prompt <file>` | `--append-system-prompt <file>` | Their text, in `--append-system-prompt` |
| Workspace guide ([`workspace_prompt`](reference/agent-toml.md)) | One more `--append-system-prompt <file>`, tlon's own `prompts/workspace.md` | Same | Its text, after the context files |
| Leaving ideas ([`ideas`](reference/agent-toml.md)), jobs only | One more `--append-system-prompt <file>`, tlon's own `prompts/ideas.md` | Same | Its text, last |
| Skills | Found in the folder (trusted folders) | `--skill <folder>` | A plugin named after the agent (`<agent>:<skill>`), built in `~/.tlon/.cache/` |
| Permissions | None | None | `--permission-mode bypassPermissions`: full permissions, nothing asks for approval |
| Session id | Picked by tlon for headless runs; found afterwards for chats | Picked by tlon | Picked by tlon |
| Chat from apps | `tau --mode rpc` | Not yet | `claude -p` with stream-json in and out ([Claude Code chats](reference/api.md#claude-code-chats)) |

pi reads its own `APPEND_SYSTEM.md` only when no `--append-system-prompt` is passed, so with the note on, a pi agent never gets it; Tau always reads its own. Claude Code keeps a session's system prompt from its first request (`--system-prompt-snapshot`), so a resumed session doesn't see a change to the note, or to the context files, until it's compacted.

[Skills and context](guides/context.md) shows how to change what an agent reads.

Tau also loads your own files for every agent: `AGENTS.md` and `skills/` in `~/.agents` and `~/.tau`, and `AGENTS.md` in the folders above the agent's, up to its project's root. A chat in the app says which ones it read ([What it reads automatically](reference/api.md#what-it-reads-automatically)).

Claude Code also loads your own Claude setup (your `~/.claude/CLAUDE.md`, plugins and hooks), as it does in any folder.

Claude Code runs on whatever account `claude` is signed into (your subscription, or an API key you set up for it), with the environment tlon has. tlon never reads, stores or passes Claude credentials, and never sets `ANTHROPIC_API_KEY`. In a chat from an app, Claude Code's ask-the-user tool is off (`--disallowedTools AskUserQuestion`), so it never waits for an answer the app can't give; its own subagents (the `Task` tool) show as plain tool calls.

To see exactly what the CLI would launch, add `--dry-run`:

```console
$ tlon chat content-bot --dry-run
tau --cwd /Users/you/repos/content-bot --provider openai-codex --model gpt-6.2-sol --append-system-prompt …/MISSION.md …
```

Anything after `--` is passed to the harness unchanged, so no harness feature is out of reach:

```bash
tlon chat content-bot -- -t high     # Tau's thinking level
```

## Run and session

A **run** is one launch of an agent:

| Kind | Started by | Interface |
| --- | --- | --- |
| `chat` | `tlon chat` | The harness's interactive screen |
| `run` | `tlon run -p` | Headless; prints the final answer |
| `resume` | `tlon resume` | Either, continuing an earlier conversation |
| a job name | launchd (macOS) or systemd (Linux), at the scheduled time | Headless |

Every run gets a **run id** and is added to the run history (`tlon runs`). Each run also remembers its harness **session**, which is the conversation itself. That's what makes this work:

```bash
tlon resume 7d0e4b11     # reopen that conversation in the harness
tlon resume last -p "…"  # or add a message to it headless
```

In the apps, a conversation you wrote in stays **active** until you mark it done. When the agent finishes a reply, it's your turn; reading it changes nothing. Write in a done conversation, from an app or the terminal, and it's active again. Jobs' conversations aren't counted unless you write in them or keep them as active.

A session belongs to the harness that started it, so resuming always uses the same harness.

Headless runs save the harness's complete output (every message and tool call) as a log file, so you can see what an unattended run did.

## Job

A **job** is a prompt on a schedule, defined in `agent.toml`. Every agent made with `tlon new` starts with one: a daily `dream`. `tlon schedule` turns jobs into launchd entries on macOS, or systemd timers on Linux. At the scheduled time, the system runs `tlon run <agent> --job <job> --scheduled`, which is an ordinary headless run of the job's prompt. It shows up in `tlon runs`, and you can resume or retry it.

The jobs in the manifests are the only definition. Change a schedule, run `tlon schedule`, and the scheduler is updated. `tlon jobs` warns when the two are out of sync. `tlon pause` skips a job's scheduled runs without touching the scheduler. A job whose time passed while the machine was off runs once when it's back, for the latest time it missed ([details](guides/jobs.md#when-the-machine-was-off)).

## App

An **app** is something an agent made for you to open from tlon-app: an HTML page in its folder, such as a monthly report, or a small web server, such as a dashboard. The agent declares it in `agent.toml`:

```toml
[apps.dashboard]
title = "Finance dashboard"
server = "uv run apps/dashboard/server.py"
```

`tlon serve` starts a server app only when you open it, on a free port of `127.0.0.1`, and stops it when you've left it alone for 10 minutes or when `tlon serve` exits. See [Apps](guides/apps.md) to make one, and [`[apps.<id>]`](reference/agent-toml.md#appsid) for every key.

## Database

A **database** is an SQLite file in an agent's folder, or a [Postgres server](guides/databases.md#postgres) you connected, for data that grows: transactions, a reading list, results over time. The agent creates it and writes to it. Apps such as tlon-app can browse it and run `SELECT` queries, but never change it.

A file directly in the agent's `data/` folder is found on its own. Declare one kept anywhere else in the folder:

```toml
[data.finance]
path = "outputs/finance/finance.sqlite3"
```

`data/` isn't in git for agents made with `tlon new`, so turn on [backups](guides/backups.md) for what you can't recreate. See [Databases](guides/databases.md).

## Dreaming

**Dreaming** is a job pattern, not a CLI feature. Once a day an agent reviews its own identity files. It removes duplicate rules, rewrites lessons concisely, prunes stale entries and learns from recent results, then makes one commit named `DREAM(<agent>): <summary>`. Because agents edit their own instructions with no approval step, a daily cleanup keeps their context small and consistent. A future [eval step](https://github.com/alejandro-ao/tlon/issues/2) will catch it if a dream makes an agent worse.

## What the CLI deliberately doesn't do

- **No memory backend.** Memory is files in git: easy to read, diff and revert.
- **No agent-to-agent messaging.** That belongs in a layer above, such as the planned [Slack gateway](https://github.com/alejandro-ao/tlon/issues/3), where agents share a thread.
- **No hidden harness features.** It builds a command line; it doesn't wrap or reimplement the harness.
