# Architecture

This page is a guided tour of tlon's code, for contributors, and agents, about to change it. It starts with one picture, adds one idea at a time, follows a run and a chat from start to finish, and only then goes into storage, git, locks and safety rules. You don't need to know the code to read it, but you'll know where to look when you're done.

What tlon does for its users is in [Concepts](concepts.md), the guides and the reference pages; this page links to them instead of repeating them. Everything here is from `src/tlon/`. Names like `cli._headless` mean "the function `_headless` in `cli.py`".

## tlon in one picture

**You'll learn:** what tlon is, what it isn't, and the handful of parts everything else hangs off.

![The parts of tlon. You use the tlon CLI in a terminal; tlon-app talks to tlon serve over HTTP and SSE; launchd (macOS) or systemd (Linux) starts the CLI at job time. The CLI and tlon serve start harnesses (Tau, pi, Claude Code), which read and commit agent folders in the tlon home, a git repository at ~/.tlon. Both record runs and logs there.](assets/architecture/overview.svg)

tlon runs AI agents that live as folders of plain files. It's a small Python package that uses only the standard library, with two entry points:

- **The `tlon` CLI** (`cli.main`), which you type in a terminal, and which launchd (macOS) or systemd (Linux) calls for scheduled jobs.
- **The local API** (`server.serve`), started with `tlon serve`. Apps such as tlon-app are clients of this API and never touch the files themselves. `tlon service` keeps it running in the background (a LaunchAgent on macOS, a systemd user service on Linux). For one on a server, the app reaches it through an SSH tunnel.

What tlon **isn't**: it isn't the agent, and it doesn't talk to a model. The work is done by a **harness** (Tau, pi or Claude Code). tlon builds the harness's command line, starts it in the agent's folder, records the run in the tlon home, and reads the harness's own session files back to show conversations. There's no database server: the state is files, mostly in git (search keeps a rebuildable SQLite cache).

