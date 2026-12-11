# Architecture

This page is for contributors, and agents, about to change tlon's code. It says which module owns what, how a run and a chat flow through them, which locks guard what, and which rules the code relies on. For what tlon does, read [Concepts](concepts.md), the guides and the reference pages; this page links to them instead of repeating them.

Everything here is from `src/tlon/`. Names like `cli._headless` are `module.function`.

## Overview

tlon is a standard-library Python package with two entry points: the `tlon` CLI (`cli.main`) and the local API it serves with `tlon serve` (`server.serve`). Neither does the agent's work. They build a command line for a harness (Tau, pi or Claude Code), start it in the agent's folder, record the run in the tlon home, and read the harness's own session files back to show conversations. Scheduled jobs are launchd entries that call the CLI. Apps such as tlon-app are clients of the API and never touch the files themselves.

```mermaid
flowchart LR
    you([You]) -- "tlon chat / run / resume / retry" --> cli[tlon CLI]
    launchd([launchd]) -- "tlon run AGENT --job JOB --scheduled" --> cli
    app([tlon-app]) -- "HTTP + SSE, token" --> serve[tlon serve]
    serve -- "runs, retries, resumes: a tlon CLI process" --> cli
    cli -- "headless or interactive" --> harness[Harness: Tau, pi or Claude Code]
    serve -- "chats: tau --mode rpc" --> harness
    harness -- "reads and commits" --> agent[(Agent folder)]
    harness -- "saves" --> sessions[(Harness session files)]
    cli -- "records runs, logs" --> home[(tlon home ~/.tlon, git)]
    serve -- "reads runs, logs, sessions" --> home
    serve -- "commits app edits to the agent's repo" --> agent
    agent -. "usually inside" .-> home
    cli -- "tlon schedule writes plists" --> launchd
```

## Module map

One line per module: what it owns, then what it uses from tlon.

### CLI

- `cli`: the argparse parser and one `cmd_*` per command; runs harnesses (`_interactive`, `_headless`), automatic retries (`_run`), `_resume` and `retry_plan`. Uses almost everything.
- `create`: `tlon new`; writes an agent from `templates/`, picks a free dream slot (`dream_schedule`), commits. Uses `home`, `manifest`, `paths`, `registry`, `schedule`.
- `__init__`: `AgentError` (a user-facing error, printed without a traceback) and `__version__`.

### Server and API

- `server`: the HTTP handler, every route (`route`, `post`, `put`, `patch`), auth and host checks, error mapping (`Handler._answer`), path scrubbing (`scrub`, `scrub_push`), starting runs as CLI processes (`start_run`), and `serve.json`. Uses most modules.
- `attachments`: uploads saved under `attachments/<date>/`, and `/raw` reads; every path is checked against the agent's real folder. Uses `threads` (image types).
- `folders`: `/dir` listings, with the same rules as `/raw`. Uses `attachments`.
- `images`: `/image`, images from anywhere in your home folder, recognised by their bytes. Uses `attachments`.
- `exports`: picks and reserves the `~/Downloads/<title>.html` file for a chat's `/export`. No tlon imports.

### Chats

