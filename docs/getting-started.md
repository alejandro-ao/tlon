# Getting started

This guide takes you from nothing to a working agent that you can chat with, give tasks to, and run on a schedule. It takes about ten minutes.

## What you need

- **macOS.** Scheduled jobs use launchd, the macOS service manager. Everything else works on any Unix, but only macOS is tested.
- **[uv](https://docs.astral.sh/uv/)**, the Python package manager. Check with `uv --version`.
- **[Tau](https://github.com/huggingface/tau)**, set up with at least one model provider. Check that `tau -p "say hi"` answers.
- **git.**

## 1. Install the CLI

```bash
git clone git@github.com:alejandro-ao/agents.git ~/repos/alejandro-ao/agents
uv tool install --editable ~/repos/alejandro-ao/agents
agents --help
```

`--editable` means the installed command always runs the code in that folder, so a `git pull` is all it takes to update.

!!! tip "Command not found?"
    uv puts tools in `~/.local/bin`. If `agents` isn't found, run `uv tool update-shell` and open a new terminal.

## 2. Create an agent

```bash
agents new reading-buddy
```

```console
agents: created your agents home at /Users/you/.custom-agents
created reading-buddy in /Users/you/.custom-agents/agents/reading-buddy (committed to /Users/you/.custom-agents)
add: reading-buddy dream (daily 07:00)

next: `agents chat reading-buddy`; it will ask what it's for
```

The first command also creates your **agents home**, `~/.custom-agents`: one git repository that holds all your agents, your shared `USER.md`, shared skills and a `config.toml`. See [the agents home](concepts.md#the-agents-home).

The new folder already has everything an agent needs:

| File | What it's for |
| --- | --- |
| `AGENTS.md` | How to behave: keep files up to date, commit its own changes. Tau reads it automatically. |
| `MISSION.md` | What the agent is for. Empty for now; the agent fills it in. |
| `MEMORY.md` | Lessons it learns while working. |
| `USER.md` | About you. A link to the shared file, so every agent knows you. |
| `.agents/skills/dreaming` | The skill for its daily clean-up, "dreaming". |
| `agent.toml` | Harness, model, files to load, and a daily `dream` job. |

Already know what it's for? Pass `--mission "Keep my reading list in READING.md…"`, or `--edit` to write `MISSION.md` in your editor. To keep an agent somewhere else, use `--path ~/repos/reading-buddy`. Don't want a daily dream? Add `--no-dream`. Every option is in the [command reference](reference/cli.md#agents-new-name).

## 3. Let it interview you

```bash
agents chat reading-buddy
```

Say hi. Since `MISSION.md` is still empty, the agent asks what it's for and a little about you, then writes its mission (and your `USER.md`, if that's empty too) and commits.

## 4. Chat with it

`agents chat` opens Tau's normal interactive screen, already inside the agent's folder and with `MISSION.md`, `USER.md` and `MEMORY.md` loaded. Give it a link, ask for a suggestion, then quit Tau as usual. On exit, the CLI tells you how to continue:

```console
reading-buddy: continue with `agents resume 1f3c9a2b`
```

## 5. Give it a task without opening Tau

`agents run` sends one task, waits, and prints the agent's final answer. It's handy for quick questions and for scripts.

```bash
agents run reading-buddy -p "What are the two shortest items on my list?"
```

The full transcript of the run is saved, and its path is shown when the run starts.

## 6. Pick up where you left off

Every chat and run is recorded:

```bash
agents runs reading-buddy
```

```console
RUN       AGENT          KIND  HARNESS  STARTED           EXIT
1f3c9a2b  reading-buddy  chat  tau      2026-12-04 15:02  0
7d0e4b11  reading-buddy  run   tau      2026-12-04 15:05  0
```

Continue any of them, with the full conversation history:

```bash
agents resume 7d0e4b11                      # reopen it in Tau
agents resume last -p "Now the longest one"  # or follow up without opening Tau
```

## 7. Put it on a schedule

Your agent already dreams every day; `agents new` scheduled it. Add your own **job** to `agent.toml`: a schedule and a prompt.

```toml
[jobs.morning]
schedule = "weekdays 08:30"
prompt = "Pick one item from READING.md for today and say why, in two sentences."
```

Then tell macOS about it and check:

```bash
agents schedule
agents jobs
```

```console
AGENT          JOB      SCHEDULE        NEXT              LAST RUN  EXIT  STATE
reading-buddy  dream    daily 07:00     Sat 05 Dec 07:00  -         -     scheduled
reading-buddy  morning  weekdays 08:30  Mon 07 Dec 08:30  -         -     scheduled
```

The job now runs at 08:30 on weekdays, even with no terminal open. Each job run is a normal run, so `agents runs` and `agents resume` work on it too. To try it right away instead of waiting:

```bash
launchctl kickstart gui/$(id -u)/com.alejandro.agents.reading-buddy.morning
```

Read more in [Scheduled jobs](guides/jobs.md).

## 8. Clean up (optional)

```bash
rm -rf ~/.custom-agents/agents/reading-buddy   # delete the agent
agents schedule                               # removes its scheduled jobs
```

Then commit the deletion in `~/.custom-agents`. For an agent made with `--path`, `agents remove reading-buddy` forgets it and leaves the folder alone.

## Next steps

- Learn the [concepts](concepts.md) behind agents, runs and jobs.
- Keep the [everyday recipes](guides/everyday.md) handy.
- Already have an agent folder? Register it with `agents add <folder>`.