A few more arrows than the picture shows: the API starts runs, retries and resumes as tlon CLI processes, and commits the edits you make in the app to the agent's repository. `tlon schedule` writes the scheduler's entries (launchd plists, systemd units) that later call the CLI. `tlon serve` also runs the small web servers agents declare as [apps](#what-happens-when-you-open-an-app).

New to tlon? [How the pieces fit](how-it-fits.md) is the same picture for users.

## The core ideas

**You'll learn:** the six words the rest of the page uses (agent, tlon home, `agent.toml`, harness, run and thread, job), each with a small picture.

[Concepts](concepts.md) explains each of these for users. This section is the short version, with the names the code uses.

### An agent is a folder

![An agent folder, content-bot: agent.toml is read by tlon; AGENTS.md, MISSION.md, MEMORY.md, USER.md and .agents/skills are loaded by the harness.](assets/architecture/agent-folder.svg)

An **agent** is a folder, usually in git. `agent.toml` is the only file tlon itself needs. The Markdown files are the agent's identity: the harness loads them at every start, and the agent edits and commits them as it learns. In code, a loaded `agent.toml` is a `manifest.Agent`, and `Agent.loaded` is the list of files it reads each session: `AGENTS.md` first, then `context`. See [Agent](concepts.md#agent).

### The tlon home

![The tlon home, ~/.tlon: one git repository with USER.md and shared skills, config.toml, and an agents folder holding content-bot and reading-buddy. Next to them, ignored by git: runs.jsonl, logs, paused.json, titles.json, active.json, read.json and .cache. An agent kept elsewhere, in its own repository, is listed in config.toml.](assets/architecture/tlon-home.svg)

The **tlon home** is `~/.tlon`, or wherever `TLON_HOME` points (`paths.home`). It's one git repository: every agent under `agents/` commits only its own folder, with its name as the message prefix. Run history, logs and caches sit next to the agents, but `.gitignore` leaves them out: they're machine-local. An agent can also live in its own repository elsewhere; `config.toml`'s `[agents]` table lists it. `registry` knows both kinds. See [The tlon home](concepts.md#the-tlon-home).

### `agent.toml`

![An agent.toml with name, harness, context, a models table, a dream job, an app and a database, and what each part decides: which harness and model (the command line tlon builds), which files to load (passed to the harness at every start), which jobs run when (tlon schedule tells launchd or systemd), and what apps can open (pages, small servers and databases).](assets/architecture/agent-toml.svg)

`agent.toml` is the agent's settings file. tlon reads it each time it starts a run or a chat (`registry.get`, then `manifest.load`), so an edit takes effect on the next one; a chat already open needs `/reload`, and a changed schedule needs `tlon schedule` again, since launchd or systemd holds it. `tlon new` generates it (`create._manifest`); it isn't a template. See [`agent.toml`](reference/agent-toml.md).

### A harness

![tlon builds a command line, for example tau --cwd ~/.tlon/agents/content-bot --provider openai-codex --model gpt-6.2-sol --append-system-prompt for each context file, and starts the harness process in the agent's folder. The harness exchanges prompts and replies with the model provider, reads, edits and commits the agent's folder, and saves the conversation as a session file such as ~/.tau/sessions/…/<id>.jsonl.](assets/architecture/harness.svg)

A **harness** is the coding agent that does the work: Tau, pi or Claude Code. In `harnesses.py`, each one is an adapter class (`Tau`, `Pi`, `Claude`) behind the `Harness` protocol. An adapter builds command lines (`chat`, `run`, `resume`), parses output (`final_text`, `usage`), and finds and reads the harness's **session files**: the conversation as the harness saved it. All three work from the CLI; Tau and Claude Code can also chat from apps, through Tau's RPC mode (`tau --mode rpc`) and Claude Code's stream-json mode (`claude -p --input-format stream-json`). See [Harness](concepts.md#harness).

### Runs and threads

![A timeline. Thread A is one harness session holding five runs: a scheduled dream job that fails, its automatic retry 30 seconds later, a chat from the app that ends after 30 idle minutes, the same chat reopened, and a tlon resume. tlon retry of run 1 starts run 6 in a new session, thread B, running the job as agent.toml defines it now.](assets/architecture/runs-timeline.svg)

A **run** is one launch of a harness: a `tlon chat`, a `tlon run`, a resume, a scheduled job or a chat from the app. Each run gets a run id and three kinds of lines in `runs.jsonl`: `start`, `note`, `end` (`runs.start`, `note`, `end`). Each run also records its harness **session**, the conversation itself.

A **thread** is every run that shares one session, shown as one conversation. An automatic retry, `tlon resume` and a reopened chat are new runs in the same session, so they join the thread. A chat from the app that never sent a message (`sent: false` on all its runs, `runs.unsent`) isn't a thread yet: `server.agent_threads` and search (`search._sessions`) leave it out. `tlon retry` of a job is different: it runs the job again as defined now, in a new session. See [Run and session](concepts.md#run-and-session).

### Jobs and schedules

![A job's path: agent.toml's [jobs.digest] with schedule "daily 09:00"; tlon schedule writes one scheduler entry per job and loads it, a launchd plist on macOS or a systemd service and timer on Linux; every day at 09:00 the scheduler runs tlon run content-bot --job digest --scheduled, reading the prompt from agent.toml at that moment. If the job isn't due (paused, or already ran), it exits 0 and nothing runs; otherwise it's a headless run, recorded and retried if it fails.](assets/architecture/job.svg)

A **job** is a prompt on a schedule, in `agent.toml`. `schedule` parses strings like `daily 07:00`; `launchd` turns each job into a plist, macOS's format for a scheduled task, and on Linux `systemd` turns it into a user service and timer (`scheduler.backend` picks one). The scheduler then runs the CLI at that time, with or without a terminal open, so jobs don't need `tlon serve` or any other tlon process running. It also starts it when a time may have been missed (launchd at login with `RunAtLoad` and on wake, systemd at boot with `Persistent=true`); `catchup.check` then runs the job only for its latest missed time. See [Job](concepts.md#job) and [Scheduled jobs](guides/jobs.md).

## Follow one thing end to end

**You'll learn:** what each part does, in order, when you run an agent, when a job fires, when you chat from the app, when the app shows a conversation, and when you open an app.

### What happens when you type `tlon run`

`tlon run content-bot -p "…"` is a **headless** run: no screen, the final answer is printed. It goes through `cli.cmd_run`, then `cli._run` (which handles retries) and `cli._headless`.

```mermaid
sequenceDiagram
    participant Y as You
    participant C as tlon CLI
    participant R as runs.jsonl
    participant H as Harness
    participant F as Agent folder
    Y->>C: tlon run content-bot -p "..."
    C->>C: registry.get, harnesses.get, build command
    C->>R: start (pid, prompt, log path)
    C->>H: spawn, cwd = agent folder, session id = run id
    H->>F: read context, do the work, commit
    H-->>C: JSON events, copied to logs/content-bot/RUN.jsonl
    C->>R: end (exit code, usage)
    C-->>Y: final answer
```

Step by step:

1. `registry.get` loads the agent; `harnesses.get` picks the adapter (`--harness` or `agent.toml`).
2. The adapter builds the command with a session id tlon picks: the run id.
3. `harnesses.prepare` makes `outputs/` if needed; `runs.start` appends a `start` line with the pid, the prompt (first 4,000 characters) and the log path.
4. The harness runs with `cwd` set to the agent's folder. Its JSON event stream is copied line by line to `logs/<agent>/<run_id>.jsonl`.
5. `runs.end` records the exit code and `harness.usage`; `harness.final_text` is printed.

One of the agent's jobs has two more steps, unless `ideas = false`: `ideas.prepare` makes `.tlon/` before step 4, and `ideas.collect` takes the ideas the agent left there just before step 5, so an app that looks again when the run ends sees them. Neither can change the run's exit code or output. `tlon run <name> --ideas` (`cli._new_ideas`) is a run apart: only for ideas, in a process group of its own that's stopped after 5 minutes (`_limited`), with why it failed in its `end` line.

`tlon chat` is the same idea, but interactive (`cli._interactive`): you see the harness's own screen. It records a run (start, end, exit code, session) but keeps no log, usage or prompt, and has no retries. Tau can't take a session id interactively (`presets_chat_session = False`), so the CLI diffs `tau sessions` before and after to find the session it made.

A few rules about every run:

- A run with no recorded end counts as `running` while its recorded process is alive, for up to 12 hours (`status.RUNNING_LIMIT`); after that, or once its process is gone, it's `lost`. `runs.start` also records `pid_start`, when that process started (`ps -o lstart=`), and `runs.alive` compares it: a pid reused by another process after a crash or restart reads as gone. Runs recorded without `pid_start` count any process with their pid.
- Exit 127 means the harness isn't on `PATH`: `cli._headless` raises `AgentError` instead of returning, so it's never retried.
- Runs started from the API use the server's Python interpreter (`sys.executable`); launchd runs the `tlon` path that `tlon schedule` found on `PATH` (`launchd.executable`) when it wrote the plist.

### What happens when a job fires at 9am

This is macOS's version. On Linux, `systemd.install` writes a service and a timer instead of a plist, and the rest is the same.

Earlier, `tlon schedule` (`cli.cmd_schedule`) wrote one plist per job with `launchd.install`: `ProgramArguments` is `tlon run <agent> --job <job> --scheduled`, `WorkingDirectory` the agent's folder, `PATH` from `launchd.durable_path`, `RunAtLoad` so it also starts at login, and stdout and stderr appended to `logs/<agent>/<job>.out.log` and `.err.log`. Before loading it, `install` stamped the moment in `.cache/schedules.json` (`catchup.mark`). At 9:00, launchd runs that command, and it's the headless run above with `job`, `trigger` and `scheduled_for` recorded:

```mermaid
sequenceDiagram
    participant L as launchd
    participant C as tlon CLI
    participant R as runs.jsonl
    participant H as Harness
    participant G as Agent's git repo
    L->>C: tlon run content-bot --job digest --scheduled
    C->>C: registry.get loads agent.toml
    C->>C: jobs.is_paused? then exit 0
    C->>C: catchup.check: not due? then exit 0
    C->>C: the job's prompt, as agent.toml says now
    C->>R: start (job digest, trigger schedule, scheduled_for 09:00)
    C->>H: run (cwd = agent folder)
    H->>G: commit "content-bot: ...", as AGENTS.md says
    H-->>C: events, copied to logs/content-bot/RUN.jsonl
    C->>R: end (exit 0, usage)
```

The prompt and retries are read from `agent.toml` when the job runs, so editing them needs no reschedule; changing the schedule does (`jobs.edit` calls `scheduler.reinstall` for you). `--scheduled` makes a paused job exit 0 without running, and so does `catchup.check` for a start that isn't due:

- It takes L, the job's latest time at or before now (`Schedule.previous_run`), from the schedule installed (the stamp's `schedule`), else `agent.toml`'s.
- L before the stamp's `since` (the job was installed, rewritten or unpaused after it; without a stamp, the plist's or timer's modification time): skip. Every `install` that writes stamps first, because loading a `RunAtLoad` plist or restarting a `Persistent` timer can start the job at once.
- A run of the job (any: manual, failed, retry) started at or after L, or L already claimed in the stamp: skip. So four missed days run once, a second start right after a run does nothing, and a failed run gets only its `retries`.
- More than `LATE_AFTER` (5 minutes) past L is late: skipped if the next time is less than `CATCH_UP_GAP` (1 hour) away, else run with `trigger: "catch-up"`.
- Otherwise it claims L in the stamp (under `jobs._locked("schedules")`, so two starts at once run once) and runs.

Each skip prints one line to stderr, so `<job>.err.log` says why; `server._section` treats those lines, and the catch-up's own line, as the end of the run before. The commit is the agent's own, following its `AGENTS.md`; tlon doesn't commit for it. See [What happens at the scheduled time](guides/jobs.md#what-happens-at-the-scheduled-time).

### When a run fails: retries and resumes

Here's a scheduled job whose first attempt fails, end to end:

```mermaid
sequenceDiagram
    participant L as launchd
    participant C as tlon CLI
    participant R as runs.jsonl
    participant H as Harness
    L->>C: tlon run agent --job dream --scheduled
    C->>C: jobs.is_paused? then exit 0
    C->>C: catchup.check: not due? then exit 0
    C->>R: start (run A, session A)
    C->>H: run, session A (cwd = agent folder)
    H-->>C: JSON events, copied to logs/agent/A.jsonl
    C->>R: end (exit 1, usage)
    Note over C: failed and retries left
    C->>R: note A retry_at
    C->>C: sleep 30 s
    C->>R: note A retried_by B
    C->>R: start (run B, session A, mode resume, retry, resumed_from A)
    C->>H: resume session A with RETRY_PROMPT
    H-->>C: events, copied to logs/agent/B.jsonl
    C->>R: end (exit 0)
```

The ways a run can continue or run again:

- **Automatic retry** (`cli._run`): a headless run that exits non-zero, and not 130 (Ctrl-C), is resumed in the same session up to `--retries` times (else the job's `retries`, default 1; none for a run without `--job`), 30 s apart, with `RETRY_PROMPT`. The failed run gets `retry_at` then `retried_by`; the retry has `retry: true` and `resumed_from`. `status.run_summary` shows the failed run as `retrying` while its process waits.
- **`tlon resume`** (`cli._resume`): a new run on the previous run's session; interactive without `-p`, headless with it. Records `resumed_from`.
- **`tlon retry`** (`cli.retry_plan`, `cli.cmd_retry`): follows automatic retries back to the first attempt (`first_attempt`), then reruns a job as `agent.toml` defines it now, sends a failed follow-up again in its session, or reruns a one-off prompt in a new session. Records `retry_of`.
- **From the API**: a task, run now, retry and resume (`server.run_prompt`, `run_job`, `retry_run`, `resume_run`) start the same CLI commands with `server.start_run`: `python -P -m tlon.cli … --run-id <id>` with the server's own interpreter, in its own process group, stderr to `logs/<agent>/<run_id>.err.log`. The server waits up to 15 s for the run's `start` line and answers 202; the run outlives the server. If the run exits before recording its start, or doesn't record it within 15 s (then its process group is killed), the answer is 502.

### What happens when you chat from the app

A chat from the app doesn't go through the CLI. `tlon serve` keeps a harness process open and passes messages to it. In code, a chat is one `Chat`: one long-running harness process (`Tau.rpc`: `tau --mode rpc`; `Claude.rpc`: `claude -p` with stream-json in and out), one run (`mode: "chat"`, `via: "api"`, its pid the server's), and a list of events. `Chat` keeps the process, its threads, the gate, the events and the run; a **driver** (`drivers.py`) speaks the harness's protocol: it encodes requests and recognises their replies, turns output into app events, and does the verbs (start, state, say, abort, models, model and thinking switches, session stats, compact, export). Tau (and later pi) use `PiRpc`, Claude Code `ClaudeStream`; an adapter's `driver` names it, and adapters without one can't chat (pi, for now). The diagram shows Tau; Claude Code's differences are in the bullets.

**RPC** here means the harness reads JSON commands on stdin and writes JSON events on stdout. **SSE** (server-sent events) is how the server streams those events to the app over HTTP.

```mermaid
sequenceDiagram
    participant A as tlon-app
    participant S as tlon serve
    participant C as Chat
    participant T as tau --mode rpc
    A->>S: POST /agents/x/chats {session_id?}
    S->>C: Chats.open
    C->>T: spawn (cwd = agent folder), get_state
    T-->>C: sessionId, model, thinking level
    C->>C: fingerprints.snapshot, runs.start
    S-->>A: 201 chat info
    A->>S: GET /chats/id/events (SSE)
    A->>S: POST /chats/id/messages {text}
    S->>C: say: prompt, or steer while busy
    C->>T: {"type": "prompt"}
    T-->>C: events (stdout reader thread)
    C->>C: copy to log, rpc_events, _track, _emit
    S-->>A: SSE id: seq, data: event
    Note over C,T: first turn over: get_state → sessionName
    C->>C: titles.set_model_title, title event
    Note over C: idle past --idle-limit
    C->>T: close stdin, wait, kill after 10 s
    C->>C: runs.end with usage from the log
```

The life of a chat, part by part:

- **Start**: `server.open_chat` checks the session belongs to the agent, and refuses with 409 `running` (with `run_id`) while a run is working in it: one this server is starting, or a recorded running one from the API, the CLI or launchd (`_no_run_in`), since two harness processes would write one session file. That check and the open are atomic with API run starts: under `_STARTS`, the open marks the session in `_OPENING`, and resume and retry treat that like an open chat. `Chats.open` returns an open chat of that session if there is one, so two windows share it. `Chat.__init__` spawns the process, asks `get_state` (60 s), snapshots fingerprints and records the run, with `sent: false`: the session must be recorded so the app can reopen it (on another model, say) before anything is sent, but lists leave it out. A continued session also gets `resumed_from_session` and starts with the model last picked in it (`chat.chosen_model`).
- **Events**: a reader thread per process copies every stdout line to `logs/<agent>/<chat_id>.jsonl`, matches replies to requests by id (`tlon-<n>`; `driver.reply`: Tau's `response` lines, Claude Code's `control_response`s), and turns the rest into app events with `driver.events` (`partial`, `step`, `tool_start`, `tool_output`, `tool_end`, `queue`, `activity`, `busy`, `error`). Tau's are `harness.rpc_events`; `ClaudeStream` keeps the message being written (its `stream_event` deltas) and the running tool calls, and builds steps with the same `threads` helpers (`claude_assistant`, `claude_user`, `steps`, `tool_call`, `finish`) that read saved sessions, so live steps match the thread. Claude Code says nothing when a turn starts: `ClaudeStream.say` emits `busy: true`, and a `result` emits `busy: false` unless Claude Code has another turn queued. A `control_request` Claude Code sends tlon (a permission, a hook) gets an error reply, so it never waits. `Chat._track` adds tool timing and marks writes to context files; `_emit` numbers events (`seq`) and keeps the last 5,000. `Handler._events` streams them as SSE from `?after=` or `Last-Event-ID`, with a ping every 15 s.
- **Messages**: `Chat.say` sends `prompt`, or `steer` while `busy` (Tau). The chat's first message notes `sent: true` on its run and calls `search.changed()`, so the conversation is listed from then on. Claude Code gets a `user` line either way: idle, it starts a turn; working, it reads it after the running tool calls (`--replay-user-messages` echoes it then, which becomes the user step). Attachments are already saved by the upload route and listed in the text (`threads.attach`); for Claude Code, images also go as image blocks (`drivers._image_blocks`).
- **Subagents**: `subagents.environ` starts every Tau process (chats, `tlon run`, jobs) with `TAU_SUBAGENTS` from the agent's `[subagents]`, else config.toml's default, else on; `TAU_SUBAGENTS_MAX_DEPTH` only when one of them sets it; and `subagents` added to `TAU_ENABLED_EXTENSIONS`, so Tau loads the extension even when the user turned it off in Tau's own settings (the RPC commands below need it loaded). Env vars rather than flags, so an older Tau ignores them. After each start `Chat._read_subagents` asks Tau (`get_subagents`) whether they're on. Tau's `extension_event` records become `subagent` and `subagents_settings` events (`harnesses._subagent_events`); `Chat._track` keeps each subagent's latest summary, and `info()` lists the running ones. While any run, `Chat.working` is true (the reaper leaves the chat alone) and `reload` is refused (a new process would end them). Steer, stop and the mid-chat toggle are Tau RPC commands (`steer_subagent`, `stop_subagent`, `set_subagents`, keyed by `subagentId`); the toggle is kept in `Chat._subagents_chosen` and passed again on reload. `harnesses.pi_usage` adds each `subagent_end`'s spend to the run's usage. Every prompt carries `streamingBehavior: "steer"`: a finished background subagent starts a turn of its own, which `busy` may not show yet. Finished subagents are read from Tau's `<session>.subagents/` folder (`subagents.listing`, `conversation`); search never reads it.
- **Tools**: each driver keeps the agent's tools (`toolbox`, `drivers.tool`) and, for Claude Code, its MCP servers. `driver.read_tools` runs when a process starts (`Chat.__init__`, `_restart`) and after a subagents switch: Tau answers `get_tools` (an older Tau's "Unknown command" leaves `None`); Claude Code answers `mcp_status`, and until this chat's first turn the built-in tools come from the newest `system`/`init` event in the agent's last 20 runs' logs (`drivers._last_init`). Claude Code sends an `init` at the start of every turn; `ClaudeStream._system` takes its tools (grouping `mcp__<server>__<tool>` names by server, `drivers._mcp_name`) and server statuses. A change emits a `tools` event, which `Chat._track` fills with `Chat.tools()`. `Chat.tool_uses` counts calls by tool name: the saved session's at open (`Chat._uses`), then each `tool_start`.
- **Naming**: Tau names a session itself after its first message (its model, no tools), and `get_state` returns that name as `sessionName`. tlon adds no model call; it listens for that name. When `Chat.__init__` finds a session with no turns of yours (`_has_turns`, which skips `control` messages such as `/model` lines and counts tlon's runs when the file is gone), the first `say` starts a naming thread (`_await_name`). Once the turn is over, the thread asks `get_state` every second for up to 10 s, on the chat's own process. `_take_name` keeps the name as the first run's `model_title` (`titles.set_model_title`, which loses to a title you set, even one set meanwhile), calls `search.changed()`, and emits a `title` event. With `auto_title: false` on that message, `titles.decline` notes `auto_title: false` on the first run, and tlon ignores Tau's name from then on.
- **Suggestions**: when a turn ends with no error or Stop, nothing queued and no subagents running (`Chat._turn_over`), `Chat._turn` marks it as one a suggested next message may come for. Tau is asked (`PiRpc.suggest`, `suggest_prompt`) if an event stream is open (`_followers`); Claude Code sends a `prompt_suggestion` by itself. Either way `Chat._suggest` runs in its own thread, since the reader can't wait for a reply, and skips the chat gate, so nothing waits for it. It checks the setting and how full the context is, then keeps the text and emits `suggestion` only if `_turn` is still that turn. `_unsuggest` clears both: on a message, a turn's start, a model switch, `_alone` commands, a restart, or the setting turned off (`suggestions_switched`). `can_suggest` is whether the harness can: Tau's "Unknown command" says no (asked at start only in an empty conversation, where Tau calls no model), and `Claude.suggests` looks for the flag in `claude --help`, once per installed version, since an older one won't start with it. Tau's statistics leave these calls out, so `PiRpc.suggested` adds them up for `/session`, and the run's end keeps them; Claude Code's running cost has them already.
- **Commands**: `/session`, `/compact`, `/thinking`, `/export`, `/reload` (`Tau.commands`, `server.run_command`); Claude Code has `/session`, `/compact` (sent as Claude Code's own `/compact` message, waited for until its `result`) and `/thinking` (its effort levels, `apply_flag_settings`). Those that need the agent idle hold the chat alone (`Chat._alone`, see [the chat gate](#the-chat-gate)). Stop during `/compact` kills the process and starts it again on the same session (`Chat.abort`, `_release`).
- **Model and thinking**: `Chat.set_model` and `set_thinking` hold `_SWITCH` and wrap the RPC call in `_kept(harness.model_settings())`, which puts Tau's `providers.json` back as it was, so the switch stays in this conversation. `set_model` also notes `model_choice` on the run. Claude Code's switches (`set_model`, `apply_flag_settings`) touch only its process; its session doesn't keep the effort level, so `set_thinking` notes `thinking_choice` and `Chat.__init__` sets it again on reopen (`chosen_thinking`). `Chat.levels` keeps the current model's levels for `info()`'s `capabilities`.
- **Reload**: `Chat.reload` reads `agent.toml` again, retires the process (`_retire` bumps the generation, so the old reader only drains to the log), spawns a new one on the same session (log appended), and returns `fingerprints.compare`. `fingerprints` hashes what a harness reads at start (context files, each skill's `SKILL.md`), so a chat can tell what changed since its process started.
- **End**: `DELETE /chats/<id>`, the server stopping (`Chats.close_all`), the process exiting (`closed` event), or the idle reaper (`Chats._reap`, every `min(60, limit/4)` s) when the chat isn't `working` past `--idle-limit`. `Chat.close` ends the process and records `runs.end` with usage read from the log.
- **Continuing**: opening the same `session_id` again is a new `Chat` and a new run on the same session. Threads group runs by session, so it's still one conversation.

See [Chat](reference/api.md#chat) for the routes and events.

### What happens when the app shows a conversation

`GET /threads/<session_id>` (`server.thread`) never asks the harness. It rebuilds the conversation from files:

1. `server._session`: the runs with that `session_id` in `runs.jsonl`, the session file from the first run's adapter (`harness.session_file`, e.g. `~/.tau/sessions/*/<id>.jsonl`), and its messages, parsed once per file version (`_messages_of`, cached by path, mtime and size).
2. `harness.messages`: the current branch of the session tree (`threads.branch`) as plain messages (`threads.pi_messages`, `claude_messages`).
3. `threads.steps` (the older flat list) and `threads.turns`: your message, the agent's work, its reply. A user message mid-work with no new run in between is a steer; `live` (a run still `running`) marks an unfinished last turn `running`.
4. If the sent turns touched files, `changes.files_of` reconstructs them (cached per session and file version) and `changes.annotate` adds line counts and `context`.
5. Title: `titles.custom()`, else `titles.automatic`: the name a chat heard (`model_title`), else the first run's prompt, else the name in Tau's index (`Harness.session_name`, which reads `index.jsonl` beside the session file, cached per file version; for conversations tlon didn't hear named, unless `auto_title` was false), else the session's first message (`titles.opening`; a Claude Code `/model` or `/compact` line tlon had it run is marked `control` by `threads.claude_messages` and skipped). `title_source` says which (`custom`, `model`, `prompt`, `message`, `job`).

The list, `GET /agents/<name>/threads` (`server.agent_threads`), parses no conversation. Its `state` comes from `active.view`: a chat this server holds says whether it's replying (`Chat.replying`); for any other, `active._Scan` reads the session file from its end, then only what was added, and a run that's still going needs a live process (`runs.alive`). Never use `last_at` or a run's start for it: opening a chat moves both. See [Working, your turn, done](reference/api.md#working-your-turn-done).

Search (`search.sync`) reads the same turns into its index. See [Threads](reference/api.md#threads) and [Files a conversation changed](reference/api.md#files-a-conversation-changed).

### What happens when you open an app

An agent's `[apps.<id>]` are parsed by `apps.parse` (called from `manifest.load`) into `Agent.apps`. A page is only a path: the app fetches it with `/raw`, and `GET …/apps` says whether it exists. A server app is run by `tlon serve` itself, through the `apps.Servers` that `make_server` gives the handler (`Handler.app_servers`), one `apps.Process` per start:

1. `POST …/apps/<id>/start` (`server.agent_apps`, then `Servers.start`): a process already `starting` or `running` is touched and waited for. Otherwise a new `Process` is `launch`ed: a free port (`apps.free_port`), the command `shlex.split` and run without a shell, `cwd` the agent's folder, `start_new_session` (its own process group), environment `apps.environ` (the server's, minus `TLON_SERVE_TOKEN`, plus `PORT`, `HOST`, `TLON_AGENT`), stdout and stderr into one pipe.
2. A reader thread (`Process._read`) copies the pipe to `logs/<agent>/apps/<id>.log` and keeps the last 200 lines. A watcher thread (`_watch`) tries the port every 0.1 s: `running` once it accepts a connection; `failed` if the process exits first; after `READY_TIMEOUT_S` (30 s) it's `failed` and terminated. The request waits for that (`wait_started`).
3. The watcher waits for the process to exit with `os.waitid(…, WNOWAIT)`, which leaves it unreaped, SIGKILLs anything left in its group, and only then reaps it (`reaped`). Every signal to the group (`_signal`) checks `reaped` under `Process.cond`, so a group id can't have been reused by then.
4. Stop (`Process.stop`, `_end`): SIGTERM to the group, SIGKILL after `STOP_GRACE_S` (5 s). The idle reaper (`Servers._reap`, every 150 s) stops a `running` app whose `last_used` (its latest start or touch) is `IDLE_STOP_S` (600 s) old. `serve`'s `finally` calls `Servers.stop_all`, which SIGTERMs every app at once and refuses later starts; `serve` turns SIGHUP into the same exit as SIGTERM, unless it was started ignoring SIGHUP (`nohup`).

Nothing about app servers is written to disk but their logs: a new `tlon serve` starts with none running. See [Apps](reference/api.md#apps).

## How the code is organised

**You'll learn:** which module owns what, and which way the imports go.

![Three layers of modules in src/tlon. Entry points on top: cli, create and __init__ for the command line; server, gateway, remote, apps, databases, connections, postgres, vault, attachments, folders, images, mentions and exports for the API. Features in the middle: chats (chat, drivers, fingerprints, taumodels), runs and threads (runs, status, threads, active, changes, titles, search, agenthome, ideas), jobs and backups (jobs, schedule, catchup, scheduler, launchd, systemd, service, backups, places, restores, recovery), context and git (context, skills, autocontext, home), agents (manifest, look, registry, harnesses, settings, subagents, defaults, scoped, suggestions). Helpers at the bottom: paths, prompts (workspace.md, ideas.md) and templates. Imports mostly point down; features also use each other.](assets/architecture/modules.svg)

A few imports point up, to small modules that only check or open files: `manifest` calls `apps.parse` and `databases.declared`, `chat` uses `exports`, and `changes`, `skills` and `autocontext` use `attachments`. Where two modules need each other, one imports the other inside a function.

One row per module: what it owns, then what it uses from tlon (`manifest` is left out where it's only for the `Agent` type). `tests/test_docs.py` fails if a module has no row here, or isn't in the picture.

| Module | What it owns, and what it uses from tlon |
| --- | --- |
| **Command line** | |
| `cli` | The argparse parser and one `cmd_*` per command; runs harnesses (`_interactive`, `_headless`), automatic retries (`_run`), the "New ideas" run (`_new_ideas`), `_resume` and `retry_plan`. Uses almost everything. |
| `create` | `tlon new` and `POST /agents`: writes an agent from `templates/` (and a `.gitignore` of `data/`), picks a free dream slot (`dream_schedule`) and a look in a free colour (`free_look`), commits; one creation at a time (`jobs._locked("create")`). Uses `home`, `jobs`, `look`, `manifest`, `paths`, `registry`, `schedule`, and `harnesses.NAMES` (imported inside `create`). |
| `__init__` | `AgentError` (a user-facing error, printed without a traceback) and `__version__`. |
| **Server and API** | |
| `server` | The HTTP handler, every route (`route`, `post`, `put`, `patch`), auth and host checks, error mapping (`Handler._answer`, `_send`), path scrubbing (`scrub`, `scrub_push`), starting runs as CLI processes (`start_run`), creating agents (`create_agent`, through `create`, then installing the dream job with the scheduler's `install`), and `serve.json`. Uses most modules. |
| `gateway` | The listener for paired phones, on the network, over TLS: `Gateway` (on and off, following `remote`'s files, every open connection and whose it is, limits on strangers, the `/remote` routes), `Listener` (on every address, or with `local` on 127.0.0.1 for `tailscale serve`; a thread per connection, TLS handshake included) and `Remote`, a mixin over `server.Handler` with the stricter checks, `/pair` and the tunnel to server apps (`pipe`). `server.make_server` makes one, closed; `serve` starts it. Uses `remote`. |
| `remote` | What remote access goes by, in `~/.local/share/tlon/remote/`: `config`, the `certificate` (made with `openssl`) and its `fingerprint`, `Devices` (token hashes) and the one-time code (`Pairing`, in memory only); the `addresses` phones may try and the QR code's text; and `ask`, how the CLI reaches the running `tlon serve`. Uses `paths`. |
| `apps` | An agent's `[apps.<id>]`: parsing (`parse`, from `manifest.load`), describing them for the API (`describe`), and running server apps for `tlon serve` (`Servers`, one `Process` per start: port, process group, readiness, log, idle stop, `stop_all`). Uses `attachments` (page paths), `manifest`, `paths`. |
| `attachments` | Uploads saved under `attachments/<date>/`, and `/raw` reads; every path is checked against the agent's real folder. Uses `threads` (image types). |
| `folders` | `/dir` listings, with the same rules as `/raw`. Uses `attachments`. |
| `images` | `/image`: images from anywhere in your home folder, recognised by their bytes. Uses `attachments`. |
| `exports` | Picks and reserves the `~/Downloads/<title>.html` file for a chat's `/export`. No tlon imports. |
| `mentions` | `/paths`: the files and folders of an agent's folder that match what you type after `@` in a message (`search`), skipping the folders Tau skips and never following a link. No tlon imports. |
| `databases` | An agent's databases for `/data`, read-only. Postgres ones go to `connections` (`_remote`). For SQLite: `[data.*]` checked (`declared`, which `manifest.load` calls), files found in `data/` by their header, and every connection (`_open`: `mode=ro`, `query_only`, no attached databases, the `_authorize` authorizer); tables, pages of rows, one-statement queries (first-word check, row cap, timeout through the progress handler) and backup copies for download. Its own errors (`Error`, with a status) become `HTTPError`s in `server._data`. Uses `attachments` (the `/raw` path rules), `manifest` (`NAME`, `check_title`), `vault.reference`, and `connections` (imported inside `_remote`). |
| `connections` | An agent's Postgres databases: connecting, changing and disconnecting one (`connect`, `update`, `disconnect`: the addresses in `vault`, `[data.<id>]` in `agent.toml` through `settings.edit`), making a login that can only read (`make_reader`), browsing (`tables`, `rows`, `query`, all in `_reading`'s read-only transaction), what the last look found (`_STATES`), and the addresses in the environment of the agent and its apps (`environ`). Uses `postgres`, `vault`, `databases`, `settings`, `jobs` (TOML helpers), `manifest`. |
| `postgres` | A small client for Postgres's wire protocol, since tlon has no dependencies: `Address` (parsing, escaping, never showing its password), `connect` (TLS, SCRAM-SHA-256) and `Session.run` (one statement, values as text). No tlon imports. |
| `vault` | Secrets that belong to one agent (`get`, `put`, `forget`), in the Keychain or a 0600 file, and the `secret:NAME` references to them (`reference`). Uses `recovery` (its `security`), `paths`. |
| **Chats** | |
| `chat` | `Chat` (one harness RPC process, one run, its event list, its slash commands, waiting for the session's name) and `Chats` (every chat the server holds, the idle reaper). Uses `drivers`, `harnesses`, `runs`, `registry`, `context`, `fingerprints`, `exports`, `subagents`, `suggestions`, `titles`, `search`, `active`. |
| `drivers` | How a chat talks to its harness: `PiRpc` (Tau's RPC mode) and `ClaudeStream` (Claude Code's stream-json and control protocol): requests, replies, events and verbs. Uses `harnesses`, `runs`, `threads`. |
| `fingerprints` | Hashes of what a harness reads at start (context files, each skill's `SKILL.md`), so a chat can tell what changed since its process started (`context_changed`, `context_read`, `/reload`). What's read automatically has a snapshot of its own (`auto_snapshot`, for `context_auto`), so it never mixes with the agent's files. Uses `manifest`, `autocontext`. |
| `taumodels` | `GET /tau/models`: asks a short-lived `tau --mode rpc` under a temporary `TAU_HOME`, with a `tau providers` fallback and a five-minute cache. Uses `harnesses`, `chat` (`_model`, `_tidy`). |
| **Runs and threads** | |
| `runs` | `runs.jsonl`, the run history: `start`, `note` and `end` events merged by `history`, which leaves out "New ideas" runs (`mode: "ideas"`) unless asked; `find` by id prefix or `last`; `alive` (pid and `pid_start`). Uses `paths`. |
| `status` | What `tlon status` and the dashboard show: `run_summary` (status `running`, `lost`, `ok`, `failed` or `stopped`, plus `retrying`), health, jobs, git, skills (with `shared_by`), look, `backup`. Uses `backups`, `registry`, `runs`, `home`, `look`, `jobs`, `scheduler`, `harnesses`, `schedule`, `skills`. |
| `threads` | Harness session files as plain messages (`pi_messages`, `claude_messages`), then as `steps` and `turns`; tool call titles and diffs. No tlon imports. |
| `changes` | Files a conversation wrote or edited, reconstructed per turn or per chat (`files_of`, `scope`), what a turn learned, and undoing a turn's change to a context file. Uses `threads`, `context`, `attachments`. |
| `active` | Whether a conversation is `working`, your `turn` or `done` (`view`), from its session file's newest messages, its runs and what you said (`active.json`, `mark`), and whether it's unread (`read.json`, `read`); a reply as one plain line (`plain`). Uses `threads`, `runs`, `harnesses`, `subagents`, `jobs`, `paths`. |
| `titles` | Automatic titles (`automatic`, `source`; Tau's name as `model_title`, `decline`) and the ones you set (`titles.json`). Uses `paths`, `threads`, `runs`, `harnesses`. |
| `search` | The SQLite FTS5 index (`.cache/search.db`) over every recorded session, its sync, query parsing and ranking. Uses `runs`, `threads`, `titles`, `status`, `harnesses`, `registry`, `paths`. |
| `agenthome` | An agent's Home, `/agents/<name>/home`: what it `did` (from the run history), `made` (the files the ends of its newest sessions wrote, scanned by line and cached per file version; its apps) and `learned` (git). Each part goes through `_part`, so one that fails is empty. Adds `ideas.view`. Uses `ideas`, `runs`, `status`, `titles`, `threads`, `harnesses`, `changes`, `context`, `attachments`, `apps`, `registry`. |
| `ideas` | Up to three things you could ask an agent next, for its Home: makes `.tlon/` before a job's run (`prepare`), takes the agent's `.tlon/ideas.json` after it (`collect`: no links, 16 KB at most, plain one-line text), keeps ideas and the used ones (`use`), and works out ready-made ones from facts (`ready`). `view` is what apps get. Uses `harnesses`, `home`, `jobs`, `paths`, `runs`, `status`. |
| **Context and git** | |
| `context` | Context files' reads, history, commits and diffs; and every temp-index commit (`_commit_tree`, `_land`): `save` (and `save_file`, for any one file), `revert`, `undo_change`, and `settings.save` and `jobs.edit` through its helpers. Uses `runs`, `threads`. |
| `skills` | A skill's own files for editors (`/skills/<skill>/dir`, `raw`, `files`), confined to the skill's real folder by `attachments`' rules, linked skills included; saves through `context.save_file` in the repository that holds the file. `owners` and `shared_by`: which agents' skills are the same folder. Uses `attachments`, `folders`, `context`, `registry`. |
| `autocontext` | What an agent reads at start besides its own files: tlon's note and, for Tau, the global files and skills Tau loads by itself (`items`, which follows Tau's own discovery and precedence). Also `/context/auto`: an allowlist of those items and the files in a listed skill's folder; `save` writes only files really in `~/.agents`, through the folder's checked fd, and never runs git. Uses `harnesses`, `skills`, `attachments`, `context`. |
| `home` | Creates the tlon home (`ensure`), tells whether an agent has a mission yet (`has_mission`) and has the CLI's simple git helpers (`git`, `commit`, `push`). Uses `paths`. |
| **Jobs** | |
| `schedule` | Parses `daily 07:00`-style strings, computes `next_run` and `previous_run`, maps to launchd's calendar and systemd's. No tlon imports but `AgentError`. |
| `catchup` | Whether a scheduled start runs now (`check`): only for the job's latest time, once, and not for times before the job was installed or unpaused (`mark`, in `.cache/schedules.json`). Its `Decision` says why not, and gives the run's `trigger` and `scheduled_for`. Uses `paths`, `runs`, `schedule`, and `jobs._locked` and `scheduler.backend` (imported inside, since both import it). |
| `scheduler` | Picks the scheduler backend for this machine (`backend`, `require`): `launchd` on macOS, `systemd` on Linux. Both offer the same functions (`entry`, `install`, `reinstall`, `installed`, `remove`, `state`, `arguments`, `check`, `note`, and `install_backup`, `remove_backup`, `backup_path` for the daily backup). Callers use it instead of checking the platform. Uses `launchd`, `systemd`. |
| `launchd` | The daily backup's and `tlon serve`'s own plists too (`BACKUP_LABEL`, `SERVE_LABEL`: outside `PREFIX`, so never taken for an agent's). Generates and installs plists (`install`, `reinstall`; `RunAtLoad`, and `catchup.mark` before every load), lists them (`installed`) and unloads them (`unload`); `_launchctl` is the one call to `launchctl`. Removal is in `cli.cmd_schedule`, which removes (`remove`) plists whose job is no longer in any manifest. Uses `catchup`, `schedule`, `paths`. |
| `service` | `tlon service`: `tlon serve` as the LaunchAgent `com.alejandro.tlon-serve` on macOS (`_mac_*`; its stdout, which has the token, goes to `/dev/null`) or the systemd user unit `tlon-serve.service` on Linux (`install`, `start`, `stop`, `restart`, `status`, `uninstall`), with the login shell's `PATH` (`login_path`), `KillMode=process` (`AbandonProcessGroup`) so runs outlive it, lingering turned on when allowed, and waiting for its `serve.json`. Uses `systemd`, `launchd`, `paths`. |
| `systemd` | Linux's backend: writes `tlon.<agent>.<job>.service` and `.timer` user units (`service`, `timer`, `install`, with `catchup.mark` before the restart), reads them back (`read`, `same_job`, `arguments`), and checks lingering (`linger`, `note`); `_systemctl` is the one call to `systemctl --user`. Uses `catchup`, `launchd` (`executable`, `durable_path`, `job_log`), `schedule`, `paths`. |
| `jobs` | Pausing (`paused.json`; unpausing stamps with `catchup.mark`) and editing a job's lines in `agent.toml` (`edit`, `rewrite`), committed through `context`'s temp-index path. Uses `catchup`, `context`, `scheduler`, `manifest`, `paths`, `schedule`. |
| **Backups** | |
| `backups` | Copies of what git doesn't keep (databases, `outputs/`, `data/`): `backups.json` (`read`, `_update`), what an agent has (`scan`), a run (`run`, one at a time by `running`; one agent's copy is `_Copy`), pruning (`expired`), connecting (`configure`), and what apps show (`overview`, `agent_state`). Uses `places`, `recovery`, `databases` (`copy_to`), `attachments` (`open_inside`), `catchup`, `scheduler`, `schedule`, `manifest`, `registry`, `runs`, `paths`, and `jobs._locked` (imported inside). |
| `places` | Where copies go, behind one class, `Place`: `Hf` (the `hf` command), `Folder` and `Command`; `Failed` says why one can't be used (`kind`). `Place.remove` deletes only dated names tlon made. No tlon imports but `AgentError`. |
| `restores` | Which copies there are (`copies`), restoring a database (`restore_database`) or the missing files (`restore_files`), and copies opened to look inside (`Looks`). Uses `backups`, `places`, `recovery`, `databases`, `attachments`, `status` (`run_summary`), `runs`, `registry`, `paths`. |
| `recovery` | The recovery key (`ensure`, `get`, `remember`), kept in the Keychain or a 0600 file, and encrypted files (`sealing`, `opening`) made with `openssl` and an HMAC. Uses `paths`. |
| **Agents and settings** | |
| `manifest` | Loads and validates `agent.toml` into an `Agent`; `Agent.loaded` is `AGENTS.md` plus `context`. Uses `schedule`, `look.check`, and `harnesses.NAMES`, `apps.parse` and `databases.declared` (imported inside `load`). |
| `look` | An agent's look, the being apps draw: `check` (`[look]`'s keys and the shape of its values, never a list of them), `generate` (four parts, from the name and description; tlon-app has the same generator, and `tests/fixtures/look-vectors.json` pins both), `shown` (saved parts, `OLD` ones too, over generated ones) and `of_folder` (for an `agent.toml` that may not load). Never writes. No tlon imports but `AgentError`. |
| `registry` | Which agents exist: folders under `agents/` plus the `[agents]` table of `config.toml`; `get`, `add`, `remove`, `delete`. Uses `manifest`, `home`, `paths`, `jobs` (`_locked`, imported inside). |
| `harnesses` | One adapter class per harness (`Tau`, `Pi`, `Claude`) behind the `Harness` protocol: command lines, event parsing, session files and names (`session_name`), RPC events; also `prepare` (makes `outputs/`) and tlon's own instructions (`notes`: `workspace_prompt`, and `IDEAS_PROMPT` for a job). Uses `threads`, `paths`, `subagents`, `suggestions`. |
| `settings` | `GET/PUT /agents/<name>/settings` (title, description, private and look for any agent, the rest for Tau's): rewrites only a few keys of `agent.toml` and commits it. Uses `context` (its private git helpers), `jobs`, `look`, `manifest`, `harnesses`, `paths`, `subagents`. |
| `subagents` | Subagent settings (`environ`, config.toml's default via `set_default`) and reading Tau's saved subagents (`listing`, `conversation`). Uses `defaults`, `manifest`, `threads`, `registry`. |
| `defaults` | `write`: sets one key of config.toml's `[defaults]` for `PUT /settings`, changing only that line, and commits only that file on the temp-index path. Uses `context`, `jobs`, `paths`. |
| `scoped` | The app's short list of Tau models, `scoped_models` in config.toml's `[defaults]`, one for every agent (`for_all`, `set_for_all`). Uses `defaults`, `jobs`, `manifest`, `registry`. |
| `suggestions` | The switch for suggested next messages, `suggestions` in config.toml's `[defaults]` (`enabled`, `set_enabled`), and what counts as one (`plain`). Uses `defaults`, `registry`. |
| **Helpers and data** | |
| `paths` | Every path in the tlon home, from `TLON_HOME`. No tlon imports. |
| `prompts/workspace.md` | The shared guide to agent settings, commands, scheduled jobs, files, apps and data. Passed to the harness like a context file unless `workspace_prompt = false` (`harnesses.workspace_prompt`). Never copied into an agent's folder. |
| `prompts/ideas.md` | The instruction to leave ideas as a job's last step. In the system prompt of jobs' runs and their retries only (`harnesses.notes`), so chats, `tlon run -p` and `tlon resume` start exactly as they would without it, which keeps their prompt cached; also the end of the "New ideas" run's prompt (`ideas.run_prompt`). |
| `templates/` | The files `tlon new` starts an agent from (below). |

About `templates/`: `tlon new` (`create.create`) writes an agent's `AGENTS.md` (with `{{git}}` filled from `git-shared.md` for agents in the home, `git-own.md` for agents in their own repository), `MISSION.md` and `MEMORY.md` from them. The agent's `USER.md` is a symlink to the shared one, and its dreaming skill a symlink to the shared skill (a copy for agents outside the home). `home.ensure` writes `templates/USER.md` to `~/.tlon/USER.md` and `skills/dreaming/SKILL.md` to `shared/skills/dreaming/SKILL.md` if they're missing. `agent.toml` isn't a template: `create._manifest` generates it.

## The deeper parts

**You'll learn:** where every file goes, the two ways tlon commits, what keeps `tlon serve`'s threads and the CLI from stepping on each other, and the rules the code relies on.

### What tlon stores, and where

**Why this exists.** tlon has no database: its state is files. Some of it belongs in git so it travels with your agents (their folders, your profile, the shared skills). Some of it only makes sense on this machine (which runs happened, their logs, caches), so `.gitignore` keeps it out. And some lives outside the home altogether: launchd or systemd entries, and the harnesses' own session files. Knowing which is which tells you where a new file should go.

![The tlon home's files. In git: .gitignore, config.toml, USER.md, shared/skills/dreaming, and agents/content-bot with agent.toml, the Markdown files, .agents/skills and apps; its outputs and attachments ignore themselves, and its data folder of databases is in its .gitignore. Machine-local, in .gitignore: runs.jsonl, paused.json, titles.json, active.json, read.json, backups.json, logs per agent, and .cache with serve.json, search.db, schedules.json, lock files and Claude plugin folders. Outside the home: plists in ~/Library/LaunchAgents or systemd units in ~/.config/systemd/user, harness sessions in ~/.tau/sessions, ~/.pi/agent/sessions and ~/.claude/projects, scratch Tau homes in $TMPDIR, and chat exports in ~/Downloads.](assets/architecture/storage.svg)

[Where files live](reference/files.md) lists the user-visible files. In addition:

| What | Where | Written by |
| --- | --- | --- |
| Run records | `runs.jsonl`: append-only `start`, `note`, `end` lines per `run_id`, merged by `runs.history`. `start` has `pid` and `pid_start`, and a scheduled run's has `trigger` (`schedule` or `catch-up`) and `scheduled_for`. A chat's `pid` is the server's, so a killed server leaves its chats `lost`. A chat's `start` has `sent: false` until a `note` sets it. | `runs.start`, `note`, `end` |
| Chat logs | `logs/<agent>/<chat_id>.jsonl`: the raw RPC stream, appended across reloads. Usage and run details read it like a headless log. | `Chat._read` |
| App logs | `logs/<agent>/apps/<id>.log`: a server app's stdout and stderr, and tlon's own `tlon: ` lines, rewritten at each start | `apps.Process._read`, `_note` |
| Schedule stamps | `.cache/schedules.json`: per agent and job, `since` (installed, rewritten or unpaused), `schedule` (the one installed) and `claimed` (the last time a scheduled start ran for). Losing it is safe: `since` falls back to the plist's or timer's modification time. | `catchup.mark`, `check` |
| Locks | `.cache/paused.lock`, `.cache/edit.lock`, `.cache/config.lock`, `.cache/create.lock`, `.cache/schedules.lock`, `.cache/backups.lock`, `.cache/ideas.lock`, `.cache/active.lock` | `jobs._locked` |
| Backups | `backups.json`, mode 0600: the place, `keep`, each agent's switch and last result. `.cache/backup.lock` is held for a whole run, and `.cache/backups/running.json` says what it's doing (left there by a killed one). `.cache/backups/` also has copies on their way (0700, removed after; a killed process's by the next one), `looks/`, and with your own command, `index/<agent>.json` (what was sent) | `backups._update`, `run`, `workspace`, `restores.Looks` |
| Recovery key | The Keychain (service `tlon-backups`), or `~/.local/share/tlon/recovery-keys.json` (0600) where there's none. Never in the tlon home | `recovery._save` |
| Databases' addresses | The Keychain (service `tlon-secrets`, one item per agent and name), or `~/.local/share/tlon/secrets.json` (0600) where there's none. Never in the tlon home; `agent.toml` has only their names | `vault.put` |
| Remote access | `~/.local/share/tlon/remote/` (0700, files 0600; `remote@<hash>` for a home set with `TLON_HOME`): `config.json`, `cert.pem`, `key.pem`, `devices.json`, `lock`. Never in the tlon home. Pairing codes are only in memory | `remote.save_config`, `certificate`, `Devices` |
| Claude Code plugins | `.cache/claude-plugins/<agent>/`: `.claude-plugin/plugin.json` and a `skills` link to the agent's skills, rewritten every time a Claude command line is built, dry runs included | `Claude._plugin` |
| Search index | `.cache/search.db` (WAL, so also `-wal` and `-shm`); rebuilt when `INDEX_FORMAT` or the tlon version changes, left alone if a newer tlon wrote it | `search.open_index`, `sync` |
| `serve.json` | `.cache/serve.json`, mode 0600; removed on exit only if its `pid` is this server's | `server.serve` |
| Agent registry | No file of its own: `agents/*/agent.toml` plus `[agents]` in `config.toml` (`registry.save_external` rewrites only that table) | `registry` |
| `outputs/` | In the agent's folder, with a `.gitignore` of `*`; made before a session starts if missing, only when `workspace_prompt` is on | `harnesses.prepare`, from `cli._interactive`, `cli._headless` and `Chat._spawn` |
| `.tlon/` | In the agent's folder, with a `.gitignore` of `*`; made before a job's or a "New ideas" run, unless `ideas = false`. The agent writes `ideas.json` there; tlon removes it when the run ends. Never counted as something the agent made or changed (`paths.OWN`) | `ideas.prepare`, `collect`, from `cli._headless` and `_new_ideas` |
| Ideas | `.cache/ideas.json`: per agent, `at` and `items` (the agent's last ideas) and `used` (ids of the last 20 used). Losing it only loses them. Whether a "New ideas" run is going, and why the last failed (`error` on its `end`), come from `runs.jsonl` | `ideas._update` |
| Temporary Tau homes | `$TMPDIR/tlon-tau-*`, removed after each models ask; ones over an hour old (a killed tlon) are swept | `taumodels._scratch_home`, `_sweep` |
| Exports | `~/Downloads/<title>.html`, reserved empty by tlon, written by Tau | `exports.reserve` |

In-memory caches, all keyed by file version or with a TTL: parsed sessions (`server._messages_of`, `_opening_of`), the ends of session files (`active._SCANS`, which reads on from where it stopped), where those files are (`harnesses._FOUND`), Tau's session names (`harnesses._index_titles`), log usage (`status._log_usage`), fingerprints (`fingerprints._digest`), reconstructed files (`changes._CACHE`), Tau's models (`taumodels._CACHE`, 5 minutes), and the last search sync (`search._SYNCED`, 1.5 s).

### Git

**Why this exists.** Git is tlon's backup and undo button, and several writers share one repository: every agent, the CLI, and the app through `tlon serve`, sometimes at the same moment. tlon's own commits (creating, adding and removing agents) are rare and simple, so they use plain `git add` and `git commit`. The app's edits (including job edits) happen while an agent may be working in the same folder, so they use a careful path that never commits a half-written file and never overwrites a commit made meanwhile.

![tlon's two ways to commit. The simple path, for tlon new, add, remove and home setup: git add -A and git commit on the given paths, then home.push, which pushes if there's an upstream and on a reject pulls with rebase once and retries. It uses the repository's own index, retries up to 10 s while another process holds index.lock, only warns when a push fails, and adds no Edited-in trailer. The temp-index path, for the app's saves, reverts, chat undos, settings and job edits, under context.WRITING: 1, ready (on a branch, no rebase or merge, else repo_busy); 2, clean (no uncommitted changes, else uncommitted); 3, build the commit in a temporary index with read-tree, hash-object, update-index, write-tree and commit-tree; 4, land it: wait for index.lock, check the files, update-ref HEAD new old, else repo_moved; 5, only then write the files and reset their index. HEAD moves only if nobody committed meanwhile; pushed only on push true (job edits: unless push false), never pulling; up to 10 s for locks, then 503 busy; every commit has the Edited-in: tlon-app trailer.](assets/architecture/git-paths.svg)

#### How tlon commits

There are two commit paths.

**The simple path** (`home.commit`, then `home.push`): `git add -A -- <paths>` then `git commit -- <paths>`, so only those paths are committed, in the repository's own index. If another process holds `index.lock` (an agent committing), it retries `add` and `commit` for up to 10 s in all (`home.LOCK_WAIT`), never deleting the lock; if git still fails, it returns False and nothing is committed. Callers:

- `create._commit` (`tlon new`, and `POST /agents` from the app): an agent in the home is committed with `home.commit`. One made with `--path` gets `git init` and a commit in its own folder, or nothing if that folder is already inside a repository. `POST /agents` calls `create.create(push=False)` inside `context.WRITING` (so its commit never lands in the middle of a temp-index one in the same server), then pushes with `context._push` (batch mode, timeout) when the request asks, as a save does, rather than with `home.push`.
- `registry.save_external` (`tlon add`, `remove` of an external agent) and `registry.delete` (`remove` of a home agent); both ignore the return value.
- `home.ensure`: only the `.gitignore` top-up uses `home.commit` (return value ignored). The home's first commit is a raw `git add -A` and `git commit`, with no push.

**The temp-index path** (`context._commit_tree` and `context._land`), for saves (a context file, or any file of a skill through `skills.save`, committed in the repository that holds it: the home for shared skills, another repository for a skill linked from one), reverts, chat undos, settings (agent.toml, and config.toml's subagents default from `PUT /settings`) and job edits. A temporary index is a scratch copy of git's staging area (`GIT_INDEX_FILE`), so the commit is built without touching the one the agent uses:

1. `_ready`: HEAD on a branch, no rebase, merge, cherry-pick or revert in progress, else 409 `repo_busy`.
2. `_dirty` and `_loose`: the files have no uncommitted changes (the agent may be writing them), else 409 `uncommitted`.
3. `_commit_tree`: `read-tree HEAD` into a temporary index (`GIT_INDEX_FILE`), `hash-object` and `update-index` the new blobs, `write-tree`, `commit-tree`. The repository's own index isn't touched.
4. `_land`: wait for `index.lock` (`_wait_unlocked`, never deleting it), check nothing changed on disk (`still`), then `update-ref HEAD <new> <old>`, which fails if someone committed meanwhile (409 `repo_moved`). This is a compare-and-swap: HEAD moves only if it still points where it did. Only then are the files written (`_put`) and their index entries reset to the new HEAD.

On this path every git command runs with `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0` and `--literal-pathspecs` (except `check-ignore`), in its own process group, killed after 60 s (`context._run`). The whole request may wait 10 s for locks (`context.Deadline`), then answers 503 `busy`.

#### Pushing

- `home.push` (simple path): always, if the branch tracks a remote. A rejected push is rebased once (`pull --rebase --autostash`) and retried; a failure only warns on stderr, the commit stays. No SSH batch mode, no timeout, no `GIT_TERMINAL_PROMPT=0`.
- `context._push` (temp-index path): only when the request sends `"push": true` (job edits: unless it sends `"push": false`), and only if there's an upstream. No pull; SSH in batch mode; 60 s timeout. It runs after `context.WRITING` is released. `server.scrub_push` strips paths and remote URLs from `push_error`; a failed push is still a 200, with `pushed: false`.

#### Who commits what

| Who | Commits | Message |
| --- | --- | --- |
| Agents | Their own folder, after any change, following their `AGENTS.md` | In the home (`templates/git-shared.md`): `<agent>: <what changed>`. In their own repository (`git-own.md`): a short message |
| Dreams | One commit per dream | `DREAM(<agent>): <summary>` |
| The app, through `tlon serve` | A saved context file (`context.save`) or skill file (`skills.save`, in the repository that holds it); an undone commit (`context.revert`: `<agent>: undo “<subject>” (<short>)` plus a `Reverts: <sha>` trailer); a chat's change undone (`changes.undo`: `<agent>: undo “<label>” from chat` plus `Undo-of: <session>/<turn>/<path>`); settings (`<agent>: settings: <fields>`); a job edit (`jobs.edit`: `<agent>: edit <job> job (<fields>)`, only if `agent.toml` was clean; else written but not committed) | `<agent>: …`, always with an `Edited-in: tlon-app` trailer |
| tlon | The new home; creating (from `tlon new` or the app's `POST /agents`), removing and registering agents; the home's `.gitignore` | `Create tlon home`, `<agent>: create agent`, `<agent>: remove agent`, `config: add <agent>`, `config: remove <agent>`, `Ignore files tlon writes` (no trailer) |

`context._by` sorts commits for the app: `dream` if the subject starts with `DREAM(`, `you` if it has the `Edited-in: tlon-app` trailer, else `agent`. `context.title` drops the agent's own prefix. `context._run_id` links a commit to the agent's run whose time span contains it (best effort).

### `tlon serve` concurrency { #serve-concurrency }

**Why this exists.** `tlon serve` answers many requests at once, holds chats open while the app streams their events, and runs beside the CLI and scheduled jobs, which touch the same files. Without locks, two windows could start two harnesses on one session, a double click could start a run twice, and two writers could corrupt `paused.json` or `agent.toml`. Each lock below guards one such thing.

`server.Server` is a `ThreadingHTTPServer` with daemon threads: one thread per request, and an open SSE stream keeps its thread. A request whose JSON body is refused unread is answered at once, then what the client still sends is read and dropped (`Handler._drain`, up to 64 MB or 5 s), because closing with bytes unread can lose the answer. Other threads: per chat process a stdout reader and a stderr reader; one idle reaper per `Chats`; one `proc.wait` thread per run started from the API; two reader threads per Tau models ask; per server app a reader and a watcher, and one idle reaper per `apps.Servers` once an app has started. For remote access, one thread (`Gateway._tend`) looks every second for changes to `remote`'s files and for connections to end; while it's on, one accepts and each connection has its own. The CLI can run beside the server at any time, so shared files are guarded across processes, not only threads.

![What each lock protects. Across processes (file locks, git, SQLite): git's index.lock guards the repository's index, waited for and never deleted; jobs._locked("edit") guards agent.toml job edits and settings saves via .cache/edit.lock; jobs._locked("config") guards config.toml; jobs._locked("create") creating an agent; jobs._locked("paused") guards paused.json via .cache/paused.lock; jobs._locked("schedules") guards schedules.json; jobs._locked("active") guards active.json; search._LOCK with SQLite guards search.db. Inside one tlon process (thread locks): context.WRITING guards temp-index commits, job edits included; titles._LOCK guards titles.json; settings._SEEN_LOCK the agent.toml texts settings has seen; the changes locks the reconstructed-files caches; Chats._lock the table of open chats; Chats._opening[session] one harness start per session; Chat._gate who is using a chat; Chat._cond events, replies and the process; Chat._write the harness's stdin; chat._SWITCH model and thinking switches; server._STARTS checking, spawning and claiming run-now, retry and resume starts, and opening a chat on a saved session; apps.Servers._lock the table of server apps, and apps.Process.cond one server app's state; taumodels._ONE and _LOCK the models ask and its cache.](assets/architecture/locks.svg)

#### Locks

| Lock | Kind | Guards |
| --- | --- | --- |
| `context.WRITING` | thread lock | Routes that commit through `context`'s temp-index path: `context.save` and `save_file` (so `skills.save` too), `revert`, `undo_change` (chat undo), `settings.save`, `jobs.edit` and `defaults.write`. `autocontext.save` takes it too, though it never commits. Two of those never interleave in this process. `POST /agents` takes it too, around `create.create`, whose simple-path commit would otherwise move HEAD under one of them (they'd answer 409 `repo_moved`). `context._push` runs after it's released. |
| `jobs._locked("paused")` | `flock` on `.cache/paused.lock` | Read-modify-write of `paused.json`, across the server and CLI processes. |
| `jobs._locked("schedules")` | `flock` on `.cache/schedules.lock` | `.cache/schedules.json`: stamps (`catchup.mark`) and a scheduled start's check-and-claim (`catchup.check`), so two starts of one job at once run it once. |
| `jobs._locked("ideas")` | `flock` on `.cache/ideas.lock` | Read-modify-write of `.cache/ideas.json`: runs that end (CLI processes) and used ideas (the server). |
| `jobs._locked("edit")` | `flock` on `.cache/edit.lock` | Rewrites of `agent.toml`: `jobs.edit`, `settings.save` and `settings.edit`, all taking it inside `WRITING`. |
| `jobs._locked("config")` | `flock` on `.cache/config.lock` | Rewrites of `config.toml`: `defaults.write` (inside `WRITING`; it sets `subagents`, `suggestions` and `scoped_models`) and `registry.save_external` (`tlon add`, `remove`, and creating an agent with `--path` or `path`). |
| `jobs._locked("create")` | `flock` on `.cache/create.lock` | Creating an agent (`create.create`, from `tlon new` and `POST /agents`): from checking the name is free to writing its files and registering it, so two creations can't both take one name or the same dream slot. The commit (and `$EDITOR` for `--edit`) run after it's released. |
| `chat._SWITCH` | thread lock | Model and thinking switches, so each `_kept` restores `providers.json` from the state before it, not another switch's. Taken after the chat gate. |
| `taumodels._ONE` | thread lock | One `tau` models ask at a time, for any folder. `taumodels._LOCK` guards the cache and in-flight asks; a second request for the same folder waits on the first's `_Ask.done`. |
| `server._STARTS` | thread lock | Run now, retry and resume (`start_run`): held only to check the targets are free, spawn the CLI and claim the job, session and retried run in `_CLAIMS`. The claims count as busy until the run has recorded its start (up to 15 s, outside the lock), so a double click gets 409 while other jobs, runs and agents start at once. Opening a chat on a saved session takes it too, to check no run is working there and mark the session in `_OPENING` until the chat is open. `run_prompt` doesn't take it. |
| `Chats._lock` | thread lock | The server's chat table. |
| `apps.Servers._lock` | thread lock | The table of server apps and whether the server is stopping, so two starts of one app at once start one process. |
| `apps.Process.cond` | condition | One server app's state, last lines and flags (`exited`, `reaped`, `stopping`); held around every signal to its process group. |
| `Gateway._changing` | reentrant lock | Turning remote access on and off, and starting a pairing code. |
| `Gateway._lock` | thread lock | The open remote connections and whose each is. `admit` checks a token and marks its connection in one hold, so a removal can't miss one in between. |
| `remote._locked` | `flock` on `lock` in remote access's folder | Read-modify-write of its files, across the server and CLI processes. |
| `remote.Pairing._lock` | thread lock | The one pairing code: checked and used up in one hold. |
| `Chats._opening[session]` | thread lock per session | One harness start per session: a second open waits and gets the first's chat. |
| `Chat._gate` | condition | The chat gate: `_holder` (a command holding the chat), `_users` (requests in flight), `_waiting`. |
| `Chat._cond` | condition | Events, replies, the current process and its generation, `closed`. |
| `Chat._write` | thread lock | Writes to the harness's stdin. |
| `jobs._locked("active")` | `flock` on `.cache/active.lock` | Read-modify-write of `active.json`, from any tlon process; `jobs._locked("read")` the same for `read.json`. `active._SCANS_LOCK` (a thread lock) guards what was read of session files. |
| `titles._LOCK` | thread lock | Read-modify-write of `titles.json` (only the server writes it). |
| `settings._SEEN_LOCK` | thread lock | The `agent.toml` texts kept by hash, to tell what changed since a `base`. |
| `connections._SAVING` | thread lock | Connecting, changing or disconnecting a database: its addresses and its lines in `agent.toml` change together. Taken before `WRITING`. `connections._STATES_LOCK` guards what the last look at each found; never held while asking a server. |
| `search._LOCK` | reentrant lock | One indexer per process. Across processes, SQLite does it: WAL, `BEGIN IMMEDIATE`, 30 s busy timeout. |
| `changes._CACHE_LOCK`, `changes.File.lock`, `changes.GitView.lock` | locks | The reconstructed-files cache, each file's lazily computed states, and one request's git answers. |

Across processes, git does the guarding: temp-index commits move the branch with a compare-and-swap and wait for another process's `index.lock` instead of failing; the simple path retries for up to 10 s (see [Git](#git)).

#### The chat gate

Ordinary requests (messages, `/session`, models, abort) go through `Chat._shared`: they run side by side. A command that needs the agent idle (`/compact`, `/thinking <level>`, `/export`, `/reload`) goes through `Chat._alone`: it lets waiting requests in first, takes `_holder`, waits for requests in flight, then checks the agent is idle (`_wait_idle`: `busy` false and `get_state` not streaming, retried for about a second). While a command holds the chat, other requests wait up to 30 s; during `/compact` they fail at once, since Tau answers nothing while it compacts.

#### 409 `busy` and other conflicts

- **Chats**: `chat.Busy` becomes 409 `reason: "busy"`, with `command` naming the holder when a command holds the chat. Raised by `_alone` (another command holds the chat, or the agent is replying) and by `_shared` (the wait timed out, or `/compact` holds it).
- **Opening a chat** on a saved session: 409 `reason: "running"`, with `run_id`, while a run is starting or working in it (`_no_run_in`).
- **Actions** (`server`): run a job now is 409 while that job has a run starting or running (`_job_free`); retry is 409 while the run is running, already being retried, or its job or session is busy; resume (and retrying a follow-up) is 409 while a chat in this server has the session open or is opening it, or a run is starting or working in it (`_session_free`). These 409s have no `reason`.
- **Chat commands** also answer 409 with `reason` `aborted` (Stop ended `/compact`), `no_downloads`, `no_access` or `taken` (`/export`).
- **Git writes** (`context`, and job edits through it): 409 with a `reason` (`changed`, `uncommitted`, `symlink`, `repo_busy`, `repo_moved`, `already_undone`, `overlap`, `conflict`); 503 `busy` when another process holds `index.lock` past the 10 s budget.
- **Chat undo** (`changes.undo`) adds `running`, `rewritten`, `changed_outside` and `would_delete`.

The full tables are in the API reference: [chat commands](reference/api.md#chat-commands), [errors of a conversation's files](reference/api.md#errors) and [saving a file](reference/api.md#save-a-file).

#### The idle reaper

`Chats._reap` drops chats that are `closed` (even with `--idle-limit 0`), and closes those not `working` (not replying, no command holding them) for longer than `--idle-limit` (default 30 minutes; 0 turns that off). `Chat.activity` is bumped by messages, model switches, abort, commands that hold the chat and every event; `/session`, listing models and listing thinking levels don't bump it. Closing records the run's end; opening the conversation again continues it.

### Safety rules the code relies on

**Why this exists.** Agents edit their own instructions, run unattended, and some have full permissions on your machine; the API serves files from your home folder. These rules are what keep that safe. Changing code near them means keeping them true, or updating this list on purpose.

- **After creation, context files and `CLAUDE.md` are only written by explicit edits.** Creation writes them: `tlon new` and `POST /agents` write `AGENTS.md`, `MISSION.md` and `MEMORY.md` (`create.create`), and `home.ensure` writes the shared `USER.md` and dreaming skill if they're missing. After that, tlon's only writers are app requests: `context.save` and `skills.save` (one file each), `autocontext.save` (one global file in `~/.agents`, without a commit; never `~/.tau`), `context.revert` (undoes a commit's changes to any file in the agent's folder, `Scope.own()`, or only to the `paths` given), and `context.undo_change` (through `changes.undo`). Loading an agent never writes to it: the Claude adapter puts `AGENTS.md` and the context files in `--append-system-prompt` (`Claude._context`) instead of writing a `CLAUDE.md`, and the workspace note is passed from tlon's own `prompts/` (`harnesses.workspace_prompt`). What tlon does create in an agent's folder is `outputs/` (`harnesses.prepare`, only with `workspace_prompt` on and none there) and `attachments/` (`attachments._folder`), each with a `.gitignore` of `*` written only if missing.
- **Settings saves commit only `agent.toml`.** `settings.save` rewrites only `title`, `description`, `[models] tau`, `thinking`, `context`, `workspace_prompt`, `private`, `ideas`, `[subagents]` and `[look]` (`settings.rewrite`), checks the result parses to exactly the intended change and loads (`manifest.load(root, text=…)`), and commits a temporary-index commit whose only write is `agent.toml`. It refuses a symlinked `agent.toml`, and a context entry outside the agent's folder unless it's a link inside the folder or was already listed (`settings._check`). Reading settings works for any agent; saving is Tau-only, except `title`, `description`, `private` and `look`. Job edits (`jobs.edit`) likewise commit only `agent.toml`, and check the edited file loads (`manifest.load(text=…)`) before anything is written. `PUT /settings` (`defaults.write`, for `subagents` and `scoped_models`) rewrites one line of config.toml's `[defaults]`, checks the file parses to exactly that change, and commits only config.toml the same way.
- **A look is written only when you make an agent or save one.** `create.create` puts `[look]` in a new `agent.toml`, and `settings.save` changes it when asked (one sent without a `shape`, by an older app, keeps the saved one: `settings._with_shape`). An agent without one is shown with `look.generate`'s, and nothing is written to its folder.
- **The models ask never writes the real `~/.tau`, with one gap.** `taumodels._ask` runs Tau with `TAU_OFFLINE=1` and `TAU_HOME` set to a temporary folder (`_scratch_home`): Tau's files and its `state` folder are copied, `sessions`, `logs` and `cache` start empty, and its other folders (extensions, prompts, themes) are links to the real ones, so a write into those would land in the real `~/.tau`. It only sends `get_state` and `get_available_models`, never `set_model`. Elsewhere `~/.tau` is written: harness processes save their own sessions there by design, and after a model or thinking switch in a chat, `chat._kept` puts `~/.tau/providers.json` back to its earlier bytes (or removes it if it didn't exist).
- **Agents' databases are only read, but for a restore you ask for.** `databases._open` opens each file by a `file:` URI with `mode=ro` (a missing file is a 404, never a new database; a WAL file with no `-wal` beside it adds `immutable=1`, so no `-wal` or `-shm` is made), sets `PRAGMA query_only=ON`, limits attached databases to 0, and installs `_authorize`, which allows only `SELECT`, reads, functions but `load_extension` and a few that touch files, recursive CTEs and a list of reading pragmas; everything else is denied when the statement is prepared. `databases.query` also refuses a statement whose first word isn't `SELECT`, `WITH`, `VALUES`, `EXPLAIN` or `PRAGMA` (`REINDEX`, for one, never reaches the authorizer), and more than one statement. Table and column names in `rows` come from the schema, never from the request; the filter is a parameter. The paths follow `/raw`'s rules (`attachments.open_inside`), and SQLite opens the real path that check found. A download is a backup into a 0700 temporary folder, removed before the copy is sent.
- **Postgres databases are browsed in a transaction that can't write.** `connections._reading` starts every session with `BEGIN READ ONLY` and a query, after which Postgres refuses to turn writing back on; nothing is committed. `postgres.Session.run` uses the extended protocol, which takes one statement, and `connections.query` checks its first word (`READING`). The tab uses `read_url` when `agent.toml` names one, and if that address is missing it fails rather than use the other. `probe` asks the server's catalog whether a login could write, and apps say so. tlon writes to a server only in `make_reader`, when you ask for a read-only login.
- **A database's address is never in git, in an answer, in an error or on a command line.** `agent.toml` with an address in place of its name doesn't load. `vault` gives `security` the value through stdin. `make_reader` is the one route that answers with an address, the new login's, before it's saved. `connections.environ` passes an agent's own addresses to its harness and apps, and first removes another agent's (`TLON_DATABASE_SECRETS` names what was set), for a tlon started inside a run.
- **A password goes only to a server over TLS.** Unless the server is this machine, or the address says `sslmode=disable`, `postgres.connect` refuses a server without TLS. One whose certificate can't be verified is refused too (`unverified`), before the login is sent, until you accept it: `accept_unverified` in a request, remembered as `certificate = "unchecked"` for the servers the database has then (`connections._accepted`). `sslmode=require` isn't accepting, and `verify-ca` and `verify-full` refuse it even then. tlon sends a password as plain text only over a connection whose certificate it checked, and with SCRAM checks that the server knows the password too.
- **A backup sends only what you turned on, and only where it's private.** `backups._pin` writes down each agent's switch; connecting turns on only the agents the request names. An agent whose `agent.toml` doesn't load isn't copied, since it may be private. Right before each upload `_Copy.still` checks the agent is still on, connected and not turned private, and `Hf.upload` asks the bucket again: anything but `"private": true` stops it. A private agent goes only through `_Copy._private`, encrypted, and without a key it's left out.
- **A backup deletes only its own expired copies.** `Place.remove` takes exact paths that match `DATED`, under this machine's folder, and runs last: after today's copy of that database arrived, was read back or listed whole, and the index was written. `expired` counts days that have a good copy, so the newest good one always stays. Files in the mirror are never deleted. `delete_plain` is the one exception, when you ask.
- **A restore never loses what's there.** `restores` fetches to a private folder and checks the copy (sha256 or HMAC, then `integrity_check`) before touching anything, saves the current database beside it (created exclusively, never over a file), then writes into the live one with SQLite's backup API, which is one transaction. Files are only put where there's none (`_put_new`). The index in a place is untrusted: paths must be under `outputs/` or `data/`, through real folders (`_is_data`, `_inside`), or be a database `agent.toml` declares.
- **A recovery key is never on a command line, in the environment, in a log or in an error.** `security` gets it through `-i` on stdin, `openssl` a passphrase derived from it through a pipe (`-pass fd:`), and `GET /backups/key` refuses a token in the URL.
- **Errors never show your home folder; tlon's own show no absolute path.** Every error JSON goes through `Handler._send`, which shortens your home folder and the tlon home to `~` and `~/.tlon` (`server._home_short`). `scrub` replaces a known folder only as a whole path (a separator, space, quote, punctuation or the end must follow it, `PATH_END`), so `/Users/al` in `/Users/alice` stays. Routes also scrub their own messages with `server.scrub`: the agent's folder reads as its name and any other absolute path as `…`. That covers context-file routes (`server._context`: read, save, revert, diff, merge), `create_agent` (its errors and launchctl warning), `open_chat`, `agent_file`, `edit_job` (its launchctl warning too), `retry_run`, the `start_run` timeout, message attachments and uploads, what's read automatically (`server._auto`), a thread's file changes and undo (`server._changes`), settings (`_settings`), `tau/models`, databases (`_data`), and manifest errors from `server._agent`. `scrub_push` also removes remote URLs (which may hold a token) from push errors. `/raw`, `/files/download`, `/dir` and `/image` say only what was asked; `Handler._answer` reports an `OSError` with only the file's name; `chat._tidy` and `chat._home_short` shorten harness errors to `~`. Words from a harness or the CLI keep paths outside your home folder, so the `/command`s and URLs in them stay as written: a chat's errors (`open_chat` scrubs only known folders, `others=False`) and a run that didn't start (`start_run`'s 502 with the CLI's last line).
- **Installing a job never runs it for an earlier time.** A load starts a `RunAtLoad` plist, and a restart can start a `Persistent` timer, so `launchd.install` and `systemd.install` stamp `since` (`catchup.mark`) before they load or restart, and `catchup.check` skips any time before it. Unpausing stamps too, so times missed while paused aren't caught up.
- **Harness processes run in the agent's folder.** `cwd=agent.path` in `cli._interactive`, `cli._headless` and `Chat._spawn`; `--cwd` for Tau (`Tau._base`); `WorkingDirectory` in the plist (`launchd.plist`). The Tau models ask runs in the agent's folder with `?agent=`, else in the tlon home, or in `~` if that's missing (`server.tau_models`).
- **Claude Code agents run with full permissions.** `Claude.permission_mode` is `bypassPermissions`, passed on every Claude command line, in chats and unattended runs alike: nothing asks for approval. A chat also turns off its ask-the-user tool and permission prompts (`Claude.STREAM`), and `ClaudeStream` refuses any request Claude Code sends tlon.
- **tlon never touches Claude credentials.** It doesn't read, store or pass them, and never sets `ANTHROPIC_API_KEY` (with `-p`, a set key would win over the subscription): Claude Code runs on whatever account `claude` is signed into, with tlon's own environment. A chat's `account` reports only the plan and provider, never the email.
- **On its own, the server only answers this machine's user.** Only remote access, off by default, opens anything to the network (next rule). `make_server` binds `127.0.0.1`; `Handler._host_ok` rejects `Host` headers that don't name `127.0.0.1` or `localhost` (DNS rebinding), on any port, since an SSH tunnel's local port may differ; `_token_ok` compares the token with `hmac.compare_digest`. CORS is `*`: the token, not the origin, grants access. `serve.json` is written with mode 0600. `/image` refuses a token in `?token=` (header only) and never serves `.git`, `~/.ssh`, `~/.gnupg`, `~/Library` or Photos libraries (`images.under`). `/raw` and `/dir` check the path on the opened file descriptor, so a swapped link can't lead out (`attachments.open_inside`); the skill routes (`skills`) apply the same checks with the skill's real folder as the root, so a linked skill's files are reachable but nothing beside them, and `/raw` sends HTML, XML and JavaScript with a `sandbox` CSP. `/files/download` (`server.download_file`) finds the agent folder holding an absolute path and applies `/raw`'s checks there.
- **Over the network, only a paired device gets in.** The `gateway` listener exists only while `remote.config()["on"]`, and with `local` only on 127.0.0.1. It speaks TLS 1.3 only. `Remote._start` runs before any route: it refuses an `Origin` header, answers `/pair` only while a code is active, wants a paired device's token in the `Authorization` header (`Gateway.admit`; the loopback token and `?token=` never work), and refuses what `mac_only` names: `/remote`, `/backups/key`, and the routes that connect, test, change or disconnect a database. A new route is open to phones unless you add it there: do so for anything that decides who gets in, or shows a secret. Everything before a token is bounded: `STRANGER_S`, `STRANGER_BYTES`, `STRANGERS`, `STRANGERS_EACH` per address (not for 127.0.0.1, which everyone behind a forwarder shares), slower answers to wrong tokens (`Failures`; a right one never waits). Removing a device drops its connections (`Gateway.remove`; `_sweep` when another process did it). The tunnel takes an app's name, never a port (`apps.Servers.port`). Tokens, codes and QR text are never logged: the listener prints only the kind of an unexpected error.
- **App servers run only while asked for, and never with tlon's token.** `apps.Servers.start` is the only way one starts (no autostart, no timer); each runs in its own process group with `tlon serve`'s environment minus `TLON_SERVE_TOKEN`, told to listen on `127.0.0.1` (`HOST`), and stops when idle, when asked and when `serve` exits (`stop_all`). A `page` is checked by `/raw`'s rules when `agent.toml` loads (`apps._check_page`: `attachments.relative`, then `inside`), so a page outside the agent's folder is a load error.
- **Tests isolate the tlon home, `HOME` and the harnesses' folders.** See [Testing](#testing).

#### Environment variables

| Variable | Read by | Effect |
| --- | --- | --- |
| `TLON_HOME` | `paths.home` | The tlon home (default `~/.tlon`). |
| `TLON_SYSTEMD_DIR` | `systemd.directory` | Where systemd units go (default `~/.config/systemd/user`). Also picks systemd as the scheduler on any system. |
| `TLON_LAUNCH_AGENTS_DIR` | `launchd.directory` | Where plists go (default `~/Library/LaunchAgents`). Also picks launchd as the scheduler on any system (`scheduler.backend`). |
| `TLON_SERVE_TOKEN` | `server.serve` | The API token, instead of a random one. |
| `TLON_IMAGE_HOME` | `images.user_home` | Replaces the home folder `/image` serves from (for tests); by default it comes from the user database, not `HOME`. |
| `TLON_DATABASE_SECRETS` | `connections.environ` | Set by tlon for a harness or app: which variables hold its agent's database addresses. |
| `TLON_SECURITY` | `recovery._security` | Replaces `/usr/bin/security`, the Keychain's command (for tests). |
| `XDG_DATA_HOME` | `recovery._file`, `remote.folder` | Where the folder of recovery keys and databases' addresses goes without a Keychain, and remote access's (default `~/.local/share`). |
| `TAU_HOME` | `harnesses.tau_home` | Tau's folder (default `~/.tau`): session files and `providers.json`. |
| `CLAUDE_CONFIG_DIR` | `Claude.session_file` | Claude Code's folder (default `~/.claude`). |

pi's session folder is hardcoded to `~/.pi/agent/sessions` (`Pi.session_file`).

## Testing and extending

**You'll learn:** how the tests stay off your real files, and where to add a harness, an API route or a CLI command.

### Testing

`tests/conftest.py` has one autouse fixture, `isolated`: it points `TLON_HOME` and `TLON_LAUNCH_AGENTS_DIR` at the test's temporary folder, gives each test a temporary `HOME`, unsets `TAU_HOME`, `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR`, `XDG_DATA_HOME` and `TLON_SERVE_TOKEN` (so the harnesses' folders fall under that `HOME`), points `TLON_IMAGE_HOME` at it, sets a test git identity with `GIT_CONFIG_GLOBAL=/dev/null`, stubs `launchd.executable`, replaces `launchd._launchctl` with a recorder (the fixture yields its calls), puts the fake `hf` and `security` of `tests/fakes/` first on `PATH` (and in `TLON_SECURITY`), so no test reaches Hugging Face or the Keychain, and runs `home.ensure`. `TLON_LAUNCH_AGENTS_DIR` makes launchd the scheduler on any system, Linux CI included; systemd tests (`test_systemd.py`, `test_service.py`) unset it, point `TLON_SYSTEMD_DIR` at the test's folder and replace `systemd._systemctl` with a fake, so no test runs `systemctl` or `loginctl`. After the test, it waits for chats still waiting for a session's name (`chat.wait_for_names`), so no naming thread writes to a home that is gone. The `clock` fixture fixes the time scheduled-run checks and run records see (`catchup._now`, `runs.now`); `tests/test_catchup.py` uses it to replay missed days. No test reads or writes the real `~/.tau`, `~/.claude`, `~/.pi` or `~/Downloads`; a test may still set its own `TAU_HOME`.

No test runs a real harness. They put a fake one first on `PATH`:

- `test_cli.fake_tau`: a shell script that records its argv, prints sample JSON events in print mode, and adds a session that `tau sessions` lists in interactive mode. Used by most CLI, job, status and action tests.
- `test_chat.FAKE_RPC` (`fake_rpc_tau`): a Python script that plays Tau's RPC mode (commands, events, slow starts, failures) for chat tests. Like Tau, it names a session after its first prompt (`sessionName`; `FAKE_TAU_NAME`, `FAKE_TAU_NAME_DELAY`).
- `test_settings.FAKE_TAU`: plays `tau --mode rpc` and `tau providers` for the models ask, and can write to its `TAU_HOME` to prove the real one stays untouched.
- `test_claude_chat.FAKE_CLAUDE` (`fake_claude`): plays `claude -p` with stream-json and the control protocol (streamed replies, tool calls, steers, interrupts, model and effort switches, `/compact`, failures), and saves a session file under the test's `HOME`.

Run the checks with uv:

```bash
uv run ruff check .
uv run pytest
uv run --group docs zensical build --strict --clean   # the docs, failing on any warning
```

### Extending

- **A harness**: one class in `harnesses.py` implementing `Harness`, added to `NAMES` and `ADAPTERS`. Command lines (`chat`, `run`, `resume`), output parsing (`final_text`, `usage`, `transcript`), and session files (`session_file`, `messages`; add a parser to `threads` if its format is new). Chat from apps also needs `rpc`, `commands`, `rpc_models`, `model_settings` and a `driver`: `pi_rpc` if it speaks Tau's RPC protocol (with `rpc_events`), else a new class in `drivers.py` implementing the same verbs as `PiRpc` and `ClaudeStream`, listed in `drivers.DRIVERS`. Document it in [Concepts](concepts.md#harness) and the reference pages, and verify the flags against `<harness> --help` and one real run.
- **An API route**: add a `case` to `server.route` (GET), `post`, `put` or `patch`; if it takes a file's text, give it room in `server.body_limit`; raise `NotFound`, `BadRequest`, `Forbidden`, `HTTPError` or `Conflict` and let `Handler._answer` map them; scrub paths from messages; set the status in `post_status` if it isn't 200. Routes that don't answer JSON are dispatched before those: the SSE stream, `/raw` and `/image` in `Handler.do_GET`, uploads in `do_POST`, and `DELETE` routes in `do_DELETE`. A route that commits should use `context`'s temp-index path and hold `context.WRITING`. Test it through the `api` fixtures in `tests/test_server.py` or `test_chat.py`, and document it in [`api.md`](reference/api.md).
- **A place for backups**: a class in `places.py` implementing `Place`, added to `make`; it must be able to say what arrived (`listing`), or have `can_prune = False`. Test it with the round trips in `tests/test_restores.py` (`saved`).
- **A CLI command**: a subparser in `cli.parser` with `set_defaults(func=cmd_<name>)`, and a `cmd_<name>(args, extra) -> int`; raise `AgentError` for user errors. Test it with `cli.main([...])`, and document it in [`cli.md`](reference/cli.md) and the README's command table.