- `chat`: `Chat` (one harness RPC process, one run, its event list, its slash commands) and `Chats` (every chat the server holds, the idle reaper). Uses `harnesses`, `runs`, `registry`, `context`, `fingerprints`, `exports`.
- `fingerprints`: hashes of what a harness reads at start (context files, each skill's `SKILL.md`), so a chat can tell what changed since its process started (`context_changed`, `context_read`, `/reload`). Uses `manifest`.
- `taumodels`: `GET /tau/models`; asks a short-lived `tau --mode rpc` under a temporary `TAU_HOME`, with a `tau providers` fallback and a five-minute cache. Uses `harnesses`, `chat` (`_model`, `_tidy`).

### Runs and threads

- `runs`: `runs.jsonl`, the run history: `start`, `note` and `end` events merged by `history`; `find` by id prefix or `last`; `alive`. Uses `paths`.
- `status`: what `tlon status` and the dashboard show: `run_summary` (status `running`, `lost`, `ok`, `failed` or `stopped`, plus `retrying`), health, jobs, git. Uses `registry`, `runs`, `jobs`, `launchd`, `harnesses`, `schedule`.
- `threads`: harness session files as plain messages (`pi_messages`, `claude_messages`), then as `steps` and `turns`; tool call titles and diffs. No tlon imports.
- `changes`: files a conversation wrote or edited, reconstructed per turn or per chat (`files_of`, `scope`), what a turn learned, and undoing a turn's change to a context file. Uses `threads`, `context`, `attachments`.
- `titles`: automatic titles and the ones you set (`titles.json`). Uses `paths`, `threads`.
- `search`: the SQLite FTS5 index (`.cache/search.db`) over every recorded session, its sync, query parsing and ranking. Uses `runs`, `threads`, `titles`, `status`, `harnesses`, `registry`.

### Context and git

- `context`: context files' reads, history, commits and diffs; and every temp-index commit (`_commit_tree`, `_land`): `save`, `revert`, `undo_change`, and `settings.save` through its helpers. Job edits from the API don't go through it; they use `home.commit`. Uses `runs`, `threads`.
- `home`: creates the tlon home (`ensure`) and has the CLI's simple git helpers (`git`, `commit`, `push`). Uses `paths`.

### Jobs and schedule

- `schedule`: parses `daily 07:00`-style strings, computes `next_run`, maps to launchd's calendar. No tlon imports but `AgentError`.
- `launchd`: generates and installs plists (`install`, `reinstall`), lists them (`installed`) and unloads them (`unload`); `_launchctl` is the one call to `launchctl`. Removal is in `cli.cmd_schedule`, which unloads and deletes plists whose job is no longer in any manifest. Uses `schedule`, `paths`.
- `jobs`: pausing (`paused.json`) and editing a job's lines in `agent.toml` (`edit`, `rewrite`). Uses `launchd`, `manifest`, `home`, `paths`, `schedule`.

### Agents and settings

- `manifest`: loads and validates `agent.toml` into an `Agent`; `Agent.loaded` is `AGENTS.md` plus `context`. Uses `schedule`, and `harnesses.NAMES` (imported inside `load`).
- `registry`: which agents exist: folders under `agents/` plus the `[agents]` table of `config.toml`; `get`, `add`, `remove`, `delete`. Uses `manifest`, `home`, `paths`.
- `harnesses`: one adapter class per harness (`Tau`, `Pi`, `Claude`) behind the `Harness` protocol: command lines, event parsing, session files, RPC events; also `prepare` (makes `outputs/`) and `workspace_prompt`. Uses `threads`, `paths`.
- `settings`: `GET/PUT /agents/<name>/settings` for Tau agents: rewrites only a few keys of `agent.toml` and commits it. Uses `context` (its private git helpers), `jobs`, `manifest`, `harnesses`, `paths`.

### Helpers and data

- `paths`: every path in the tlon home, from `TLON_HOME`. No tlon imports.
- `prompts/workspace.md`: the note on where agents put the files they make, passed to the harness like a context file unless `workspace_prompt = false` (`harnesses.workspace_prompt`). Never copied into an agent's folder.
- `templates/`: `tlon new` (`create.create`) writes an agent's `AGENTS.md` (with `{{git}}` filled from `git-shared.md` for agents in the home, `git-own.md` for agents in their own repository), `MISSION.md` and `MEMORY.md` from them. The agent's `USER.md` is a symlink to the shared one, and its dreaming skill a symlink to the shared skill (a copy for agents outside the home). `home.ensure` writes `templates/USER.md` to `~/.tlon/USER.md` and `skills/dreaming/SKILL.md` to `shared/skills/dreaming/SKILL.md` if they're missing. `agent.toml` isn't a template: `create._manifest` generates it.

## Lifecycles

### A headless run

`tlon run <agent> -p <task>` (`cli.cmd_run`, then `cli._run` and `cli._headless`):

1. `registry.get` loads the agent; `harnesses.get` picks the adapter (`--harness` or `agent.toml`).
2. The adapter builds the command with a session id tlon picks: the run id.
3. `harnesses.prepare` makes `outputs/` if needed; `runs.start` appends a `start` line with the pid, the prompt (first 4,000 characters) and the log path.
4. The harness runs with `cwd` set to the agent's folder. Its JSON event stream is copied line by line to `logs/<agent>/<run_id>.jsonl`.
5. `runs.end` records the exit code and `harness.usage`; `harness.final_text` is printed.

A scheduled job whose first attempt fails, end to end:

```mermaid
sequenceDiagram
    participant L as launchd
    participant C as tlon CLI
    participant R as runs.jsonl
    participant H as Harness
    L->>C: tlon run agent --job dream --scheduled
    C->>C: jobs.is_paused? then exit 0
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

### A job fired by launchd

`tlon schedule` (`cli.cmd_schedule`) writes one plist per job with `launchd.install`: `ProgramArguments` is `tlon run <agent> --job <job> --scheduled`, `WorkingDirectory` the agent's folder, `PATH` from `launchd.durable_path`, and stdout and stderr appended to `logs/<agent>/<job>.out.log` and `.err.log`. The prompt and retries are read from `agent.toml` when the job runs, so editing them needs no reschedule; changing the schedule does (`jobs.edit` calls `launchd.reinstall` for you).

At the scheduled time it's the headless run above, with `job` recorded. `--scheduled` makes a paused job exit 0 without running. See [Scheduled jobs](guides/jobs.md#what-happens-at-the-scheduled-time).

### Retries and resumes

- **Automatic retry** (`cli._run`): a headless run that exits non-zero, and not 130 (Ctrl-C), is resumed in the same session up to `--retries` times (else the job's `retries`, default 1; none for a run without `--job`), 30 s apart, with `RETRY_PROMPT`. The failed run gets `retry_at` then `retried_by`; the retry has `retry: true` and `resumed_from`. `status.run_summary` shows the failed run as `retrying` while its process waits.
- **`tlon resume`** (`cli._resume`): a new run on the previous run's session; interactive without `-p`, headless with it. Records `resumed_from`.
- **`tlon retry`** (`cli.retry_plan`, `cli.cmd_retry`): follows automatic retries back to the first attempt (`first_attempt`), then reruns a job as `agent.toml` defines it now, sends a failed follow-up again in its session, or reruns a one-off prompt in a new session. Records `retry_of`.
- **From the API**: a task, run now, retry and resume (`server.run_prompt`, `run_job`, `retry_run`, `resume_run`) start the same CLI commands with `server.start_run`: `python -P -m tlon.cli … --run-id <id>` with the server's own interpreter, in its own process group, stderr to `logs/<agent>/<run_id>.err.log`. The server waits up to 15 s for the run's `start` line and answers 202; the run outlives the server. If the run exits before recording its start, or doesn't record it within 15 s (then its process group is killed), the answer is 502.

`tlon chat` is like a headless run, but interactive (`cli._interactive`): it records a run (start, end, exit code, session) but keeps no log, usage or prompt, and has no retries. Tau can't take a session id interactively (`presets_chat_session = False`), so the CLI diffs `tau sessions` before and after to find the session it made.

A few more rules about runs:

- A run with no recorded end counts as `running` while its recorded process is alive, for up to 12 hours (`status.RUNNING_LIMIT`); after that, or once its process is gone, it's `lost`.
- Exit 127 means the harness isn't on `PATH`: `cli._headless` raises `AgentError` instead of returning, so it's never retried.
- Runs started from the API use the server's Python interpreter (`sys.executable`); launchd runs the `tlon` path that `tlon schedule` found on `PATH` (`launchd.executable`) when it wrote the plist.

### A chat from the app

A chat is one `Chat`: one long-running `tau --mode rpc` process (`Tau.rpc`), one run (`mode: "chat"`, `via: "api"`, its pid the server's), and a list of events. Only adapters whose `rpc` returns a command can chat; today that's Tau.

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
    Note over C: idle past --idle-limit
    C->>T: close stdin, wait, kill after 10 s
    C->>C: runs.end with usage from the log
```

- **Start**: `server.open_chat` checks the session belongs to the agent; `Chats.open` returns an open chat of that session if there is one, so two windows share it. `Chat.__init__` spawns the process, asks `get_state` (60 s), snapshots fingerprints and records the run. A continued session also gets `resumed_from_session` and starts with the model last picked in it (`chat.chosen_model`).
- **Events**: a reader thread per process copies every stdout line to `logs/<agent>/<chat_id>.jsonl`, matches `response` lines to requests by id (`tlon-<n>`), and turns the rest into app events with `harness.rpc_events` (`partial`, `step`, `tool_start`, `tool_output`, `tool_end`, `queue`, `activity`, `busy`, `error`). `Chat._track` adds tool timing and marks writes to context files; `_emit` numbers events (`seq`) and keeps the last 5,000. `Handler._events` streams them as SSE from `?after=` or `Last-Event-ID`, with a ping every 15 s.
- **Messages**: `Chat.say` sends `prompt`, or `steer` while `busy`. Attachments are already saved by the upload route and listed in the text (`threads.attach`).
- **Commands**: `/session`, `/compact`, `/thinking`, `/export`, `/reload` (`Tau.commands`, `server.run_command`). Those that need the agent idle hold the chat alone (`Chat._alone`, see [below](#serve-concurrency)). Stop during `/compact` kills the process and starts it again on the same session (`Chat.abort`, `_release`).
- **Model and thinking**: `Chat.set_model` and `set_thinking` hold `_SWITCH` and wrap the RPC call in `_kept(harness.model_settings())`, which puts Tau's `providers.json` back as it was, so the switch stays in this conversation. `set_model` also notes `model_choice` on the run.
- **Reload**: `Chat.reload` reads `agent.toml` again, retires the process (`_retire` bumps the generation, so the old reader only drains to the log), spawns a new one on the same session (log appended), and returns `fingerprints.compare`.
- **End**: `DELETE /chats/<id>`, the server stopping (`Chats.close_all`), the process exiting (`closed` event), or the idle reaper (`Chats._reap`, every `min(60, limit/4)` s) when the chat isn't `working` past `--idle-limit`. `Chat.close` ends the process and records `runs.end` with usage read from the log.
- **Continuing**: opening the same `session_id` again is a new `Chat` and a new run on the same session. Threads group runs by session, so it's still one conversation.

See [Chat](reference/api.md#chat) for the routes and events.

### The thread and turn view

`GET /threads/<session_id>` (`server.thread`) never asks the harness. It rebuilds the conversation from files:

1. `server._session`: the runs with that `session_id` in `runs.jsonl`, the session file from the first run's adapter (`harness.session_file`, e.g. `~/.tau/sessions/*/<id>.jsonl`), and its messages, parsed once per file version (`_messages_of`, cached by path, mtime and size).
2. `harness.messages`: the current branch of the session tree (`threads.branch`) as plain messages (`threads.pi_messages`, `claude_messages`).
3. `threads.steps` (the older flat list) and `threads.turns`: your message, the agent's work, its reply. A user message mid-work with no new run in between is a steer; `live` (a run still `running`) marks an unfinished last turn `running`.
4. If the sent turns touched files, `changes.files_of` reconstructs them (cached per session and file version) and `changes.annotate` adds line counts and `context`.
5. Title: `titles.custom()`, else `titles.automatic` (the first run's prompt, else the session's first message).

Search (`search.sync`) reads the same turns into its index. See [Threads](reference/api.md#threads) and [Files a conversation changed](reference/api.md#files-a-conversation-changed).

## `tlon serve` concurrency { #serve-concurrency }

`server.Server` is a `ThreadingHTTPServer` with daemon threads: one thread per request, and an open SSE stream keeps its thread. Other threads: per chat process a stdout reader and a stderr reader; one idle reaper per `Chats`; one `proc.wait` thread per run started from the API; two reader threads per Tau models ask. The CLI can run beside the server at any time, so shared files are guarded across processes, not only threads.

### Locks

| Lock | Kind | Guards |
| --- | --- | --- |
| `context.WRITING` | thread lock | Routes that commit through `context`'s temp-index path: `context.save`, `revert`, `undo_change` (chat undo) and `settings.save`. Two of those never interleave in this process. Job edits (`jobs.edit`) commit through `home.commit` without it. `context._push` runs after it's released. |
| `jobs._locked("paused")` | `flock` on `.cache/paused.lock` | Read-modify-write of `paused.json`, across the server and CLI processes. |
| `jobs._locked("edit")` | `flock` on `.cache/edit.lock` | Rewrites of `agent.toml`: `jobs.edit` and `settings.save` (which takes it inside `WRITING`). |
| `chat._SWITCH` | thread lock | Model and thinking switches, so each `_kept` restores `providers.json` from the state before it, not another switch's. Taken after the chat gate. |
| `taumodels._ONE` | thread lock | One `tau` models ask at a time, for any folder. `taumodels._LOCK` guards the cache and in-flight asks; a second request for the same folder waits on the first's `_Ask.done`. |
| `server._STARTS` | thread lock | Run now, retry and resume: held from the busy check until the run has recorded its start, so a double click can't start two runs. It's held for the whole wait (up to 15 s), so these starts are serialized. `run_prompt` and chats don't take it. |
| `Chats._lock` | thread lock | The server's chat table. |
| `Chats._opening[session]` | thread lock per session | One harness start per session: a second open waits and gets the first's chat. |
| `Chat._gate` | condition | The chat gate: `_holder` (a command holding the chat), `_users` (requests in flight), `_waiting`. |
| `Chat._cond` | condition | Events, replies, the current process and its generation, `closed`. |
| `Chat._write` | thread lock | Writes to the harness's stdin. |
| `titles._LOCK` | thread lock | Read-modify-write of `titles.json` (only the server writes it). |
| `settings._SEEN_LOCK` | thread lock | The `agent.toml` texts kept by hash, to tell what changed since a `base`. |
| `search._LOCK` | reentrant lock | One indexer per process. Across processes, SQLite does it: WAL, `BEGIN IMMEDIATE`, 30 s busy timeout. |
| `changes._CACHE_LOCK`, `changes.File.lock`, `changes.GitView.lock` | locks | The reconstructed-files cache, each file's lazily computed states, and one request's git answers. |

Across processes, git does the guarding: temp-index commits move the branch with a compare-and-swap and wait for another process's `index.lock` instead of failing; the simple path doesn't wait (see [Git](#git)).

### The chat gate

Ordinary requests (messages, `/session`, models, abort) go through `Chat._shared`: they run side by side. A command that needs the agent idle (`/compact`, `/thinking <level>`, `/export`, `/reload`) goes through `Chat._alone`: it lets waiting requests in first, takes `_holder`, waits for requests in flight, then checks the agent is idle (`_wait_idle`: `busy` false and `get_state` not streaming, retried for about a second). While a command holds the chat, other requests wait up to 30 s; during `/compact` they fail at once, since Tau answers nothing while it compacts.

### 409 `busy` and other conflicts

- **Chats**: `chat.Busy` becomes 409 `reason: "busy"`, with `command` naming the holder when a command holds the chat. Raised by `_alone` (another command holds the chat, or the agent is replying) and by `_shared` (the wait timed out, or `/compact` holds it).
- **Actions** (`server`): run a job now is 409 while that job has a running run (`_job_free`); retry is 409 while the run is running, already being retried, or its job or session is busy; resume (and retrying a follow-up) is 409 while a chat in this server has the session open or a run is working in it (`_session_free`). These 409s have no `reason`.
- **Chat commands** also answer 409 with `reason` `aborted` (Stop ended `/compact`), `no_downloads`, `no_access` or `taken` (`/export`).
- **Git writes** (`context`): 409 with a `reason` (`changed`, `uncommitted`, `symlink`, `repo_busy`, `repo_moved`, `already_undone`, `overlap`, `conflict`); 503 `busy` when another process holds `index.lock` past the 10 s budget.
- **Chat undo** (`changes.undo`) adds `running`, `rewritten`, `changed_outside` and `would_delete`.

The full tables are in the API reference: [chat commands](reference/api.md#chat-commands), [errors of a conversation's files](reference/api.md#errors) and [saving a file](reference/api.md#save-a-file).

### The idle reaper

`Chats._reap` drops chats that are `closed` (even with `--idle-limit 0`), and closes those not `working` (not replying, no command holding them) for longer than `--idle-limit` (default 30 minutes; 0 turns that off). `Chat.activity` is bumped by messages, model switches, abort, commands that hold the chat and every event; `/session`, listing models and listing thinking levels don't bump it. Closing records the run's end; opening the conversation again continues it.

## What tlon stores, and where

[Where files live](reference/files.md) lists the user-visible files. In addition:

| What | Where | Written by |
| --- | --- | --- |
| Run records | `runs.jsonl`: append-only `start`, `note`, `end` lines per `run_id`, merged by `runs.history`. A chat's `pid` is the server's, so a killed server leaves its chats `lost`. | `runs.start`, `note`, `end` |
| Chat logs | `logs/<agent>/<chat_id>.jsonl`: the raw RPC stream, appended across reloads. Usage and run details read it like a headless log. | `Chat._read` |
| Locks | `.cache/paused.lock`, `.cache/edit.lock` | `jobs._locked` |
| Claude Code plugins | `.cache/claude-plugins/<agent>/`: `.claude-plugin/plugin.json` and a `skills` link to the agent's skills, rewritten every time a Claude command line is built, dry runs included | `Claude._plugin` |
| Search index | `.cache/search.db` (WAL, so also `-wal` and `-shm`); rebuilt when `INDEX_FORMAT` or the tlon version changes, left alone if a newer tlon wrote it | `search.open_index`, `sync` |
| `serve.json` | `.cache/serve.json`, mode 0600; removed on exit only if its `pid` is this server's | `server.serve` |
| Agent registry | No file of its own: `agents/*/agent.toml` plus `[agents]` in `config.toml` (`registry.save_external` rewrites only that table) | `registry` |
| `outputs/` | In the agent's folder, with a `.gitignore` of `*`; made before a session starts if missing, only when `workspace_prompt` is on | `harnesses.prepare`, from `cli._interactive`, `cli._headless` and `Chat._spawn` |
| Temporary Tau homes | `$TMPDIR/tlon-tau-*`, removed after each models ask; ones over an hour old (a killed tlon) are swept | `taumodels._scratch_home`, `_sweep` |
| Exports | `~/Downloads/<title>.html`, reserved empty by tlon, written by Tau | `exports.reserve` |

In-memory caches, all keyed by file version or with a TTL: parsed sessions (`server._messages_of`, `_opening_of`), log usage (`status._log_usage`), fingerprints (`fingerprints._digest`), reconstructed files (`changes._CACHE`), Tau's models (`taumodels._CACHE`, 5 minutes), and the last search sync (`search._SYNCED`, 1.5 s).

## Git

### How tlon commits

There are two commit paths.

**The simple path** (`home.commit`, then `home.push`): `git add -A -- <paths>` then `git commit -- <paths>`, so only those paths are committed, in the repository's own index. It doesn't wait for `index.lock`: if git fails, it returns False and nothing is committed. Callers:

- `create._commit` (`tlon new`): an agent in the home is committed with `home.commit`. One made with `--path` gets `git init` and a commit in its own folder, or nothing if that folder is already inside a repository.
- `registry.save_external` (`tlon add`, `remove` of an external agent) and `registry.delete` (`remove` of a home agent); both ignore the return value.
- `home.ensure`: only the `.gitignore` top-up uses `home.commit` (return value ignored). The home's first commit is a raw `git add -A` and `git commit`, with no push.
- `jobs._commit`: editing a job from the app, only if `agent.toml` was clean. So job edits get `home.push`'s behaviour below, not the temp-index path's.

**The temp-index path** (`context._commit_tree` and `context._land`), for saves, reverts, chat undos and settings:

1. `_ready`: HEAD on a branch, no rebase, merge, cherry-pick or revert in progress, else 409 `repo_busy`.
2. `_dirty` and `_loose`: the files have no uncommitted changes (the agent may be writing them), else 409 `uncommitted`.
3. `_commit_tree`: `read-tree HEAD` into a temporary index (`GIT_INDEX_FILE`), `hash-object` and `update-index` the new blobs, `write-tree`, `commit-tree`. The repository's own index isn't touched.
4. `_land`: wait for `index.lock` (`_wait_unlocked`, never deleting it), check nothing changed on disk (`still`), then `update-ref HEAD <new> <old>`, which fails if someone committed meanwhile (409 `repo_moved`). Only then are the files written (`_put`) and their index entries reset to the new HEAD.

On this path every git command runs with `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0` and `--literal-pathspecs` (except `check-ignore`), in its own process group, killed after 60 s (`context._run`). The whole request may wait 10 s for locks (`context.Deadline`), then answers 503 `busy`.

### Pushing

- `home.push` (simple path): always, if the branch tracks a remote. A rejected push is rebased once (`pull --rebase --autostash`) and retried; a failure only warns on stderr, the commit stays. No SSH batch mode, no timeout, no `GIT_TERMINAL_PROMPT=0`.
- `context._push` (temp-index path): only when the request sends `"push": true`, and only if there's an upstream. No pull; SSH in batch mode; 60 s timeout. It runs after `context.WRITING` is released. `server.scrub_push` strips paths and remote URLs from `push_error`.

### Who commits what

| Who | Commits | Message |
| --- | --- | --- |
| Agents | Their own folder, after any change, following their `AGENTS.md` | In the home (`templates/git-shared.md`): `<agent>: <what changed>`. In their own repository (`git-own.md`): a short message |
| Dreams | One commit per dream | `DREAM(<agent>): <summary>` |
| The app, through `tlon serve` | A saved context file (`context.save`); an undone commit (`context.revert`: `<agent>: undo “<subject>” (<short>)` plus a `Reverts: <sha>` trailer); a chat's change undone (`changes.undo`: `<agent>: undo “<label>” from chat` plus `Undo-of: <session>/<turn>/<path>`); settings (`<agent>: settings: <fields>`) | `<agent>: …`, always with an `Edited-in: tlon-app` trailer |
| tlon | The new home; creating, removing and registering agents; the home's `.gitignore`; a job edited from the app | `Create tlon home`, `<agent>: create agent`, `<agent>: remove agent`, `config: add <agent>`, `config: remove <agent>`, `Ignore files tlon writes`, `<agent>: edit <job> job (<fields>)` (no trailer) |

`context._by` sorts commits for the app: `dream` if the subject starts with `DREAM(`, `you` if it has the `Edited-in: tlon-app` trailer, else `agent`. `context.title` drops the agent's own prefix. `context._run_id` links a commit to the agent's run whose time span contains it (best effort).

## Safety rules the code relies on

- **After creation, context files and `CLAUDE.md` are only written by explicit edits.** Creation writes them: `tlon new` writes `AGENTS.md`, `MISSION.md` and `MEMORY.md` (`create.create`), and `home.ensure` writes the shared `USER.md` and dreaming skill if they're missing. After that, tlon's only writers are app requests: `context.save` (one file), `context.revert` (undoes a commit's changes to any file in the agent's folder, `Scope.own()`, or only to the `paths` given), and `context.undo_change` (through `changes.undo`). Loading an agent never writes to it: the Claude adapter puts `AGENTS.md` and the context files in `--append-system-prompt` (`Claude._context`) instead of writing a `CLAUDE.md`, and the workspace note is passed from tlon's own `prompts/` (`harnesses.workspace_prompt`). What tlon does create in an agent's folder is `outputs/` (`harnesses.prepare`, only with `workspace_prompt` on and none there) and `attachments/` (`attachments._folder`), each with a `.gitignore` of `*` written only if missing.
- **Settings saves commit only `agent.toml`.** `settings.save` rewrites only `description`, `[models] tau`, `context` and `workspace_prompt` (`settings.rewrite`), checks the result parses to exactly the intended change and loads (`manifest.load(root, text=…)`), and commits a temporary-index commit whose only write is `agent.toml`. It refuses a symlinked `agent.toml`, and a context entry outside the agent's folder unless it's a link inside the folder or was already listed (`settings._check`). Reading settings works for any agent; saving is Tau-only.
- **The models ask never writes the real `~/.tau`, with one gap.** `taumodels._ask` runs Tau with `TAU_OFFLINE=1` and `TAU_HOME` set to a temporary folder (`_scratch_home`): Tau's files and its `state` folder are copied, `sessions`, `logs` and `cache` start empty, and its other folders (extensions, prompts, themes) are links to the real ones, so a write into those would land in the real `~/.tau`. It only sends `get_state` and `get_available_models`, never `set_model`. Elsewhere `~/.tau` is written: harness processes save their own sessions there by design, and after a model or thinking switch in a chat, `chat._kept` puts `~/.tau/providers.json` back to its earlier bytes (or removes it if it didn't exist).
- **Some errors are scrubbed of paths; not all.** `server.scrub` replaces the agent's folder, your home folder and the tlon home with short names and any other absolute path with `…`. It's applied to a thread's file changes and undo (`server._changes`), settings (`_settings`), `tau/models`, and manifest errors from `server._agent`; `scrub_push` also removes remote URLs (which may hold a token) from push errors. `/raw`, `/dir` and `/image` say only what was asked; `Handler._answer` reports an `OSError` with only the file's name; `chat._tidy` and `_home_short` shorten harness errors to `~`. Errors that can still contain absolute paths today: context-file save, revert, diff and merge errors (`server._context` passes `context`'s messages through, which name the repository); the `start_run` timeout message (the log path); registry and manifest errors from `open_chat` and `agent_file`; `edit_job`; and `retry_run`.
- **Harness processes run in the agent's folder.** `cwd=agent.path` in `cli._interactive`, `cli._headless` and `Chat._spawn`; `--cwd` for Tau (`Tau._base`); `WorkingDirectory` in the plist (`launchd.plist`). The Tau models ask runs in the agent's folder with `?agent=`, else in the tlon home, or in `~` if that's missing (`server.tau_models`).
- **Claude Code agents run with full permissions.** `Claude.permission_mode` is `bypassPermissions`, passed on every Claude command line, in chats and unattended runs alike: nothing asks for approval.
- **The server only answers this Mac's user.** `make_server` binds `127.0.0.1`; `Handler._host_ok` rejects other `Host` headers (DNS rebinding); `_token_ok` compares the token with `hmac.compare_digest`. CORS is `*`: the token, not the origin, grants access. `serve.json` is written with mode 0600. `/image` refuses a token in `?token=` (header only) and never serves `.git`, `~/.ssh`, `~/.gnupg`, `~/Library` or Photos libraries (`images.under`). `/raw` and `/dir` check the path on the opened file descriptor, so a swapped link can't lead out (`attachments.open_inside`), and `/raw` sends HTML, XML and JavaScript with a `sandbox` CSP.
- **Tests isolate the tlon home; harness homes per module.** See [Testing](#testing).

### Environment variables

| Variable | Read by | Effect |
| --- | --- | --- |
| `TLON_HOME` | `paths.home` | The tlon home (default `~/.tlon`). |
| `TLON_LAUNCH_AGENTS_DIR` | `launchd.directory` | Where plists go (default `~/Library/LaunchAgents`). Also lets scheduling run off macOS (`launchd.require_macos`, `cli._sync_jobs`). |
| `TLON_SERVE_TOKEN` | `server.serve` | The API token, instead of a random one. |
| `TLON_IMAGE_HOME` | `images.user_home` | Replaces the home folder `/image` serves from (for tests); by default it comes from the user database, not `HOME`. |
| `TAU_HOME` | `harnesses.tau_home` | Tau's folder (default `~/.tau`): session files and `providers.json`. |
| `CLAUDE_CONFIG_DIR` | `Claude.session_file` | Claude Code's folder (default `~/.claude`). |

pi's session folder is hardcoded to `~/.pi/agent/sessions` (`Pi.session_file`).

## Testing

`tests/conftest.py` has one autouse fixture, `isolated`: it points `TLON_HOME` and `TLON_LAUNCH_AGENTS_DIR` at the test's temporary folder, sets a test git identity with `GIT_CONFIG_GLOBAL=/dev/null`, stubs `launchd.executable`, replaces `launchd._launchctl` with a recorder (the fixture returns its calls), and runs `home.ensure`. It doesn't touch `HOME` or `TAU_HOME`: that isolation is per module. `test_actions`, `test_attachments`, `test_changes`, `test_chat`, `test_commands`, `test_context`, `test_images`, `test_search`, `test_server` and `test_settings` set `HOME` to a temporary folder in some or all of their fixtures; `test_cli`, `test_folders`, `test_home`, `test_jobs`, `test_schedule`, `test_status` and `test_threads` don't. For Tau's folder, `test_chat` clears `TAU_HOME`, `PI_CODING_AGENT_DIR` and `CLAUDE_CONFIG_DIR`, `test_search` clears `TAU_HOME`, and `test_changes` and `test_settings` set it to a temporary folder. `test_images` sets `TLON_IMAGE_HOME`.

No test runs a real harness. They put a fake one first on `PATH`:

- `test_cli.fake_tau`: a shell script that records its argv, prints sample JSON events in print mode, and adds a session that `tau sessions` lists in interactive mode. Used by most CLI, job, status and action tests.
- `test_chat.FAKE_RPC` (`fake_rpc_tau`): a Python script that plays Tau's RPC mode (commands, events, slow starts, failures) for chat tests.
- `test_settings.FAKE_TAU`: plays `tau --mode rpc` and `tau providers` for the models ask, and can write to its `TAU_HOME` to prove the real one stays untouched.

Run the checks with uv:

```bash
uv run ruff check .
uv run pytest
uv run --group docs zensical build --strict --clean   # the docs, failing on any warning
```

## Extending

- **A harness**: one class in `harnesses.py` implementing `Harness`, added to `NAMES` and `ADAPTERS`. Command lines (`chat`, `run`, `resume`), output parsing (`final_text`, `usage`, `transcript`), and session files (`session_file`, `messages`; add a parser to `threads` if its format is new). Chat from apps also needs `rpc`, `rpc_events`, `commands`, `rpc_models` and `model_settings`, and `chat.Chat` assumes Tau's RPC protocol (`get_state`, `prompt`, `steer`, `abort`, `set_model`, …). Document it in [Concepts](concepts.md#harness) and the reference pages, and verify the flags against `<harness> --help` and one real run.
- **An API route**: add a `case` to `server.route` (GET), `post`, `put` or `patch`; raise `NotFound`, `BadRequest`, `Forbidden`, `HTTPError` or `Conflict` and let `Handler._answer` map them; scrub paths from messages; set the status in `post_status` if it isn't 200. Routes that don't answer JSON are dispatched before those: the SSE stream, `/raw` and `/image` in `Handler.do_GET`, uploads in `do_POST`, and `DELETE /chats/<id>` in `do_DELETE`. A route that commits should use `context`'s temp-index path and hold `context.WRITING`. Test it through the `api` fixtures in `tests/test_server.py` or `test_chat.py`, and document it in [`api.md`](reference/api.md).
- **A CLI command**: a subparser in `cli.parser` with `set_defaults(func=cmd_<name>)`, and a `cmd_<name>(args, extra) -> int`; raise `AgentError` for user errors. Test it with `cli.main([...])`, and document it in [`cli.md`](reference/cli.md) and the README's command table.
