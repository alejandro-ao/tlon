# How the pieces fit

You'll meet four names in these docs: the **tlon CLI**, **`tlon serve`**, **tlon-app** and the **harness**. This page explains what each one does and when it runs. You don't need to know any of them yet.

![You reach your agents in two ways: the tlon CLI in a terminal, or tlon-app, a desktop app that talks to tlon serve. The system's scheduler also starts the CLI, for jobs. The CLI and tlon serve each start a harness: Tau, pi or Claude Code. The harness talks to an AI model, and reads and changes the agent's folder.](assets/how-it-fits.svg)

## The pieces

| Piece | What it is | When it runs |
| --- | --- | --- |
| **Agent** | A folder of text files: its job, its memory, its skills. It isn't a program. | Never; it's read by the harness |
| **Harness** | The program that does the work: it sends your request to an AI model, runs commands and edits files. You install one yourself: [Tau](https://github.com/huggingface/tau), [pi](https://pi.dev) or [Claude Code](https://claude.com/claude-code). | While an agent works |
| **tlon CLI** | The `tlon` command. It starts the harness with the right agent's files, and records what ran. | While your command runs |
| **`tlon serve`** | The same program, kept running, so that apps can use your agents. | While an app needs it, or always on a server |
| **tlon-app** | A desktop app: your agents, their conversations and jobs in one window. It isn't public yet. | When you open it |

The harness is the worker, the agent is what the worker reads to know its job, and tlon is what brings them together. tlon never talks to an AI model itself.

## Which ones do I need?

| You want to | You need |
| --- | --- |
| Chat and run tasks in a terminal | The CLI and a harness |
| Run jobs on a schedule | The same. The system's own scheduler starts them, so nothing of tlon's has to stay open. |
| Use agents from a desktop app, or from your own program | Those, and `tlon serve` |
| Keep agents working while your computer is off | tlon and a harness [on a server](guides/server.md) |

If you're starting out, you need only the first row. Everything in [Getting started](getting-started.md) works without `tlon serve` or an app.

## What happens when…

**…you type `tlon chat reading-buddy`.** The CLI reads the agent's `agent.toml`, starts the harness in the agent's folder and steps aside. The screen you type in is the harness's own. When you quit, the CLI notes which conversation it was, so `tlon resume` can reopen it.

**…a job is due at 07:00.** launchd (macOS) or systemd (Linux) runs the CLI, which starts the harness with the job's prompt. No terminal or app has to be open.

**…you send a message in tlon-app.** The app passes it to `tlon serve`, which keeps a harness running for that conversation and sends the reply back as it's written. This works with Tau and Claude Code agents, not pi yet.

**…your agents are on a server.** The same pieces run there, and tlon-app reaches that machine's `tlon serve` through SSH. See [Run on a server](guides/server.md).

## Everything is in the same files

The CLI and `tlon serve` don't keep separate copies. Both read the same agents and the same history from `~/.tlon`, so a task you ran in the terminal shows up in the app, and you can continue a conversation from the app with `tlon resume`.

It also means that no piece holds your data hostage. Without tlon-app you still have the CLI, and without tlon you still have folders of Markdown files in git.

## Is it safe to leave `tlon serve` running?

It answers only programs on the same machine (`127.0.0.1`) that have its secret token, which it writes to a file only you can read. Other computers on your network can't reach it. The details are in the [API reference](reference/api.md#access).

That changes only if you turn on [remote access](guides/remote.md) to use your phone. Then it also listens on the network, encrypted, and answers only the phones you paired. [Through Tailscale](guides/remote.md#through-tailscale), it needn't listen on the network even then.

## Next steps

- [Getting started](getting-started.md): make your first agent.
- [Concepts](concepts.md): agents, runs, sessions and jobs in more depth.
- [Architecture](architecture.md): how the code does all this, for contributors.
