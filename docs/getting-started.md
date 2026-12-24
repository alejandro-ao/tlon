# Getting started

This guide takes you from nothing to a working agent that you can chat with, give tasks to, and run on a schedule. It takes about ten minutes.

## What you need

- **macOS or Linux.** Scheduled jobs use launchd on macOS and systemd on Linux. To keep agents on a Linux server and use them from your Mac, see [Run on a server](guides/server.md).
- **[uv](https://docs.astral.sh/uv/)**, the Python package manager. Check with `uv --version`.
- A harness set up with at least one model provider: **[Tau](https://github.com/huggingface/tau)** (the default; check that `tau -p "say hi"` answers), **[pi](https://pi.dev)** or **[Claude Code](https://claude.com/claude-code)**. Use `tlon new <name> --harness pi` or `--harness claude` for the other two.
- **git.**

## 1. Install the CLI

```bash
git clone https://github.com/alejandro-ao/tlon.git ~/repos/alejandro-ao/tlon
uv tool install --editable ~/repos/alejandro-ao/tlon
tlon --help
```

`--editable` means the installed command always runs the code in that folder, so a `git pull` is all it takes to update.

!!! tip "Command not found?"
    uv puts tools in `~/.local/bin`. If `tlon` isn't found, run `uv tool update-shell` and open a new terminal.

## 2. Create an agent

```bash
tlon new reading-buddy
```

```console
tlon: created your tlon home at /Users/you/.tlon
created reading-buddy in /Users/you/.tlon/agents/reading-buddy (committed to /Users/you/.tlon)
dream job: daily 07:00
add: reading-buddy dream (daily 07:00)

next: `tlon chat reading-buddy`; it will ask what it's for
```

The first command also creates your **tlon home**, `~/.tlon`: one git repository that holds all your agents, your shared `USER.md`, shared skills and a `config.toml`. See [the tlon home](concepts.md#the-tlon-home).

The new folder already has everything an agent needs:

| File | What it's for |
| --- | --- |
| `AGENTS.md` | How to behave: keep files up to date, commit its own changes. Every harness loads it. |
| `MISSION.md` | What the agent is for. Empty for now; the agent fills it in. |
| `MEMORY.md` | Lessons it learns while working. |
| `USER.md` | About you. A link to the shared file, so every agent knows you. |
| `.agents/skills/dreaming` | The skill for its daily clean-up, "dreaming". |
| `agent.toml` | Harness, model, files to load, its [look](reference/agent-toml.md#look) in tlon-app, and a daily `dream` job. |
| `.gitignore` | Keeps the agent's databases (`data/`) out of git. |

Already know what it's for? Pass `--mission "Keep my reading list in READING.md…"`, or `--edit` to write `MISSION.md` in your editor. To keep an agent somewhere else, use `--path ~/repos/reading-buddy`. Don't want a daily dream? Add `--no-dream`. Every option is in the [command reference](reference/cli.md#tlon-new-name).

## 3. Let it interview you

```bash
tlon chat reading-buddy
```

Say hi. Since `MISSION.md` is still empty, the agent asks what it's for and a little about you, then writes its mission (and your `USER.md`, if that's empty too) and commits.

## 4. Chat with it

`tlon chat` opens Tau's normal interactive screen, already inside the agent's folder and with `MISSION.md`, `USER.md` and `MEMORY.md` loaded. Give it a link, ask for a suggestion, then quit Tau as usual. On exit, the CLI tells you how to continue:

```console
reading-buddy: continue with `tlon resume 1f3c9a2b`
```

## 5. Give it a task without opening Tau

`tlon run` sends one task, waits, and prints the agent's final answer. It's handy for quick questions and for scripts.

```bash
tlon run reading-buddy -p "What are the two shortest items on my list?"
```

The full transcript of the run is saved, and its path is shown when the run starts.

## 6. Pick up where you left off

Every chat and run is recorded:

```bash
tlon runs reading-buddy
```

```console
RUN       AGENT          KIND  HARNESS  STARTED           EXIT
1f3c9a2b  reading-buddy  chat  tau      2026-12-04 15:02  0
7d0e4b11  reading-buddy  run   tau      2026-12-04 15:05  0
```

Continue any of them, with the full conversation history:

```bash
tlon resume 7d0e4b11                      # reopen it in Tau
tlon resume last -p "Now the longest one"  # or follow up without opening Tau
```

## 7. Put it on a schedule

Your agent already dreams every day; `tlon new` scheduled it. Add your own **job** to `agent.toml`: a schedule and a prompt.

```toml
[jobs.morning]
schedule = "weekdays 08:30"
prompt = "Pick one item from READING.md for today and say why, in two sentences."
```

Then tell the scheduler (launchd or systemd) about it and check:

```bash
tlon schedule
tlon jobs
```

```console
AGENT          JOB      SCHEDULE        NEXT              LAST RUN  EXIT  STATE
reading-buddy  dream    daily 07:00     Sat 05 Dec 07:00  -         -     scheduled
reading-buddy  morning  weekdays 08:30  Mon 07 Dec 08:30  -         -     scheduled
```

The job now runs at 08:30 on weekdays, even with no terminal open. Each job run is a normal run, so `tlon runs` and `tlon resume` work on it too. To try it right away instead of waiting:

```bash
tlon run reading-buddy --job morning
```

To stop it for a while, `tlon pause reading-buddy morning`; `tlon unpause reading-buddy morning` turns it back on.

Read more in [Scheduled jobs](guides/jobs.md).

## 8. Clean up (optional)

```bash
tlon remove reading-buddy
```

It asks before deleting the folder, commits the deletion in `~/.tlon` and removes the agent's scheduled jobs. Its history stays in git, so the printed `git revert` command brings it back. For an agent made with `--path`, `tlon remove` only forgets it and leaves the folder alone.

## Next steps

- Learn the [concepts](concepts.md) behind agents, runs and jobs.
- See [how the pieces fit](how-it-fits.md): the CLI, `tlon serve`, tlon-app and the harness.
- Keep the [everyday recipes](guides/everyday.md) handy.
- Teach your agent more: [skills and context](guides/context.md), [databases](guides/databases.md), [apps](guides/apps.md).
- Already have an agent folder? Register it with `tlon add <folder>`.
