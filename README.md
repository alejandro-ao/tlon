# tlon

**Run your own team of AI agents from the terminal.** Chat with them, hand them tasks, pick up old conversations, and put them on a schedule.

*Named after Tlön, the world that a secret society of specialists writes into existence one encyclopedia volume at a time, in Borges's "Tlön, Uqbar, Orbis Tertius".*

```console
$ tlon chat content-bot                       # talk to an agent
$ tlon run content-bot -p "suggest 3 posts"   # give it a task and get the answer
$ tlon resume last -p "make the second one shorter"
$ tlon jobs                                   # see what runs on a schedule
AGENT        JOB    SCHEDULE     NEXT              LAST RUN  EXIT  STATE
content-bot  dream  daily 07:00  Sat 05 Dec 07:00  -         -     scheduled
```

📖 **Documentation:** [`docs/`](docs/index.md), also published at <https://alejandro-ao.github.io/tlon/> once GitHub Pages is on.

## Why

Coding agents like Tau, pi and Claude Code are good at following instructions, but every launch starts from scratch. `tlon` turns one of them into a **specialist that remembers its job**:

- **An agent is just a folder.** Its mission, memory and skills are plain Markdown files in git. You can read them, edit them, and undo any change.
- **One home for all of them.** `~/.tlon` is a single git repository with every agent, a shared `USER.md` about you, and shared skills.
- **One command per action.** `chat`, `run`, `resume` and `schedule` work the same way for every agent.
- **Nothing is lost.** Every run is recorded, so you can reopen any conversation later, including ones started by a scheduled job.
- **Not tied to one tool.** The CLI works with Tau, pi and Claude Code; apps can chat with Tau and Claude Code agents.

It's deliberately small: no framework, no database server, no extra dependencies (search keeps a rebuildable SQLite cache). It only launches harnesses with the right files and keeps track of what ran.

## Quick start

You need macOS or Linux, [uv](https://docs.astral.sh/uv/) and at least one harness set up with a model provider: [Tau](https://github.com/huggingface/tau) (the default), [pi](https://pi.dev) or [Claude Code](https://claude.com/claude-code).

```bash
# 1. Install the CLI
git clone https://github.com/alejandro-ao/tlon.git ~/repos/alejandro-ao/tlon
uv tool install --editable ~/repos/alejandro-ao/tlon

# 2. Create an agent (also creates ~/.tlon on first use)
tlon new reading-buddy

# 3. Talk to it: with no mission yet, it asks what it's for
tlon chat reading-buddy
```

Already have an agent folder somewhere? `tlon add <folder>` registers it. The [getting started guide](docs/getting-started.md) walks through everything in about ten minutes.

## How it fits together

| Piece | What it is |
| --- | --- |
| **tlon home** | `~/.tlon`: one git repo with `agents/`, a shared `USER.md`, shared skills and `config.toml`. |
| **Agent** | A folder with identity files (`AGENTS.md`, `MISSION.md`, `MEMORY.md`, `USER.md`, skills) and an `agent.toml`. |
| **`agent.toml`** | Tells the CLI which harness and model to use, which files to load, and which jobs to schedule. |
| **Harness** | The coding agent that does the work: Tau, pi or Claude Code from the CLI; Tau or Claude Code for chats from apps. |
| **Run** | One conversation with an agent. Every run gets an id, and `tlon resume <id>` reopens it. |
| **Job** | A prompt on a schedule, like "dream every day at 07:00". launchd (macOS) or systemd (Linux) starts it, even if no terminal is open. |
| **`tlon serve`** | A local API that desktop apps such as tlon-app use to show and chat with your agents. Optional. |
| **App** | A page or small web server an agent declares in `agent.toml`, opened from tlon-app. `tlon serve` runs a server only while you use it. |
| **Database** | An SQLite file in an agent's folder, or a Postgres database you connected. Apps can browse it, but never change it. |

[How the pieces fit](docs/how-it-fits.md) shows how the CLI, `tlon serve`, tlon-app and the harnesses work together. How the code is organised (modules, run and chat lifecycles, locks, git and safety rules) is in [Architecture](docs/architecture.md).

## Commands

| Command | What it does |
| --- | --- |
| `tlon new <name>` | Create an agent in the home, with a daily dream. |
| `tlon add <folder>` | Register an agent kept outside the home. |
| `tlon remove <name>` | Delete an agent in the home (asks first; history stays in git), or forget an outside one. Drops its jobs. |
| `tlon status [name]` | Each agent's health, last run, next job and problems; one agent in detail. |
| `tlon serve` | Serve the local API that apps such as tlon-app use. |
| `tlon service install` | Keep `tlon serve` running in the background (launchd on macOS, systemd on Linux). |
| `tlon remote on` | Let your paired phone reach your agents over the network. Off by default. |
| `tlon ls` | List your agents. |
| `tlon chat <name>` | Open an interactive conversation. |
| `tlon run <name> -p "task"` | Run a task headless and print the answer. |
| `tlon runs [name]` | List recent runs. |
| `tlon search <query>` | Search your conversations with agents. |
| `tlon resume <run \| last>` | Continue a run's conversation. |
| `tlon retry <run \| last>` | Run a finished run's task again, from the start. |
| `tlon jobs` | List scheduled jobs and how they last went. |
| `tlon pause <name> [job]` | Skip a job's scheduled runs until `tlon unpause`. |
| `tlon unpause <name> [job]` | Run paused jobs on schedule again. |
| `tlon schedule` | Install or update scheduled jobs from the manifests. |
| `tlon backup connect <place>` | Back up agents' databases and files every day, to a private Hugging Face bucket, a folder or your own command. |
| `tlon backup restore <name>` | Bring them back. |

Every command has `--help`. Anything after `--` goes straight to the harness, for example `tlon chat content-bot -- -t high`. See the [command reference](docs/reference/cli.md) for every option.

## Status

| Step | |
| --- | --- |
| 1. Chat, run, resume, list runs (Tau) | ✅ Done |
| 2. Scheduled jobs | ✅ Done |
| 3. tlon home and `tlon new` | ✅ Done |
| 4. pi and Claude Code support | ✅ Done |
| 5. `tlon status` | ✅ Done |
| 6. Local API (`tlon serve`) with conversation threads | ✅ Done |
| 7. Chat from apps over RPC (Tau, then Claude Code) | ✅ Done |
| 8. Search (`tlon search`) and renaming conversations | ✅ Done |
| 9. Linux servers: systemd jobs, `tlon service`, API over SSH | ✅ Done |
| 10. tlon-app, a desktop app on the API (not public yet) | ✅ Works; still growing |
| 11. Agents' own apps and databases | ✅ Done |
| 12. Backups of agents' data (`tlon backup`) | ✅ Done |

Later: [ephemeral agents](https://github.com/alejandro-ao/tlon/issues/1), [evals](https://github.com/alejandro-ao/tlon/issues/2), and a [Slack gateway](https://github.com/alejandro-ao/tlon/issues/3) where agents talk in threads. See the [roadmap](docs/roadmap.md).

## Development

```bash
uv sync                                   # install dev dependencies
uv run ruff check . && uv run pytest      # checks
uv run --group docs zensical serve        # preview the docs at http://localhost:8000
```

Contributor notes are in [`AGENTS.md`](AGENTS.md).
