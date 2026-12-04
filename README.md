# agents

**Run your own team of AI agents from the terminal.** Chat with them, hand them tasks, pick up old conversations, and put them on a schedule.

```console
$ agents chat content-bot                       # talk to an agent
$ agents run content-bot -p "suggest 3 posts"   # give it a task and get the answer
$ agents resume last -p "make the second one shorter"
$ agents jobs                                   # see what runs on a schedule
AGENT        JOB    SCHEDULE     NEXT              LAST RUN  EXIT  STATE
content-bot  dream  daily 07:00  Sat 05 Dec 07:00  -         -     scheduled
```

📖 **Documentation:** [`docs/`](docs/index.md), also published at <https://alejandro-ao.github.io/agents/> once GitHub Pages is on.

## Why

Coding agents like Tau, pi and Claude Code are good at following instructions, but every launch starts from scratch. `agents` turns one of them into a **specialist that remembers its job**:

- **An agent is just a folder.** Its mission, memory and skills are plain Markdown files in git. You can read them, edit them, and undo any change.
- **One home for all of them.** `~/.custom-agents` is a single git repository with every agent, a shared `USER.md` about you, and shared skills.
- **One command per action.** `chat`, `run`, `resume` and `schedule` work the same way for every agent.
- **Nothing is lost.** Every run is recorded, so you can reopen any conversation later, including ones started by a scheduled job.
- **Not tied to one tool.** It works with Tau today; pi and Claude Code come next.

It's deliberately small: no framework, no database, no extra dependencies. It only launches harnesses with the right files and keeps track of what ran.

## Quick start

You need macOS, [uv](https://docs.astral.sh/uv/) and [Tau](https://github.com/huggingface/tau) set up with a model provider.

```bash
# 1. Install the CLI
git clone git@github.com:alejandro-ao/agents.git ~/repos/alejandro-ao/agents
uv tool install --editable ~/repos/alejandro-ao/agents

# 2. Create an agent (also creates ~/.custom-agents on first use)
agents new reading-buddy

# 3. Talk to it: with no mission yet, it asks what it's for
agents chat reading-buddy
```

Already have an agent folder somewhere? `agents add <folder>` registers it. The [getting started guide](docs/getting-started.md) walks through everything in about ten minutes.

## How it fits together

| Piece | What it is |
| --- | --- |
| **Agents home** | `~/.custom-agents`: one git repo with `agents/`, a shared `USER.md`, shared skills and `config.toml`. |
| **Agent** | A folder with identity files (`AGENTS.md`, `MISSION.md`, `MEMORY.md`, `USER.md`, skills) and an `agent.toml`. |
| **`agent.toml`** | Tells the CLI which harness and model to use, which files to load, and which jobs to schedule. |
| **Harness** | The coding agent that does the work: Tau today. |
| **Run** | One conversation with an agent. Every run gets an id, and `agents resume <id>` reopens it. |
| **Job** | A prompt on a schedule, like "dream every day at 07:00". launchd starts it, even if no terminal is open. |

## Commands

| Command | What it does |
| --- | --- |
| `agents new <name>` | Create an agent in the home, with a daily dream. |
| `agents add <folder>` | Register an agent kept outside the home. |
| `agents remove <name>` | Forget an outside agent (the folder is untouched). |
| `agents ls` | List your agents. |
| `agents chat <name>` | Open an interactive conversation. |
| `agents run <name> -p "task"` | Run a task headless and print the answer. |
| `agents runs [name]` | List recent runs. |
| `agents resume <run \| last>` | Continue a run's conversation. |
| `agents jobs` | List scheduled jobs and how they last went. |
| `agents schedule` | Install or update scheduled jobs from the manifests. |

Every command has `--help`. Anything after `--` goes straight to the harness, for example `agents chat content-bot -- -t high`. See the [command reference](docs/reference/cli.md) for every option.

## Status

| Step | |
| --- | --- |
| 1. Chat, run, resume, list runs (Tau) | ✅ Done |
| 2. Scheduled jobs | ✅ Done |
| 3. Agents home and `agents new` | ✅ Done |
| 4. pi and Claude Code support | Planned |

Later: [ephemeral agents](https://github.com/alejandro-ao/agents/issues/1), [evals](https://github.com/alejandro-ao/agents/issues/2), and a [Slack gateway](https://github.com/alejandro-ao/agents/issues/3) where agents talk in threads. See the [roadmap](docs/roadmap.md).

## Development

```bash
uv sync                                   # install dev dependencies
uv run ruff check . && uv run pytest      # checks
uv run --group docs zensical serve        # preview the docs at http://localhost:8000
```

Contributor notes are in [`AGENTS.md`](AGENTS.md).
