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

## 2. Create an agent folder

An agent is a folder with a few Markdown files and an `agent.toml`. Let's make one that keeps a reading list.

```bash
mkdir -p ~/agents-demo/reading-buddy
cd ~/agents-demo/reading-buddy
git init
```

Create **`MISSION.md`**, which describes what the agent is for:

```markdown
# Mission

You are my reading buddy. You keep my reading list in `READING.md`:
one line per item, with the title, a link, and why I saved it.

When I give you a link, add it. When I ask what to read, suggest
two items and say why.
```

Create **`AGENTS.md`**, which says how the agent should behave. Tau reads this file automatically when it starts in the folder:

```markdown
You are a self-evolving agent. Your identity is in MISSION.md.
After changing any file, commit it with a short message.
```

Finally, create **`agent.toml`**, the only file the CLI itself reads:

```toml
name = "reading-buddy"
description = "Keeps my reading list"
context = ["MISSION.md"]   # files added to the system prompt at every start
```

That's a complete agent. The [`agent.toml` reference](reference/agent-toml.md) lists every option, including choosing a model.

## 3. Register it

```bash
agents add ~/agents-demo/reading-buddy
agents ls
```

```console
NAME           HARNESS  LAST COMMIT  PATH
reading-buddy  tau      -            /Users/you/agents-demo/reading-buddy
```

Registering just records the name and folder. You can run the commands below from any directory.

## 4. Chat with it

```bash
agents chat reading-buddy
```

This opens Tau's normal interactive screen, already inside the agent's folder and with `MISSION.md` loaded. Give it a link, ask for a suggestion, then quit Tau as usual. On exit, the CLI tells you how to continue:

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

Add a **job** to `agent.toml`: a schedule and a prompt.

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
reading-buddy  morning  weekdays 08:30  Mon 07 Dec 08:30  -         -     scheduled
```

The job now runs at 08:30 on weekdays, even with no terminal open. Each job run is a normal run, so `agents runs` and `agents resume` work on it too. To try it right away instead of waiting:

```bash
launchctl kickstart gui/$(id -u)/com.alejandro.agents.reading-buddy.morning
```

Read more in [Scheduled jobs](guides/jobs.md).

## 8. Clean up (optional)

```bash
agents remove reading-buddy   # unregister; the folder stays
agents schedule               # removes its scheduled job
```

## Next steps

- Learn the [concepts](concepts.md) behind agents, runs and jobs.
- Keep the [everyday recipes](guides/everyday.md) handy.
- Look at a real agent, such as content-bot, for a fuller set of identity files: `MEMORY.md`, `USER.md`, skills, and a daily dream job.
