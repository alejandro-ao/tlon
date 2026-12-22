# tlon

**Run your own team of AI agents from the terminal.** Chat with them, hand them tasks, pick up old conversations, and put them on a schedule.

*Named after Tlön, the world that a secret society of specialists writes into existence one encyclopedia volume at a time, in Borges's "Tlön, Uqbar, Orbis Tertius".*

```console
$ tlon chat content-bot                       # talk to an agent
$ tlon run content-bot -p "suggest 3 posts"   # give it a task and get the answer
$ tlon resume last -p "make the second one shorter"
$ tlon jobs                                   # see what runs on a schedule
```

## The idea in one minute

A coding agent such as Tau, pi or Claude Code can do almost anything you describe, but it starts every session with a blank slate. You end up repeating who you are, what the project is and how you like things done.

`tlon` fixes that by giving each agent **its own folder**, inside one shared tlon home:

- **Its identity lives in plain files.** `MISSION.md` says what the agent is for, `MEMORY.md` holds what it has learned, and `USER.md` describes you. The harness loads them at every start.
- **Everything is in git.** The agent can update its own memory, and every change is a commit you can read or undo.
- **A small `agent.toml`** tells the CLI which harness and model to use, which files to load, and which jobs to run on a schedule.

The CLI does the rest: it launches the harness with the right files, records every run so you can reopen it, and asks the system (launchd on macOS, systemd on Linux) to start scheduled jobs on time.

```mermaid
flowchart LR
    you([You]) -- "tlon chat / run / resume" --> cli[tlon CLI]
    clock([launchd or systemd]) -- "at the scheduled time" --> cli
    cli -- "reads" --> toml[agent.toml]
    cli -- "launches with the agent's files" --> harness[Harness: Tau, pi or Claude Code]
    harness -- "reads and updates" --> folder[(Agent folder in git)]
    cli -- "records every run" --> runs[(Run history)]
```

## Where to go next

<div class="grid cards" markdown>

- **New here?**

    Follow [Getting started](getting-started.md): one command creates a first agent, and it interviews you to learn its job.

- **Want the mental model?**

    [How the pieces fit](how-it-fits.md) shows the CLI, `tlon serve`, tlon-app and the harness in one picture. [Concepts](concepts.md) explains agents, runs, sessions and jobs.

- **Using it day to day?**

    [Everyday use](guides/everyday.md) has short recipes; [Scheduled jobs](guides/jobs.md) covers schedules. [Run on a server](guides/server.md) keeps agents working while your computer is off.

- **Teaching your agent more?**

    [Skills and context](guides/context.md) shows what it reads and how to change it. It can also keep [databases](guides/databases.md) and make [apps](guides/apps.md) for you.

- **Looking something up?**

    See the [command reference](reference/cli.md), the [`agent.toml` reference](reference/agent-toml.md) and [where files live](reference/files.md).

- **Changing tlon itself?**

    [Architecture](architecture.md) maps the modules, lifecycles, locks and safety rules.

</div>

!!! note "Project status"
    Creating agents, chat, headless runs, resume and scheduled jobs work today with **Tau**, **pi** and **Claude Code** on **macOS**, and on **Linux** servers that tlon-app reaches over SSH ([Run on a server](guides/server.md)). See the [roadmap](roadmap.md).
