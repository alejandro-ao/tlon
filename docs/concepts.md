# Concepts

Five ideas explain everything the CLI does.

## Agent

An **agent** is a folder, usually a git repository, that holds a specialist's identity. A typical agent looks like this:

```text
content-bot/
├── agent.toml          ← read by the CLI
├── AGENTS.md           ← how the agent operates (read by the harness automatically)
├── MISSION.md          ← what it's for: goals and standing rules
├── MEMORY.md           ← what it has learned, with dates and evidence
├── USER.md             ← who you are and what you like
└── .agents/skills/     ← step-by-step procedures, e.g. dreaming
```

Only `agent.toml` is required by the CLI. The Markdown files are a convention that works well:

| File | Holds | Changes |
| --- | --- | --- |
| `AGENTS.md` | Operating rules, git workflow, local setup | Rarely |
| `MISSION.md` | Goals, standing workflow rules | When the job evolves |
| `USER.md` | Your preferences and background | When the agent learns about you |
| `MEMORY.md` | Verified lessons and results | Often |
| Skills | Procedures for specific tasks | When a procedure improves |

Agents are meant to **edit their own files** and commit every change. Git is both the backup and the undo button: `git log` shows what an agent learned and when, and `git revert` takes it back.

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

The **harness** is the coding agent that actually reads files, runs commands and talks to the model: Tau today, then pi and Claude Code. `agents` doesn't replace it. It just launches it with the right working folder, model and context files.

To see exactly what the CLI would launch, add `--dry-run`:

```console
$ agents chat content-bot --dry-run
tau --cwd /Users/you/repos/content-bot --provider openai-codex --model gpt-6.2-sol --append-system-prompt …/MISSION.md …
```

Anything after `--` is passed to the harness unchanged, so no harness feature is out of reach:

```bash
agents chat content-bot -- -t high     # Tau's thinking level
```

## Run and session

A **run** is one launch of an agent:

| Kind | Started by | Interface |
| --- | --- | --- |
| `chat` | `agents chat` | The harness's interactive screen |
| `run` | `agents run -p` | Headless; prints the final answer |
| `resume` | `agents resume` | Either, continuing an earlier conversation |
| a job name | launchd, at the scheduled time | Headless |

Every run gets a **run id** and is added to the run history (`agents runs`). Each run also remembers its harness **session**, which is the conversation itself. That's what makes this work:

```bash
agents resume 7d0e4b11     # reopen that conversation in the harness
agents resume last -p "…"  # or add a message to it headless
```

A session belongs to the harness that started it, so resuming always uses the same harness.

Headless runs save the harness's complete output (every message and tool call) as a log file, so you can see what an unattended run did.

## Job

A **job** is a prompt on a schedule, defined in `agent.toml`. `agents schedule` turns jobs into launchd entries. At the scheduled time, macOS runs `agents run <agent> --job <job> -p "<prompt>"`, which is an ordinary headless run. It shows up in `agents runs`, and you can resume it.

The jobs in the manifests are the only definition. Change a schedule, run `agents schedule`, and launchd is updated. `agents jobs` warns when the two are out of sync.

## Dreaming

**Dreaming** is a job pattern, not a CLI feature. Once a day an agent reviews its own identity files. It removes duplicate rules, rewrites lessons concisely, prunes stale entries and learns from recent results, then makes one commit named `DREAM: <summary>`. Because agents edit their own instructions with no approval step, a daily cleanup keeps their context small and consistent. A future [eval step](https://github.com/alejandro-ao/agents/issues/2) will catch it if a dream makes an agent worse.

## What the CLI deliberately doesn't do

- **No memory backend.** Memory is files in git: easy to read, diff and revert.
- **No agent-to-agent messaging.** That belongs in a layer above, such as the planned [Slack gateway](https://github.com/alejandro-ao/agents/issues/3), where agents share a thread.
- **No hidden harness features.** It builds a command line; it doesn't wrap or reimplement the harness.
