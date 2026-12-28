# Local API

`tlon serve` runs a JSON API on your Mac, or on a [server](../guides/server.md), for apps such as tlon-app. It reads the same files as the CLI, so it shows the same agents, runs and jobs, and it lets apps [chat](#chat) with Tau agents, [attach files](#attachments) to messages, [act](#actions) (run a job now, retry or resume a run, pause and edit jobs), show, edit and undo changes to [context files](#context-files), and browse an agent's [SQLite databases](#databases), read-only.

```bash
tlon serve              # http://127.0.0.1:7777/api/v1
tlon serve --port 0     # any free port
tlon serve --max-upload 500   # allow attachments up to 500 MB (default 100)
```

## Starting it from an app

`tlon serve` prints one JSON line on stdout when it's ready, and writes the same to `~/.tlon/.cache/serve.json` (readable only by you):

```json
{"url": "http://127.0.0.1:7777/api/v1", "token": "…", "api": "v1", "pid": 4242}
```

An app can start `tlon serve --port 0` itself and read that line, or attach to a server that's already running by reading `serve.json`. Check that the pid is alive or call `GET /api/v1` first: a server that was killed with `kill -9` leaves a stale file. Stop it with SIGTERM or Ctrl-C; either one removes the file.

Set `TLON_SERVE_TOKEN` to choose the token instead of getting a random one.

[`tlon service install`](cli.md#tlon-service-action) keeps `tlon serve` running in the background, on macOS and Linux. For one on a server, an app reads `serve.json` over SSH and reaches the API through an SSH tunnel (`ssh -N -L`). See [Run on a server](../guides/server.md).

## Access

| Rule | Why |
| --- | --- |
| Listens on `127.0.0.1` only | Nothing else on the network can reach it. Paired phones have [another listener](#over-the-network), only while you have remote access on. |
| Every request needs the token: `Authorization: Bearer <token>`, or `?token=<token>` where headers can't be set (EventSource) | Other programs and websites can't read your agents. |
| Requests must be addressed to `127.0.0.1` or `localhost` (the `Host` header), with any port | Blocks DNS rebinding. Any port, because a client may reach the server through an SSH tunnel from another local port. |
| CORS allows any origin | The token grants access, not the origin; no cookies are used. |

Errors are JSON: `{"error": "…"}`, with status 400 (bad parameter or body), 401 (token), 403 (host, a file path outside the agent's folder, or an [image](#images-from-your-home-folder) that isn't served), 404 (unknown agent, job, run, session, tool call, chat or path), 409 (the job or conversation is busy, or a [context file](#context-files) changed under you), 411 (an upload without `Content-Length`), 413 (an upload or image over the size limit), 422 (a [database](#databases) SQLite can't read), 500, 502 (the harness failed to start or answer), or 503 (another git process holds the repository's `index.lock`, or `tlon serve` is stopping). Some errors add keys next to `error`, such as a context file's 409. Error messages never show your home folder or the tlon home: they read as `~` and `~/.tlon` (only whole paths: `/Users/alice` isn't shortened because your home is `/Users/al`). Errors about an agent show its folder as its name (`content-bot/agent.toml`), and tlon's own messages hide any other absolute path as `…`. Words that come from a harness or the `tlon` CLI (a chat's errors, a run that didn't start) keep paths outside your home folder, so the commands and URLs in them (`/login`, `https://…`) stay as written.

## Routes

Routes live under `/api/v1`; these are `GET`. [Create an agent](#create-an-agent) adds a `POST`, [Chat](#chat) adds `POST` and `DELETE` routes, [undoing what a chat changed](#undo-what-a-chat-changed) a `POST`, [Attachments](#attachments) a `POST` for uploads, [Actions](#actions) `POST` and `PATCH` routes, [Apps](#apps) `POST` routes, [renaming](#rename-a-conversation) a conversation or [marking it done](#mark-a-conversation-done) a `PATCH`, [Agent settings](#agent-settings) a `PUT` (or `PATCH`), [tlon's settings](#tlons-settings) a `PUT`, [Context files](#context-files) `POST` and `PUT` routes, [Databases](#databases) a `POST` for queries, [Backups](#backups) `PUT`, `POST` and `DELETE` routes, and [Remote access](#remote-access) all four. Times are ISO 8601 in UTC.

| Route | Returns |
| --- | --- |
| `/api/v1` | `{"name": "tlon", "api": "v1", "version": "0.1.0", "max_upload_bytes": 104857600, "home": "/Users/you/.tlon", "idle_limit_s": 1800}` (`home` is the tlon home folder this server reads; `idle_limit_s` is `--idle-limit` in seconds, 0 for never) |
| `/api/v1/server` | Which machine this is: `{"hostname": "myserver", "os": "linux", "home": "/home/alice", "version": "0.1.0"}`. `os` is `linux` or `darwin` (Python's `platform.system()`, lowercased); `home` is the home folder of the user running `tlon serve`, for showing paths as `~/…`; `version` is tlon's |
| `/api/v1/status` | Every agent, the same as `tlon status --json` |
| `/api/v1/agents/<name>` | One agent's status |
| `/api/v1/agents/<name>/home?since=2026-12-20T09:00:00Z` | What it [did, made and learned](#an-agents-home) lately, and [ideas](#ideas) for what to ask it |
| `/api/v1/agents/<name>/runs?limit=100` | Its runs, newest first (`limit` 1–1000) |
| `/api/v1/agents/<name>/threads` | Its conversations, newest first |
| `/api/v1/agents/<name>/files?path=MISSION.md` | One of its context files, or `skills/<skill>/SKILL.md`: `path`, `file`, `text`, `hash`, `editable`, `shared`, `link` (see [Context files](#context-files)) |
| `/api/v1/agents/<name>/context/auto?path=workspace.md` | Something it reads automatically: `path`, `source`, `file`, `text`, `hash`, `editable`, `link`; with `/dir`, a global skill's folder (see [What it reads automatically](#what-it-reads-automatically)) |
| `/api/v1/agents/<name>/context` | Its [context files and skills](#context-and-skills) with their last change, and its last dream |
| `/api/v1/agents/<name>/history?path=MEMORY.md&limit=50` | The [commits that changed one file](#history-of-a-file), newest first |
| `/api/v1/agents/<name>/commits?limit=20&by=dream&context=0` | [Commits that touch its files](#commits) (or, with `context=1`, its context files and skills), newest first |
| `/api/v1/agents/<name>/commits/<sha>` | [One commit's changes](#one-commit) to its files, with diffs |
| `/api/v1/agents/<name>/raw?path=attachments/2026-12-04/chart.png` | Any file in its folder, as bytes: see [Fetching files](#fetching-files) |
| `/api/v1/files/download?path=~/.tlon/agents/content-bot/outputs/report.pdf` | A file in any agent's folder, as a download: see [Downloading files](#downloading-files) |
| `/api/v1/agents/<name>/image?path=~/Downloads/chart.png` | An image from anywhere in your home folder, as bytes: see [Images from your home folder](#images-from-your-home-folder) |
| `/api/v1/agents/<name>/dir?path=drafts&offset=0` | The files and folders in one of its folders: see [Listing folders](#listing-folders) |
| `/api/v1/agents/<name>/paths?q=launch post&limit=50` | Files and folders to mention with `@` in a message: see [Paths to mention](#paths-to-mention) |
| `/api/v1/agents/<name>/apps` | Its [apps](#apps): pages and small servers to open, `{"apps": […]}` |
| `/api/v1/agents/<name>/data` | Its [databases](#databases); `data/<id>/tables`, `data/<id>/rows` and `data/<id>/download` browse one |
| `/api/v1/agents/<name>/settings` | Its [settings](#agent-settings) as tlon-app edits them: title, description, private, look, Tau model, context files, workspace prompt, subagents |
| `/api/v1/backups` | [Backups](#backups): where they go, and each agent's size, switch and last result |
| `/api/v1/remote` | [Remote access](#remote-access): whether it's on, and the paired devices |
| `/api/v1/settings` | [tlon's settings](#tlons-settings): the defaults for agents that don't set their own |
| `/api/v1/tau/models?agent=<name>&refresh=1` | [The models Tau can use](#taus-models), grouped by provider |
| `/api/v1/runs/<id>` | A run: summary, prompt, final reply and transcript from its log (`id` may be a prefix), and the [subagents](#subagents) its agent started while it ran |
| `/api/v1/threads/<session_id>?since=0&from_turn=0&steps=1` | A conversation as the harness saved it, as turns and as steps (`steps=0` leaves the steps out; `to_turn` and `around_turn` send [part of the turns](#opening-a-conversation-at-a-turn)) |
| `/api/v1/threads/<session_id>/subagents` | The conversation's [subagents](#subagents): `{"subagents": […]}` |
| `/api/v1/threads/<session_id>/subagents/<id>` | One [subagent's](#subagents) summary and its conversation as turns |
| `/api/v1/threads/<session_id>/calls/<call_id>` | One tool call of it, with its whole arguments and output |
| `/api/v1/threads/<session_id>/files?path=&turn=&scope=turn` | [One file's change](#one-files-change) in a turn, or (`scope=chat`) in the whole conversation |
| `/api/v1/threads/<session_id>/turns/<n>/learned` | [What a turn changed in its context](#what-a-turn-learned): context files and skills, and the commit it made |
| `/api/v1/search?q=…&group=message&limit=20&offset=0` | [Search](#search) every conversation tlon started |

### Agent status

The objects `tlon status --json` prints: `name` (the id: it never changes), `title` (the name to show: `title` in agent.toml, else `name`; see [renaming](#save-the-settings)), `path`, `description`, `harness`, `chat` (whether apps can [chat](#chat) with it: `true` for Tau and Claude Code agents), `model`, `last_model`, `health` (`invalid`, `running`, `failing`, `attention`, `new` or `ok`), `problems`, `last_run`, `recent_runs`, `week` (`runs`, `failed`, `tokens`, `cost_usd`), `jobs`, `paused`, `git`, `context`, `workspace_prompt` (whether tlon adds its [workspace guide](../guides/context.md#added-automatically); it isn't in `context`) and `skills`: `{"name": "dreaming", "link": "../../../../shared/skills/dreaming", "shared_by": ["reading-buddy"]}` for each, where `link` is where a linked skill's folder points (`null` if it isn't a link) and `shared_by` names the other agents whose skill is the same folder, so an editor can warn that a change reaches them too ([a skill's files](#a-skills-files)). See [`tlon status`](cli.md#tlon-status-name) for what health means.

`paused` is `true` when the agent has jobs and every one is [paused](#pause-and-resume-jobs). Each job:

```json
{"name": "dream", "schedule": "daily 07:00", "prompt": "Dream: follow the dreaming skill…",
 "retries": 1, "paused": false, "state": "scheduled", "next_run": "2026-12-08T07:00:00+01:00",
 "last_run": {"…": "a run summary"}}
```

`state` is `scheduled`, `not scheduled`, `out of date` (run `tlon schedule`) or `unknown`. `next_run` is when its time comes next, even while it's paused (that run is then skipped).

Three more keys, which an agent whose `agent.toml` doesn't load (`invalid`) has too:

```json
{"look": {"color": "yellow", "shape": "pebble", "top": "party hat", "extra": "book"},
 "look_saved": true, "has_mission": false}
```

- `look` is how to draw the agent: always all four [parts](agent-toml.md#look), the saved ones over the ones tlon works out from its name and description. The `eyes`, `mouth` and `hands` of an older look are there too, as saved, if its `agent.toml` has them; don't count on them. `look_saved` says whether its `agent.toml` has a `[look]` with any part. For an invalid agent, it's the saved look if that can still be read, else the worked-out one. A part can be one your app doesn't know: draw another in its place.
- `has_mission` is `false` while `MISSION.md` is still what `tlon new` writes without a mission (comments and the heading don't count), and `null` when the agent has no `MISSION.md` to read.

### An agent's Home

`GET /api/v1/agents/<name>/home?since=2026-12-20T09:00:00Z` is a short summary for an agent's front page. `since` is optional: ISO 8601 (UTC if it has no offset), 7 days ago by default. Anything else is a 400.

```json
{"since": "2026-12-20T09:00:00+00:00", "hatched": "2026-12-02T10:15:00+00:00", "conversations": 61,
 "did": [{"kind": "run", "title": "Daily posts", "at": "2026-12-24T08:12:00+00:00", "ok": true,
          "run_id": "6ac80897-…", "session_id": "6ac80897-…", "sha": null, "summary": "Scheduled 2 posts for today."},
         {"kind": "dream", "title": "Dream", "at": "2026-12-24T07:03:00+00:00", "ok": true,
          "run_id": "1f3c9a2b-…", "session_id": "1f3c9a2b-…", "sha": "5e1f2a0…", "summary": "Tidied MEMORY.md."}],
 "made": [{"kind": "file", "title": "launch-chart.png", "path": "outputs/launch-chart.png", "app": null, "at": "2026-12-23T16:40:00+00:00"},
          {"kind": "app", "title": "Finance dashboard", "path": null, "app": "dashboard", "at": "2026-12-19T11:02:00+00:00"}],
 "learned": [{"text": "charts do better than screenshots", "at": "2026-12-22T18:30:00+00:00", "sha": "a1b2c3d…",
              "file": "MEMORY.md", "by": "agent"}],
 "ideas": {"on": true, "making": false, "error": null, "source": "agent", "at": "2026-12-24T08:12:00+00:00",
           "items": [{"id": "a1b2c3d4", "prompt": "Plan next week's posts",
                      "reason": "Nothing is scheduled after Thursday."}]}}
```

- `hatched` is when its `agent.toml` was added to git, `null` if it isn't in git. `conversations` counts what [`/threads`](#threads) lists.
- `did` is what finished since `since`, newest first, 5 at most. `kind` is `dream` (the `dream` job), `run` (any other job or prompt) or `chat`. A run, its automatic retries and its resumes are one row: the last of them. Left out: what's still running or about to be retried, runs you stopped, runs that never recorded an end, and chats opened without sending a message. `title` is the conversation's title if you set one, else the job's name (`daily-posts` is "Daily posts"), else the conversation's own title. `sha` is the commit a dream made ([`/commits/<sha>`](#one-commit) shows it), `null` if it made none and for other kinds. `summary` is the first line of the final reply, up to 200 characters, `null` if it ended without one.
- `made` is the newest files it made that are still in its folder, and its [apps](#apps), 5 at most, whatever `since` says. A file counts when the agent wrote or edited it with its write or edit tool, or when a reply links to it and it changed during that run (a plot a script saved). Left out: context files, skills, `agent.toml`, uploads, hidden files, and an app's own files. An app's `at` is when its page changed, or the newest file its command names, `null` if it names none (then it comes last); a page that doesn't exist yet is left out. tlon looks at the end (1 MB) of the 60 newest conversations.
- `learned` is the commits of the last 30 days to its context files and skills, by the agent or a dream (`by`), newest first, 5 at most. `text` is the subject without the agent's prefix, `file` the file it changed most. Edits you made from the app aren't there. In the tlon home, where agents share a repository, only commits that start with the agent's name count; in an agent's own repository, every commit but the app's does, so one you typed in a terminal does too.

A part that can't be worked out is `[]` (or `null`), never an error; so are `made` and `learned` (and `ideas`, `null`) for an agent whose `agent.toml` doesn't load.

### Ideas

`ideas` in [an agent's Home](#an-agents-home) is up to three things you could ask it next. An app shows them as "Want me to…" suggestions: picking one only puts its `prompt` in the message box. Nothing is ever sent or done by itself. [The guide](../guides/everyday.md#let-an-agent-suggest-what-to-ask) says where they come from.

- `on` is the agent's switch, [`ideas`](agent-toml.md#top-level-keys) in `agent.toml`. When it's `false`, `items` is empty: hide the whole section.
- `items` has 0 to 3, best first. `prompt` is one line of at most 120 characters, worded as you asking the agent. `reason` is one line of at most 140, and may be `""`. Both are the agent's own words: show them as plain text, never as Markdown.
- `source` is `agent`, or `ready` for ready-made ones, which tlon works out from facts (no mission yet, a failed job, changes not in git, …) while the agent has none to show; there's nearly always at least one. `at` is when the agent wrote them, `null` for ready-made ones. The agent's are shown for 7 days.
- `making` is `true` while a "New ideas" run is going. `error` says in one line why the last one failed; it's `null` again once a later one works or a job leaves ideas.

| Request | What it does |
| --- | --- |
| `POST /api/v1/agents/<name>/ideas` `{}` | Starts a "New ideas" run, as [`tlon run <name> --ideas`](cli.md#tlon-run-name-ideas), and answers the `ideas` object with `making: true` (202). It takes 5 minutes at most; read Home again to see the result. 409 `busy` if one is going already, 409 `off` if the switch is off. |
| `POST /api/v1/agents/<name>/ideas/<id>/used` `{}` | Takes that idea away on every device, and keeps the same prompt from coming back (the last 20 used are remembered). Answers the `ideas` object. An id that's gone already is fine. Send it after a message that began from the idea was sent, edited or not, never when it's only picked. |

[Paired phones](#over-the-network) can use both.

A "New ideas" run isn't a conversation or the agent's work. It's left out of `/threads`, `/runs`, search, Home's other parts, and the agent's `health`, `problems`, `last_run` and `recent_runs`; it never keeps a job from starting. Only its tokens and cost count, in the agent's `week`. `tlon runs` lists it, as `ideas`.

### A run summary

```json
{
  "run_id": "6ac80897-…", "kind": "dream", "job": "dream", "mode": "run", "retry": false, "retrying": false,
  "harness": "claude", "started_at": "…", "ended_at": "…", "duration_s": 38,
  "exit_code": 0, "status": "ok", "log": "/Users/you/.tlon/logs/content-bot/6ac80897-….jsonl",
  "trigger": "catch-up", "scheduled_for": "2026-12-05T06:00:00+00:00",
  "usage": {"model": "claude-opus-5-5", "tokens": 480532, "cost_usd": 0.4647}
}
```

`status` is `ok`, `failed`, `stopped` (Ctrl-C), `running`, or `lost`: no end was recorded and the process that would record it is gone (killed, or the Mac restarted, even if another process now has its pid), or 12 hours have passed. A lost run doesn't block run now, retry or resume. Automatic retries have `"retry": true`, resumes have `resumed_from`, and runs started by [retrying](#actions) one have `retry_of`. A failed run that an automatic retry followed has `retried_by` (the retry's id). `retrying` is `true` while a failed run waits for its automatic retry (the 30 seconds before it starts): its job hasn't failed for good yet, so an app can hold off saying so until the last attempt ends. `trigger` says what started a scheduled run: `schedule` at the job's time, or `catch-up` when it ran late for a time missed while the machine was off ([When the machine was off](../guides/jobs.md#when-the-machine-was-off)); `scheduled_for` is the time it ran for. Both are `null` for runs started any other way (and for scheduled runs recorded before tlon kept them). `/runs/<id>` adds `agent`, `prompt`, `session_id`, `final_text`, `transcript`, and:

- `stderr`: the end of what the run itself wrote to stderr (last 4,000 characters, `""` if none). Runs started from the API have their own file (`logs/<agent>/<run_id>.err.log`, which their automatic retries add to); a scheduled job's runs share `logs/<agent>/<job>.err.log`, with a line for each start that was skipped (paused, or not due) and one before each catch-up. Either way a run gets only its own part: from its `<agent>: run <id> started` line to the next run's (or skipped or catch-up start's) line. A shared file without that line (trimmed, or a run from before tlon wrote it) gives `""`.
- `transcript`: the run's steps from its log, `{"kind": "user" | "text" | "thinking" | "tool" | "result" | "error", "text", "name"}` (`name`: the tool, for `tool` and `result`). A model call the harness gave up on (Tau and pi end it with `stopReason: "error"`) is an `error` step with its message.
- `error`: for a failed run, why, in one line: its last error step, else the last line of `stderr` that isn't tlon's own bookkeeping (run started, resuming, exited, skipped while paused), else tlon's "<harness> exited with N", else `exit N`. `null` otherwise.
- `retries`: the automatic retries that followed it (run summaries, in order), so an app can say "retry 1 of 1 failed too".
- `attempt`: which attempt this is: 1 for a run, 2 for its first automatic retry, and so on. The last retry's `retries` is empty, so `attempt - 1` says how many retries came before it.

### Threads

A thread is one harness session. A run, its automatic retries and any later `tlon resume` continue the same session, so they're one thread. A chat is a thread on its own.

`/agents/<name>/threads` lists them:

```json
[{"session_id": "e7bedbcc…", "harness": "tau", "title": "Post ideas for today",
  "title_is_custom": false, "title_source": "model", "kinds": ["chat"], "runs": 1,
  "started_at": "…", "last_at": "…", "last_status": "ok",
  "state": "turn", "state_at": "2026-12-28T10:00:00.000+00:00",
  "last": {"kind": "reply", "text": "Two drafts, one for each…",
           "at": "2026-12-28T10:00:00.000+00:00"}}]
```

Every conversation in the run history is listed, however old, except a chat from an app that hasn't sent a message yet: opening a chat, or switching its model, doesn't make a conversation. It's listed (and searched) from its first message on; until then, and if it's left before that, it isn't. `title` is the one you [set](#rename-a-conversation) (`title_is_custom: true`), else its automatic title. `title_source` says where the title came from:

| `title_source` | The title is |
| --- | --- |
| `custom` | The one you [set](#rename-a-conversation) |
| `model` | The name Tau gave the session after its first message, with the session's model ([automatic titles](#automatic-titles)) |
| `prompt` | The first line of the first run's prompt |
| `message` | The first line of its first message (a chat has no prompt), or its first attachment's name. A Claude Code model switch saved as `/model <id>` isn't a message here. |
| `job` | The job's name, else the mode (`chat`, `run`): there's nothing else yet |

#### Working, your turn, done

`state` says whether a conversation still expects something from you:

| `state` | Meaning | `state_at` |
| --- | --- | --- |
| `working` | The agent is replying, or its subagents are still at work | When this turn began |
| `turn` | Your turn: the agent's last turn ended, and you haven't said you're done | When it ended |
| `done` | You [said you're done](#mark-a-conversation-done) | When you said so |
| `null` | You never wrote in it: a job, a one-off run or their retries | `null` |

`last` is how the agent's last turn ended, for `turn` only (`null` otherwise): `kind` is `reply`, `failed` or `stopped`, and `text` the start of its last words (or why it failed), up to 140 characters on one line, without Markdown or your folders' paths. It can be `""`.

- Sending a message makes a done conversation active again, from an app or a terminal (`tlon chat`, `tlon resume`), in any harness. Nothing else does: not opening or reading it, leaving it, switching its model, `/compact`, `/reload` or renaming it. So don't work it out from `last_at`, which those can move.
- A job's conversation counts once you write in it, or keep it as active.
- If the harness or tlon stops in the middle of a reply, it's your turn, with `kind: "stopped"`. A terminal's reply counts as `working` while its process runs and its session file has changed in the last 30 minutes.
- The first time (there's no `active.json` yet), conversations that ended more than 24 hours ago count as done, the others as active. That's decided once: they don't become done with time.

`unread` says whether you've yet to read how that turn ended. It's `true` or `false`, and only a `turn` can be `true`: an active conversation you've read stays active.

- An app says [when you've read a conversation](#mark-a-conversation-read-or-unread). Saying you're done reads it too.
- In a terminal (`tlon chat`, `tlon resume`), you've read a reply once you leave after it.
- The first time (there's no `read.json` yet), everything that has ended counts as read.

An older tlon has no `state`, or no `unread`.

`/threads/<session_id>` returns the conversation, read from the harness's own session file, grouped into turns:

```json
{
  "session_id": "e7bedbcc…", "agent": "content-bot", "harness": "tau",
  "title": "Post ideas for today", "title_is_custom": false, "title_source": "model",
  "file": "/Users/you/.tau/sessions/…/e7bedbcc….jsonl",
  "runs": ["…run summaries, oldest first…"],
  "live": false,
  "turn_total": 3, "from_turn": 0, "to_turn": 3, "turns": ["…turns, oldest first…"],
  "total": 107, "since": 0, "steps": ["…the same conversation as a flat list…"],
  "subagents": ["…its subagents' summaries, oldest first…"]
}
```

`subagents` lists every [subagent](#subagents) the conversation started (empty when none, or for a harness without them).

#### Turns

A turn is one message you sent and everything the agent did about it:

```json
{
  "index": 0, "id": "1ab5…", "status": "done",
  "started_at": "2026-12-04T19:00:00+00:00", "ended_at": "2026-12-04T19:01:42+00:00",
  "user": {"text": "Tidy the mission", "at": "…", "id": "1ab5…", "attachments": []},
  "work": [
    {"type": "thinking", "text": "Let me look.", "duration_s": 12, "at": "…", "id": "…"},
    {"type": "tool", "call_id": "call_8f…", "name": "bash", "kind": "shell",
     "title": "Checking the repo", "args": {"command": "git status", "description": "Checking the repo"},
     "status": "ok", "exit_code": 0, "duration_s": 0.8, "output": "clean", "at": "…", "ended_at": "…", "id": "…"},
    {"type": "text", "text": "Found it, editing.", "at": "…", "id": "…"},
    {"type": "tool", "call_id": "call_9a…", "name": "edit", "kind": "edit", "title": "Edited MISSION.md",
     "path": "MISSION.md", "added": 2, "removed": 1, "diff": "@@ -1,2 +1,3 @@\n a\n-b\n+c\n+d",
     "change": "edited", "status": "ok", "duration_s": 3, "output": "Successfully replaced 1 block(s).", "…": "…"},
    {"type": "steer", "text": "also check the README", "at": "…", "id": "…", "attachments": []}
  ],
  "reply": {"text": "Done: **tidied**.", "at": "…", "id": "…", "tokens": 6200, "cost_usd": 0.07, "model": "gpt-5.5"},
  "error": null,
  "usage": {"model": "gpt-5.5", "tokens": 6200, "cost_usd": 0.07},
  "summary": {"tool_calls": 2, "failed": 0, "steers": 1, "stopped": false, "elapsed_s": 102, "thinking_s": 12},
  "files": [{"path": "MISSION.md", "display": "MISSION.md", "change": "edited",
             "context": true, "added": 2, "removed": 1, "rewritten": false}]
}
```

| Field | Means |
| --- | --- |
| `user` | Your message: `text` (markdown, without the attachment list), `at`, `attachments` (see [Attachments in messages](#attachments-in-messages)), and `images` when it carried pasted images. `null` for steps before your first message. |
| `work` | What the agent did, in order: `thinking` (with `duration_s`, the model call's time, on the call's first thinking only; cut at 4,000 characters), `text` (notes written between tool calls), `tool` calls, and `steer` (a message you sent while it worked). Messages, notes and replies are never cut. Models stream thinking and text in pieces, sometimes interleaved: between two tool calls of one model call, its thinking is one item and its text another, thinking first. |
| `reply` | The agent's final answer: the last note of a finished turn, when no tool call came after it. `tokens` and `cost_usd` are the whole turn's. `null` while it runs, and for stopped or failed turns. |
| `status` | `done`, `running` (the last turn of a live conversation), `stopped` (you stopped it, or its run ended mid-turn) or `error` (the model call failed; `error` says why). A failed call that the harness retried in the same turn (Tau does after compacting an overflowing context, or on another route) doesn't fail the turn. A message the agent didn't work on, followed by another one, is `done` with empty `work`: a slash command such as `/compact`, or a shell command's output you added to the context. |
| `summary` | For the folded line: `tool_calls`, `failed`, `steers`, `stopped`, `elapsed_s` (from your message to the turn's last step) and `thinking_s` (all its thinking). |
| `files` | Files it wrote or edited in the turn with a write or edit tool (not through the shell), one entry per file however the agent spelled its path. `path` is relative to the agent's folder (a context file or skill file reached through a link, like the shared `USER.md`, by the name the agent knows it by), else `~/…` (or just the file's name outside your home folder); never an absolute path. `display` is the short name to show (`USER.md`). `change` is `new` or `edited`; `context` is `true` for one of the agent's [context files](#context-files) or a file in one of its skills; `added` and `removed` are the turn's net change to the file in lines (`null` for images and binary files), a quick count (the [file route](#one-files-change) is the checked one); `rewritten` is `true` when a write replaced content tlon can't know, so `added` is the file's line count. See [Files a conversation changed](#files-a-conversation-changed). |

A tool call:

| Field | Means |
| --- | --- |
| `call_id`, `name` | The harness's id for the call and the tool's name |
| `kind` | `shell`, `read`, `write`, `edit`, `search`, `web` or `other`, for its icon |
| `title` | The call's `description` argument when it has one (Tau's bash always does), else a verb and its target: "Read MISSION.md", "Edited notes/x.md", "Wrote …", "Searched …", "Ran …" |
| `args` | Its arguments; strings over 2,000 characters are cut and `args_truncated` is `true` |
| `path` | The file a read, write or edit works on, relative to the agent's folder when inside it |
| `status` | `ok`, `error` (the tool failed, or a shell command exited non-zero), `running`, or `stopped` (it never finished, or stopping the agent cancelled it; not counted in `failed`) |
| `exit_code` | Shell calls only |
| `duration_s` | How long it ran: the harness's own figure when it records one (Tau's bash, pi), else the time from the model's request to the result, approximate when calls ran in parallel |
| `output` | What it returned, as text. Over 4,000 characters it's cut to its first 1,000 and last 3,000, with `output_truncated: true` and `output_chars`; `/threads/<session_id>/calls/<call_id>` returns it whole. `full_output_path` is where the harness saved an output too long for its own record. |
| `lines` | Reads: the lines it returned |
| `image` | Reads of an image: `{"mime_type": "image/png"}` (the picture itself isn't included) |
| `added`, `removed`, `diff`, `diff_truncated` | Edits: lines added and removed, and the change as unified diff lines (`@@`, ` `, `-`, `+`), cut like `output` with `diff_truncated: true` when it's long. Once the edit worked, the diff is the one the harness saved with the result (Tau's `patch`, Claude Code's `structuredPatch`), with the file's own line numbers and context; before that (a running call, or a harness that saves none) it's computed from the edit's old and new text, so its `@@` line numbers count from the snippet. Writes: `added` is the file's line count. |
| `change` | Writes and edits that worked: `new` or `edited`. Claude Code says which; for other harnesses a write is `new` unless the conversation touched that file before. |

A message you send while the agent is working is a steer: it's in the turn's `work`, not a new turn. tlon tells them apart from the session: a message that comes after the agent's first step and before its final answer, with no new tlon run starting in between, is a steer.

#### Compactions

When the harness compacts the conversation (Tau and pi save it in the session: [`/compact`](#chat-commands), or Tau on its own when the context fills up), the model reads a summary instead of the messages before it; you still see them. The thread shows where it happened:

- Between turns (the usual case: `/compact` while the agent is idle), it's a turn of its own, with `kind: "compaction"`, an empty `work`, `user` and `reply` `null`, and status `done`. Other turns have no `kind`. Its `id` is the compaction's entry id; `started_at` and `ended_at` are when it happened.

  ```json
  {"index": 4, "kind": "compaction", "id": "f924…", "status": "done",
   "started_at": "2026-12-04T19:20:00+00:00", "ended_at": "2026-12-04T19:20:00+00:00",
   "compaction": {"summary": "## Goal\n…", "tokens_before": 118000},
   "user": null, "work": [], "reply": null, "error": null, "files": [],
   "usage": {"model": null, "tokens": 0, "cost_usd": 0.0}, "summary": {"tool_calls": 0, "…": "…"}}
  ```

  The summary is under `compaction`, since a turn's `summary` is its folded line. `tokens_before` (the context before compacting) is `null` when the harness didn't save it.
- In the middle of a turn, it's an item of the turn's `work`: `{"type": "compaction", "summary": "…", "tokens_before": 9000, "at": "…", "id": "…"}`. That's where Tau's own compaction goes: a model call fails because the context overflowed, Tau compacts, and retries, so the turn goes on (the failed call doesn't fail it). A compaction right after a turn that failed is in that turn too.

The flat `steps` list leaves compactions out.

To follow a live conversation, pass `from_turn` set to the `index` of the last turn you have: finished turns don't change, so only that turn and newer ones come back. Add `steps=0` if you only show turns: `steps` is then empty (`total` still counts them), so each refetch stays small. Both `turns` and `steps` are recomputed from the session file each time; it's parsed once per change.

#### Opening a conversation at a turn

A [search](#search) result says which turn it's in (`turn`, the turn's `index`). To open the conversation there, ask for the turns around it:

```text
GET /api/v1/threads/e7bedbcc…?around_turn=7&steps=0
```

That sends turns 5 to 9 (two before and two after, fewer at either end), with `from_turn: 5` and `to_turn: 10` (the turn after the last one sent; `turn_total` says how many there are). Load earlier turns with `?from_turn=0&to_turn=5`, and later ones with `?from_turn=10`. The result's `item_id` is the `id` of the matching message, note or reply in that turn (for a tool call, use `call_id`), so you can scroll to it.

`to_turn` works on its own too: `?from_turn=2&to_turn=4` sends turns 2 and 3.

#### Steps

`steps` is the same conversation as a flat list, for simple views and older clients:

```json
{"kind": "tool", "name": "read", "text": "{\"path\": \"…\"}", "id": "6dc4….0", "at": "…",
 "call_id": "call_8f…", "args": {"path": "…"}, "title": "Read MISSION.md", "tool": "read"}
```

| Step `kind` | `text` |
| --- | --- |
| `user` | A message you (or the run's prompt) sent |
| `text` | The agent's reply |
| `thinking` | Its reasoning, when the model shares it |
| `tool` | A tool call; `name` is the tool, `text` its input as JSON. Also `call_id`, `args`, `title` and `tool` (the call's `kind`). |
| `result` | What the tool returned; `name` is the tool. Also `call_id`, `is_error`, `duration_s` and, for shell calls, `exit_code`. |
| `error` | An error the harness recorded |

Long text is cut at 4,000 characters (`truncated: true`); the session file has all of it. To follow a live conversation with steps, poll with `since` set to the `total` you already have: only newer steps come back. Use each run's `started_at` to mark where it begins.

#### Attachments in messages

Files you attach are saved in the agent's folder and their paths are added to the end of the message the agent gets, so it can read them:

```text
What's in this chart?

Attached files:
- attachments/2026-12-04/chart.png
```

To send one, [upload the file](#attachments) and pass its `path` in the message's `attachments`. Turns show that message as `"text": "What's in this chart?"` with `"attachments": [{"path": "attachments/2026-12-04/chart.png", "name": "chart.png", "kind": "image"}]` (`kind` is `image` or `file`). A thread's title leaves the list out too.

#### Where sessions come from

Sessions can branch (an edited or retried message starts a new one). The thread follows the current branch: from the newest message back through its parents. Claude Code's subagent work, the context it injects, compaction summaries and local commands' output aren't shown; a slash command you ran reads as `/name args`. Results of its parallel tool calls are kept even when the session files them on a side branch.

Where each harness keeps sessions:

| Harness | Session file |
| --- | --- |
| Tau | `~/.tau/sessions/<folder>/<session_id>.jsonl` |
| pi | `~/.pi/agent/sessions/<folder>/<time>_<session_id>.jsonl` |
| Claude Code | `~/.claude/projects/<folder>/<session_id>.jsonl` (`$CLAUDE_CONFIG_DIR` if set) |

Only sessions that a tlon run recorded are served. A Tau chat started with `tlon chat` gets its session id when it ends, so it doesn't have a thread while it's open; a chat started from an app has one from the start. If the harness deleted the file, `file` is `null` and `turns` and `steps` are empty.

### Files a conversation changed

A turn's `files` list what the agent wrote or edited. These routes show each change as a diff, say what the agent learned (its context files and skills), and undo one of those changes.

tlon works the changes out from the session, which keeps every `write` and `edit` call, from two directions:

- **Backwards** from the file on disk: each edit undone (its new text back to its old text, which must be found exactly once; else the diff the harness saved with the result, checked line by line). What a file held before a write can't be worked out backwards.
- **Forwards** from an anchor: a write's content; the file's absence when the conversation created it; or git's copy of the file at the last commit before the turn that first touched it. Each edit is applied as Tau applies it.

Git's copy at the last commit before a turn (strictly before the second it started: git keeps whole seconds, so a commit in that second may be the turn's own), and the agent's own commit of the file during the turn, are checked too. So:

- **A write that made the file**: the harness said it created it, or git shows the file wasn't in the last commit before the turn. `created: true`, and its diff is all added lines. Tau's write says neither, and the agent never reads its context files before rewriting them, so a write over a file tlon can't place in git (no repository, or ignored) is never taken for a creation.
- **A write over a file** shows what it replaced when tlon knows it: from earlier calls, or git's copy (`basis: "git"`). Else `rewritten: true`: there's no line diff, and `added` is the file's line count. Show the file instead.
- **`exact: true`** only when the change's start is confirmed: the file's absence before it was created, or two of these agree: backwards from the file now, forwards from an anchor, git's copy before the turn, or (for a turn of edits) the edits applied to git's copy giving what the agent committed in the turn. Its end is then the turn's calls applied to that start; for the whole chat it must also be the file now. Anything else is `exact: false`: the diff is the best tlon has (`basis`), or the agent's own edits as the harness saved them, joined (`basis: "saved"`).
- **Line endings.** Tau reads a file with universal newlines and writes it back with `\n`, so any Tau edit turns `\r\n` into `\n`. Worked out backwards, the file before an edit has `\n` (tlon can't know it had `\r\n`); from git it has what git has. Either way a turn that edited a file with `\r` in it is never `exact`. A file with `\r` in it now was changed outside the chat since.
- **What's left.** Two directions can agree by chance (an outside change that the agent's edits, applied forwards, happen to fit), and git's copy is only as recent as the last commit: a change you didn't commit before the turn, then undone, isn't seen.

Files are read up to 1 MB. Images (by extension) and binary files have no diff. A file reached through a link out of the agent's folder, or a hard link, isn't read (403 `outside`), except the context files and skill files themselves, which are read at their real path. A skill is a folder in the skills folder with a `SKILL.md`; a file is in it when its real path is in the skill folder's real path, so a link inside a skill to another agent's file isn't a skill file.

#### One file's change

`GET /api/v1/threads/<session_id>/files?path=drafts/post/x.json&turn=3&scope=turn`

`path` is the file as a turn's `files` names it (relative to the agent's folder, `~/…`, or an absolute path inside it). `scope=turn` (the default) is the change turn `turn` made: from the file before the turn's first call to it, to after its last. `scope=chat` is the whole conversation's: from before its first call to the file now (`turn` is then optional). `turn` is a whole number.

```json
{"path": "drafts/post/x.json", "display": "drafts/post/x.json", "scope": "turn", "turn": 3,
 "context": false, "kind": "text", "created": false, "rewritten": false, "exact": true,
 "basis": "states", "edits": 1, "added": 1, "removed": 1,
 "diff": ["@@ -1,4 +1,4 @@", " {", "   \"text\": \"hello\",", "-  \"at\": \"9am\"",
          "+  \"at\": \"10am\"", " }"],
 "diff_truncated": false,
 "after_text": "{\n  \"text\": \"hello\",\n  \"at\": \"10am\"\n}\n",
 "token": "3f1c…"}
```

| Field | Means |
| --- | --- |
| `path`, `display` | As in a turn's [`files`](#turns): never an absolute path |
| `context` | One of the agent's context files, or a file in one of its skills |
| `kind` | `text`, `image` or `binary` (images and binary files have no diff) |
| `created` | The scope made the file (it didn't exist before) |
| `rewritten` | A write replaced content tlon can't know: no line diff |
| `exact` | Both ends of the change are confirmed (see above). `false`: the diff is tlon's best guess |
| `basis` | Where the diff comes from: `states` (the file's states), `git` (git's copy of what a write replaced, unconfirmed), `saved` (the agent's own edits as the harness saved them), `none` (`rewritten`) |
| `edits` | The write and edit calls to the file in the scope |
| `added`, `removed` | Lines, from the diff (`rewritten`: the file's lines, and 0) |
| `diff`, `diff_truncated` | Unified diff lines from the first `@@` (no `---`/`+++`), at most 4,000 |
| `after_text` | The file's text after the scope (the file now, for `scope=chat`), or `null` for images, binary files, files over 1 MB, or when it isn't known |
| `token` | What an [undo](#undo-what-a-chat-changed) of this change must send back: a hash of the whole before and after (not the cut `diff`), the path and the turn |

#### What a turn learned

`GET /api/v1/threads/<session_id>/turns/<n>/learned` is the turn's changes to the agent's context files and skills (turn `n`'s `files` with `context: true`), each as above with `scope=turn`, and the commits the agent made of them:

```json
{"turn": 6, "summary": "record that quote posts need the quote attached",
 "files": [{"path": "MEMORY.md", "display": "MEMORY.md", "context": true, "skill": null,
            "kind": "text", "tracked": true, "created": false, "rewritten": false,
            "exact": true, "basis": "states", "edits": 1, "added": 1, "removed": 0,
            "diff": ["@@ -12,6 +12,7 @@", "…"], "diff_truncated": false, "token": "9b0e…"}],
 "commits": [{"sha": "e24adf2…", "short": "e24adf2",
              "subject": "content-bot: record that quote posts need the quote attached"}]}
```

`skill` is the skill's folder name for a file in a skill. `tracked` is `true` when the file is in a git repository and git doesn't ignore it: an undo of an untracked file isn't committed, so it has no redo (confirm first). `commits` are the agent's own commits (subject `<name>: …`; not a dream's, not another agent's) that changed any of these files and were authored from the turn's start (in whole seconds, as git keeps them) to two minutes after its end, oldest first; `summary` is the first one's subject without the `<name>: ` prefix, or `null` when there's none. A turn that changed no context has `files: []`, `commits: []` and `summary: null`.

#### Undo what a chat changed

`POST /api/v1/threads/<session_id>/files/undo` with `{"path": "MEMORY.md", "turn": 6, "token": "9b0e…"}` (and `"push": true` to push after) takes turn 6's change out of one context file or skill file, in a new commit. `token` is the one [`/files`](#one-files-change) or [`/learned`](#what-a-turn-learned) gave for that change: if the change now reads differently (the turn went on, or the file was rewritten since), it's a 409 `changed`, so the undo is always of what you showed. When the `diff` was cut (`diff_truncated`), the undo is still of the whole change the token covers.

- If the file is still as the turn left it, tlon writes it back as it was before the turn.
- Otherwise (later turns, or later commits, changed it), it takes out only the turn's change, keeping the rest, with a 3-way merge (`git merge-file`). If they changed the same lines, it's a 409 `conflict` and nothing is written.

Only an `exact` change can be undone, never while its turn is running, and never twice: the undo commit carries an `Undo-of: <session_id>/<turn>/<path>` trailer, and while that commit stands (no later commit reverted it) another undo of the same change is a 409 `already_undone`, even if the file now reads differently. An undo never deletes a context file or a skill's `SKILL.md` (409 `would_delete`), and never writes outside the agent's folder except to the real file of a context file or skill.

The commit is made like a [save](#save-a-file)'s (it waits for `index.lock`, never deletes it, and never touches other work in the repository), changes only that file, and is `by: "you"`: `<name>: undo “<summary>” from chat`, where `<summary>` is the turn's [summary](#what-a-turn-learned) for that file, or the file's path when it made no commit.

```json
{"sha": "4f0c2a1…", "short": "4f0c2a1", "path": "MEMORY.md", "pushed": false, "push_error": null}
```

To redo it, [undo the undo](#undo-a-change): `POST /agents/<name>/commits/<sha>/revert` (its commit gets a `Reverts: <sha>` trailer; a `git revert` counts too). A file that isn't in git (or that git ignores) is written back without a commit and has no redo:

```json
{"sha": null, "short": null, "path": ".agents/skills/posting/notes.md", "pushed": false,
 "push_error": null,
 "note": "….md isn't in a git repository (or git ignores it), so tlon put it back without a commit; there's no redo"}
```

#### Errors

Errors from these routes have a `reason`, and never an absolute path:

| Status | `reason` | When |
| --- | --- | --- |
| 400 | `bad_args` | No `path`, or one with a NUL byte; `turn` missing, not a whole number, or not a turn of the conversation; `scope` not `turn` or `chat`; undo without `token`; `push` not a boolean; undoing a file that isn't text |
| 400 | `linked` | Undo: the file is in another repository (a linked skill); undo it there |
| 403 | `outside` | `path` is outside the agent's folder (context files such as the shared `USER.md` are allowed), or reached through a link out of it |
| 403 | `not_context` | Undo: the file isn't one of the agent's context files or skills |
| 404 | `unknown_session` | No tlon run recorded that session |
| 404 | `unknown_agent` | The conversation's agent isn't registered anymore (or its `agent.toml` doesn't load, for undo) |
| 404 | `missing` | The conversation (or that turn) never wrote or edited the file, or it doesn't exist anymore |
| 409 | `running` | Undo: the turn is still running |
| 409 | `changed` | Undo: the change isn't the one the `token` is for anymore; show it again |
| 409 | `already_undone` | Undo: an earlier undo of this change stands (redo it first), or the file is already as it was before |
| 409 | `would_delete` | Undo: it would delete a context file or a skill's `SKILL.md` |
| 409 | `conflict` | Undo: later changes touched the same lines |
| 409 | `changed_outside` | Undo: the change isn't `exact` (it changed outside the chat in a way tlon can't see past, or its line endings changed) |
| 409 | `rewritten` | Undo: tlon can't be sure what the file held before the turn rewrote it |
| 409 | `uncommitted`, `symlink`, `repo_busy`, `repo_moved` | Undo: as for [saving](#save-a-file) |
| 503 | `busy` | Undo: another git process held `index.lock` for 10 seconds |

## Search

`GET /api/v1/search?q=<query>` finds messages in every conversation tlon started (the ones [`/threads`](#threads) lists; other sessions of the same harness are never searched). Type words, `"exact phrases"` and filters:

```text
GET /api/v1/search?q=make it shorter agent:content-bot from:me after:2026-12-01
```

| Filter | Keeps |
| --- | --- |
| `agent:<name>` | That agent's conversations (or pass `&agent=<name>`) |
| `from:me`, `from:agent` | Your messages and steers, or the agent's notes, replies and tool calls |
| `after:YYYY-MM-DD`, `before:YYYY-MM-DD` | Messages from that day on, or before that day (your Mac's time zone) |
| `in:tools` | Also what tools returned (left out by default; `tool_output_matches` counts them anyway) |
| `is:failed` | Conversations whose last run failed or was lost |
| `kind:chat`, `kind:run` | Chats, or headless runs (jobs, one-offs) |

Words match whole words in any case and without accents (`cafe` finds "Café"), in any script, and compatibility forms count as their plain letters (`file` finds "ﬁle", `abc` finds "ＡＢＣ"). Chinese, Japanese and Korean have no spaces between words, so there every character counts as a word and a run of them matches anywhere, in order (`勉強` finds "日本語を勉強しています"). The last word also matches longer words, so results come while you type (`shor` finds "shorter"). Every word must be in the same message. Anything else you type is text: an unknown filter such as `foo:bar`, and characters such as `*`, `(`, `-` or `NEAR`. A filter with a value that can't work (`after:yesterday`, `from:bob`) is a 400.

| Parameter | |
| --- | --- |
| `q` | The query |
| `group` | `message` (default): one result per matching message. `conversation`: one per conversation, with its best matches. |
| `limit`, `offset` | Page through results: `limit` 1–200 (default 20) |
| `agent` | Same as `agent:` in the query |

### Message results

```json
{
  "query": "shorter agent:content-bot", "filters": {"agent": "content-bot"},
  "group": "message", "limit": 20, "offset": 0, "engine": "fts5",
  "total_messages": 23, "total_conversations": 9, "tool_output_matches": 4,
  "totals_capped": false, "took_ms": 40,
  "title_matches": [
    {"session_id": "9a1f…", "agent": "content-bot", "title": "make it shorter: the MiniMax thread",
     "title_is_custom": true, "kind": "chat", "job": null, "last_at": "…", "last_status": "ok",
     "title_highlights": [[8, 15]], "score": 21.3}
  ],
  "results": [
    {"session_id": "e7bedbcc…", "agent": "content-bot", "title": "what can we post about today?",
     "title_is_custom": false, "kind": "chat", "job": null, "last_at": "…", "last_status": "ok",
     "run_id": "e7bedbcc…", "turn": 1, "piece": "user", "call_id": null, "item_id": "a41c…",
     "tool_title": null, "at": "2026-12-06T19:44:02+00:00",
     "snippet": "go with caching, but make it shorter. add this chart at the end",
     "highlights": [[29, 36]], "score": 9.82}
  ]
}
```

| Field | Means |
| --- | --- |
| `total_messages` | Matching messages (with `in:tools`, tool output too) |
| `total_conversations` | Conversations with a matching message or title |
| `tool_output_matches` | Matches in what tools returned. Without `in:tools` they aren't in `results`: show "+ 4 matches in tool output" and add `in:tools` to show them. |
| `totals_capped` | `true` when a total reached 10,000: counting stops there, so the totals are "at least" (show "10,000+"). The results still page through every match. |
| `title_matches` | Up to 5 conversations whose title matches, best first (none with `from:`) |
| `engine` | `fts5`, or `like` on a Python whose SQLite has no FTS5 (or one older than 3.25): the same words match, it's slower and ranks more simply (how often the words appear, times the weights below) |
| `piece` | What matched: `user` (your message), `steer` (a message you sent while the agent worked: it's in the turn's `work`, so open the turn's folded work to show it), `reply` (the agent's final answer), `note` (its text between tool calls), `tool` (a call's title and its command or arguments) or `tool_output` |
| `kind`, `job` | `chat` or `run`, and the job's name for a job's run |
| `run_id` | The tlon run the turn belongs to |
| `turn` | The turn's `index` in the thread's [`turns`](#turns): [open it there](#opening-a-conversation-at-a-turn) |
| `item_id`, `call_id` | The matching item's `id` in the turn (`user.id`, `reply.id`, or the `work` item's: notes, steers and tools), and a tool's `call_id` |
| `tool_title` | For `tool` and `tool_output`: the call's title |
| `snippet` | About 160 characters around the first match, on one line, as plain text; `…` marks cut ends |
| `highlights` | Where the matches are in `snippet` (`title_highlights`: in `title`), as `[start, end]` pairs in UTF-16 code units, so `snippet.slice(start, end)` in JavaScript is the matched text. Wrap those in `<mark>` yourself; never render the snippet as HTML. |
| `score` | Higher is better; only for ordering |

### Conversation results

`group=conversation` returns one result per conversation, conversations whose title matches first, then by their best match. `limit` and `offset` count conversations:

```json
{
  "query": "shorter", "group": "conversation", "total_messages": 23, "total_conversations": 9,
  "tool_output_matches": 4, "took_ms": 41, "title_matches": [],
  "results": [
    {"session_id": "e7bedbcc…", "agent": "content-bot", "title": "what can we post about today?",
     "title_is_custom": false, "kind": "chat", "job": null, "last_at": "…", "last_status": "ok",
     "title_match": false, "title_highlights": [], "matches": 3, "score": 9.82,
     "hits": [
       {"run_id": "e7bedbcc…", "turn": 1, "piece": "user", "call_id": null, "item_id": "a41c…",
        "tool_title": null, "at": "…", "snippet": "go with caching, but make it shorter. …",
        "highlights": [[29, 36]], "score": 9.82}
     ]}
  ]
}
```

`matches` counts the conversation's matching messages; `hits` are its best 3, in the order they were said. A conversation that matches only by title has `title_match: true` and no `hits`. A query with filters and no words lists the newest matching messages.

### Ranking

Results are ranked by bm25 (how often the words appear, how rare they are, how short the message is) times a weight for what matched, plus a little for recent messages:

| Matched | Weight |
| --- | --- |
| Conversation title | 10 |
| Your message or steer | 4 |
| The agent's reply or note | 2 |
| A tool call (title, command) | 1 |
| Tool output | 0.5 |

A message from today counts up to 20% more; that boost halves after a week and keeps fading. In `conversation` mode a title match always ranks above conversations that only match in messages.

### The index

Search reads an SQLite index, `~/.tlon/.cache/search.db`, that tlon builds itself. A search first checks every conversation in the run history: one whose session file (path, modified time, size) or runs changed since is read again, one whose file is gone loses its messages, and one no longer in the history is dropped. So the index stays current without a background job. While you type, a server checks at most once every 1.5 seconds and searches the index as it is in between, so a message sent a moment ago may take a second to show up. Renaming a conversation makes the next search check again. A conversation whose session file is missing (the harness deleted it) is looked for again only when its runs change, or after 6 hours.

Ranking and paging happen in SQLite, so a page costs about the same however many messages match; the totals stop counting at 10,000 (`totals_capped`).

Deleting the file is safe: the next search rebuilds it (a few seconds for a big history). A new tlon version rebuilds it too, in case it reads conversations differently. An older tlon still running beside a newer one (a `tlon serve` started before you upgraded) leaves the newer index alone: it searches it without updating it, so the two never take turns rebuilding it. Restart it to bring it up to date. A file that isn't a database, or is corrupt, is deleted and built again; one that's busy (another process is writing) is waited for, and after 30 seconds the search fails with a 500 rather than deleting it.

Indexed: your messages (and the names of files you attached), the agent's notes and replies (not its thinking), each tool call's title and its command or arguments, and what tools returned, cut to the first 1,000 and last 3,000 characters per call. What read and write tools returned (file contents) and images aren't indexed.

## Rename a conversation

`PATCH /api/v1/threads/<session_id>` with a new title:

```json
{"title": "MiniMax thread, short version"}
```

```json
{"session_id": "e7bedbcc…", "agent": "content-bot", "title": "MiniMax thread, short version",
 "title_is_custom": true, "title_source": "custom"}
```

The title is trimmed and kept on one line (line breaks become spaces); over 200 characters is a 400. `""` or `null` goes back to the automatic title (the response has it, with `title_is_custom: false` and its `title_source`). A title you set always wins over an [automatic one](#automatic-titles), also one that arrives later. The thread list, the thread and search all use the new title, and search finds conversations by it. Titles are kept in `~/.tlon/titles.json`. The response also has the conversation's `state`, `state_at`, `last` and `unread`. 404 if no tlon run recorded that session.

## Mark a conversation done

The same route, `PATCH /api/v1/threads/<session_id>`, says whether you're done with a conversation:

```json
{"done": true}
```

```json
{"session_id": "e7bedbcc…", "agent": "content-bot", "title": "Post ideas for today",
 "title_is_custom": false, "title_source": "model",
 "state": "done", "state_at": "2026-12-28T10:05:00.000+00:00", "last": null, "unread": false}
```

- `true`: you're done, until you [write in it again](#working-your-turn-done). While the agent works it's a 409 with `"reason": "busy"`.
- `false`: back to active. On a job's conversation, it keeps it as active: `state` becomes `turn`. `true` then puts it back to `null` if you never wrote in it, to `done` if you did.

Saying the same twice changes nothing. On a conversation without a state, `true` does nothing. `done` and `title` can come together: if one is refused, neither changes. Anything but `true` or `false` is a 400, and 404 is as for titles. It's kept in `~/.tlon/active.json`, on this machine, and [paired phones](../guides/remote.md) can do it too.

## Mark a conversation read or unread

The same route again. When you show a conversation, say up to where: `until` is the `state_at` you showed.

```json
{"unread": false, "until": "2026-12-28T09:36:12.480+00:00"}
```

The response is as for `done`. A reply that ended after `until` stays unread; without `until`, it's now. Reading less far than before changes nothing.

`{"unread": true}` marks it as unread, until it's read again. It does nothing to a conversation that isn't your `turn`.

`unread` can come with `done` and `title`. `{"done": false}` leaves a conversation read, so to undo a `done` on one that was unread, send `{"done": false, "unread": true}`. Anything but `true` or `false`, or an `until` that isn't a time or comes without `"unread": false`, is a 400. It's kept in `~/.tlon/read.json`, on this machine, so every app that shows it agrees.

## Chat

An app can chat with an agent: `tlon serve` starts the harness in its RPC mode and keeps it running between messages. Tau and Claude Code agents can chat (an agent's `chat` says so); pi agents get a 400. Tau runs as `tau --mode rpc`; Claude Code as `claude -p` with stream-json in and out (see [Claude Code chats](#claude-code-chats) for what differs). Gate the app on a chat's [`capabilities`](#capabilities), not on its harness.

| Route | Does |
| --- | --- |
| `POST /api/v1/agents/<name>/chats` `{}` | Starts a new conversation. Returns the chat (201). [`/threads`](#threads) and search list it once its first message is sent. |
| `POST /api/v1/agents/<name>/chats` `{"session_id": "…"}` | Continues one of the agent's recorded conversations. If an open chat already holds it, that chat is returned, so two windows share it. 409 `running` while a run is working in it (see below). |
| `POST /api/v1/agents/<name>/chats` `{"model": "hf/Qwen/Qwen3-Coder", "thinking": "high"}` | Either field, with or without `session_id`: starts (or continues) the conversation on that model (`provider/id`, from [Tau's models](#taus-models)) and thinking level, for this conversation only, as a [model switch](#chat) and [`thinking`](#thinking) would. Tau's defaults don't change, and opening the conversation again keeps the model. A chat already open on the session switches to them (409 `busy` while it's replying). 400 `bad_args` for a level the model doesn't have; no chat is left open then. |
| `GET /api/v1/chats` | Open chats |
| `GET /api/v1/chats/<chat_id>` | One chat |
| `POST /api/v1/chats/<chat_id>/messages` `{"text": "…"}` | Sends a message: `{"sent": "prompt"}`, or `{"sent": "steer"}` while the agent is working, which it reads before its next step. Add `"attachments": ["attachments/2026-12-04/chart.png"]` to send [uploaded files](#attachments) with it (`text` may then be empty). The first message of a new conversation also names it, with the name Tau gives the session ([automatic titles](#automatic-titles)); send `"auto_title": false` with it to keep its first line instead. |
| `POST /api/v1/chats/<chat_id>/abort` `{}` | Stops what the agent is doing: `{}`. During a [`/compact`](#compact) it stops that: `{"stopped": "compact"}` |
| `DELETE /api/v1/chats/<chat_id>` | Ends the chat and its harness process |
| `GET /api/v1/chats/<chat_id>/events?after=0` | Its live events, as Server-Sent Events |
| `GET /api/v1/chats/<chat_id>/models` | The models the harness offers: `{"current": {…}, "models": [{"provider": "hf", "id": "Qwen/Qwen3-Coder", "name": "Qwen3 Coder"}, …]}` (Tau's `get_available_models`; Claude Code's list, each with `provider: "anthropic"`) |
| `POST /api/v1/chats/<chat_id>/model` `{"provider": "hf", "model": "Qwen/Qwen3-Coder"}` | Switches the chat's model (Tau's `set_model`); its next model call uses it. Only this conversation changes: Tau's switch also saves the model as its default for every session, so tlon puts Tau's `providers.json` back as it was (other agents' runs and your own `tau` keep their model). tlon remembers the choice, so when the conversation is opened again (say after the [idle limit](#chat)) it starts with this model, even over the one in the agent's `[models]`. Returns `{"current": {…}}`; 502 if the harness refuses it. |
| `POST /api/v1/chats/<chat_id>/commands/<name>` `{…}` | Runs a [chat command](#chat-commands): `session`, `compact`, `thinking`, `export` or `reload` |
| `POST /api/v1/chats/<chat_id>/subagents` `{"enabled": false}` | Lets the chat's agent start [subagents](#subagents), or not, from its next turn. Running ones keep going. Returns `{"enabled", "max_depth"}`. |
| `POST /api/v1/chats/<chat_id>/subagents/<id>/steer` `{"text": "…"}` | Sends a running subagent a message it reads before its next step. Returns its summary. |
| `POST /api/v1/chats/<chat_id>/subagents/<id>/stop` `{}` | Stops a subagent and the ones it started (one that has finished stays as it is). Returns its summary as it is now, usually still `running`: its `subagent` event with `stopped` follows. |

`POST`, `PUT` and `PATCH` bodies must be JSON objects sent with `Content-Type: application/json`, 1 MB at most. The routes that take a file's text ([saving](#save-a-file) a context file, a skill's file or a global file, and [`/files/diff` and `/files/merge`](#diff-and-merge)) leave room for a 1 MB text however JSON escapes it: 7 MB, or 13 MB for `/files/merge`. A larger body is a 400.

A chat:

```json
{"chat_id": "0a2766c4-…", "agent": "content-bot", "harness": "tau",
 "session_id": "dda63b6c…", "model": {"provider": "hf", "id": "Qwen/Qwen3-Coder",
 "name": "Qwen3 Coder"}, "thinking": "medium", "busy": false, "running": null,
 "closed": false, "last_seq": 7,
 "commands": ["session", "compact", "thinking", "export", "reload"],
 "started_at": "2026-12-10T10:02:11.402+00:00",
 "subagents_enabled": true, "subagents": [], "suggestion": "Yes, run the tests",
 "capabilities": {"commands": ["session", "compact", "thinking", "export", "reload"],
                  "attachments": true, "images": false, "subagents": true,
                  "suggestions": true,
                  "thinking": {"label": "Thinking", "levels": ["off", "low", "medium", "high"]}},
 "account": null,
 "tools": [{"name": "bash", "description": "Run a shell command", "group": "Built in",
            "group_kind": "builtin", "used": 3},
           {"name": "web_search", "description": "Search the web", "group": "web",
            "group_kind": "extension", "used": 0}],
 "mcp_servers": null,
 "context_changed": ["AGENTS.md"],
 "context_read": [{"path": "AGENTS.md", "changed": true},
                  {"path": "MISSION.md", "changed": false},
                  {"path": "skills/post", "skill": "post", "changed": false}],
 "context_auto": [{"path": "workspace.md", "source": "tlon", "changed": false},
                  {"path": "~/.agents/AGENTS.md", "source": "global", "changed": false},
                  {"path": "~/.agents/skills/web-search", "source": "global",
                   "skill": "web-search", "changed": false}]}
```

`model` is the model the chat uses now (`null` if the harness didn't say), `thinking` its thinking level (`null` if the harness didn't say). The model routes answer 400 for harnesses that can't switch models. `commands` are the [chat commands](#chat-commands) tlon runs for it (`[]` for a harness that has none), and `running` the one running now (`"compact"`, `"export"`, `"thinking"`, `"reload"`), else `null`. `context_changed` lists the agent's context files and skills (as in [`reload`](#reload)) that changed since its process started: what `/reload` would read again; `null` if tlon couldn't tell (it couldn't read them when the process started).

`started_at` is when the chat's current process started (ISO 8601, UTC): when the chat opened, or its last [reload](#reload) (or restart after a stopped `/compact`). `context_read` is what that process read when it started, in the order the harness reads it: its context files, then each skill. Each item is shaped as in [`reload`](#reload): `{"path", "skill"?, "changed", "removed"?}`, where `changed` says whether it changed since (`null` if tlon can't tell) and `removed: true` marks one that's gone since. Files added since aren't in it (they show in `context_changed`). `context_read` is `null` if tlon couldn't tell what it read.

`context_auto` is what the process read when it started besides the agent's own files: [what it reads automatically](#what-it-reads-automatically). `changed` and `removed` mean the same as in `context_read`; something it would read now but didn't at the start is listed too, with `changed: true` and `added: true`. tlon's note comes first, then global files, then global skills by name. `null` if tlon couldn't tell. These never show in `context_changed`, `context_read` or `reload`'s answer, though a reload does read them again. No event says that one changed: read the chat again.

`subagents_enabled` says whether the agent may start [subagents](#subagents) now, as Tau says (`null` for a Tau without subagents); `subagents` lists the ones queued or running (summaries, oldest first). While any are, the chat counts as working: it isn't ended for being idle, and `/reload` (which would end them) is a 409 `busy`.

`suggestion` is what you might send next, for the empty message box, or `null`: see [Suggested next messages](#suggested-next-messages).

Two windows opening the same conversation at once get the same chat: the second waits for the first to start it.

#### Capabilities

What the chat offers, so an app shows only what works (instead of checking `harness`):

| Field | Means |
| --- | --- |
| `commands` | The [chat commands](#chat-commands) tlon runs for it (the same list as the chat's `commands`) |
| `attachments` | Messages may carry [uploaded files](#attachments) |
| `images` | Images among them also reach the model as images (Claude Code). `false`: the agent gets their paths and opens them itself (Tau). |
| `subagents` | The [subagent](#subagents) routes and events work. `false` for Claude Code: its own subagents (the `Task` tool) show as plain tool calls. |
| `suggestions` | It can [suggest your next message](#suggested-next-messages). `false` for a Tau without `suggest_prompt` and a Claude Code without `--prompt-suggestions`: update them. |
| `thinking` | The model's reasoning setting: `label` (`"Thinking"` for Tau, `"Effort"` for Claude Code) and `levels`, the current model's. Empty `levels`: show no picker. Refreshed when the model changes. |

`account` is whose plan a Claude Code chat runs on, as Claude Code says: `{"plan": "Claude Team", "provider": "firstParty"}` (`plan` is `null` with an API key, `provider` is `firstParty`, `bedrock`, `vertex`, …). `null` for Tau. tlon never reads, stores or passes Claude credentials, and never shows the account's email.

#### Tools

`tools` lists the agent's tools, for a "Tools" section beside the chat; `null` when the harness can't say (a Tau older than its `get_tools` command): hide the section then.

| Field | Means |
| --- | --- |
| `name` | The tool's name. For an MCP tool, its own name without Claude Code's `mcp__<server>__` prefix. |
| `description` | What it does, as the harness says (Tau); `null` for Claude Code, which lists names only |
| `group` | `"Built in"` for the harness's own tools, else the Tau extension or the MCP server it comes from |
| `group_kind` | `builtin`, `extension` (Tau) or `mcp` (Claude Code) |
| `used` | How many times this conversation called it: the calls in its saved session when the chat opened, plus each `tool_start` since |

`mcp_servers` is Claude Code's MCP servers, `[{"name": "claude.ai Gmail", "status": "connected"}, …]`, with `status` in Claude Code's words (`connected`, `failed`, `needs-auth`, `pending`, …); `null` for Tau. A server that isn't connected lists no tools.

Where they come from:

- **Tau** answers `get_tools` when the chat starts, after a [`reload`](#reload), and after a subagents switch.
- **Claude Code** lists its tools (names only) and MCP servers at the start of each turn. Until a chat's first turn, tlon shows the built-in tools from the agent's last chat or run (from its log) and the MCP servers and their tools as Claude Code says now (`mcp_status`). The agent's very first chat lists only the MCP tools until its first turn.

When the list or a server's status changes, a [`tools` event](#events) carries both again. `used` going up doesn't send one: count `tool_start` events, or read the chat again.

`chat_id` is also the id of its run: each chat is recorded in `runs.jsonl` with `"mode": "chat"` and `"via": "api"`, and its usage when it ends. Its `session_id` is a thread from the start, so `/threads/<session_id>` shows the saved conversation.

### Events

`/events` streams `data: <json>` lines, each with an `id:` line set to its `seq`, so a reconnecting `EventSource` picks up where it stopped. Pass the token as `?token=`, since `EventSource` can't set headers. A `: ping` comment comes every 15 seconds when nothing happens.

| `type` | Means |
| --- | --- |
| `busy` | `busy: true` when the agent starts working, `false` when it's done and waiting for you. Claude Code says nothing when it starts, so tlon sends `busy: true` when you send a message. |
| `partial` | The message being written, so far; `steps` as in a thread. Each one replaces the last. |
| `step` | A finished message (yours, the agent's, or a tool result); `steps` as in a thread |
| `tool_start` | A tool call started: `call` as in a turn's work, with `status: "running"`, `title`, `args` and `started_at`; a write or edit also has `context` (`true` when it changes one of the agent's context files or skills, as in a turn's `files`) |
| `tool_output` | A call's streamed output: `call_id`, `output`. Tau sends it only once the call has finished (just before `tool_end`), and its built-in tools send none, so show a running call's elapsed time rather than wait for output. |
| `tool_end` | A tool call finished: `call` with everything from its start plus `status`, `output`, `exit_code`, `duration_s` and `ended_at` |
| `queue` | Messages waiting for the agent: `steering` (steers it reads before its next step) and `follow_up`. Each is the message as the agent gets it: one sent with [attachments](#attachments) still ends with tlon's `Attached files:` block of `- attachments/…` lines, which saved messages have split out into `attachments` |
| `activity` | What the agent is doing, such as `running bash`, `retrying (1 of 3): …` or `compacting the conversation` |
| `error` | The harness reported an error, or a model call failed and won't be retried (a call Tau retries shows as an `activity` instead) |
| `title` | Tau named the conversation: `title` is its new title ([automatic titles](#automatic-titles)). Show it in place of the first-line title. |
| `suggestion` | `text` is a [suggested next message](#suggested-next-messages), or `null` when the current one no longer applies |
| `subagent` | A [subagent](#subagents) started, moved on (a turn or tool call) or ended: `subagent` is its whole summary each time |
| `subagents_settings` | Whether the agent may start subagents changed: `enabled`, `max_depth` |
| `tools` | The agent's [tools](#tools) or Claude Code's MCP servers changed (a reload, an extension turned off, a server that connected or failed): `tools` and `mcp_servers` as on the chat |
| `closed` | The harness process ended; the chat is over |

Every event has `seq` and `at` (when tlon got it). Steps in events have no `id` or `at`. To show the conversation, load `/threads/<session_id>` and refetch it on `step` events (with `from_turn`); draw `partial` events and running tool calls (`tool_start`, then `tool_end`) below it while the agent works.

### Suggested next messages

A second or two after a reply, a chat can suggest what you might send next. Show it as grey text in the empty message box, and put it in when you press Tab. Never send it by itself. Every device following the chat gets the same one:

```json
{"seq": 12, "at": "…", "type": "suggestion", "text": "Yes, run the tests"}
{"seq": 13, "at": "…", "type": "suggestion", "text": null}
```

`null` means it no longer applies: a message was sent, a turn started, the model was switched, suggestions were turned off, or a command that needs the agent idle (`compact`, `thinking`, `export`, `reload`) ran. Without a suggestion to take back, no event comes. The chat's `suggestion` is the current one.

There's at most one per turn: plain text, one line, 200 characters at most. None comes after an error or a stop, with messages queued, while subagents run, or when the context is over 85% full. Jobs and runs never make any.

The chat's own model makes it, with the conversation it already has:

- **Tau**: tlon asks with `suggest_prompt`, only while an app follows the chat's [events](#events). An older Tau doesn't know the command. A new conversation says so in `capabilities.suggestions` at once, a continued one after its first reply.
- **Claude Code** makes them itself, started with `--prompt-suggestions` when the installed version has it. It makes none after a conversation's first reply, or near your plan's limit.

It's a model call, so it counts in the conversation's cost ([`session`](#session)) and the run's usage. For Claude Code it shows after the next turn, when Claude Code reports its running cost, and its tokens aren't in `session`'s `tokens`.

`suggestions` in [tlon's settings](#tlons-settings) turns them off, or on again, for every chat. Turned off, open chats stop showing them at once. Claude Code 2.1.351 says yes to being paused but keeps making them (tlon drops them) until the chat's process ends. A Claude Code chat opened while they were off makes none until it's opened again.

### Claude Code chats

A Claude Code agent's chat is one `claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages --replay-user-messages` process, with the agent's usual flags (`--permission-mode bypassPermissions`, `--model`, `--append-system-prompt`, `--plugin-dir`), plus `--disallowedTools AskUserQuestion` and `--permission-prompts none`, so it never waits for an answer nobody gives, and `--prompt-suggestions` for [suggested next messages](#suggested-next-messages). A new conversation gets `--session-id <uuid>` (so `session_id` is known at once); continuing one gets `--resume <id>` (or `--session-id` again if Claude Code never saved it). It runs on whatever account `claude` is signed into, with the environment tlon itself has, like jobs.

It works like a Tau chat, with these differences:

- **Steering.** A message sent while it works (`{"sent": "steer"}`) is read once its running tool calls end, before its next model call, in the same turn. Sent while the model is writing its final answer, it's read after that answer, as the next turn (no `busy: false` in between when Claude Code already has it queued).
- **Stop** interrupts the turn: a running tool call ends with `status: "stopped"`; no `error` event.
- **Models** have `provider: "anthropic"` and Claude Code's ids (`sonnet`, `opus`, `claude-haiku-4-5-20251001`, …), `name` its display name. Switching changes only this process; Claude Code's own settings stay as they are. Send `"model": "anthropic/sonnet"` to open a chat on one. Claude Code saves a switch in the session as a `/model <id>` line, so the thread shows it as a message of yours. It's never the title, even when you switch before your first message: the title is that first message.
- **Effort.** `thinking` is Claude Code's effort level (`capabilities.thinking.label` is `"Effort"`), for the current model; a model without effort levels has none (`thinking: null`). Claude Code doesn't keep it in the session, so tlon remembers the level picked in a conversation and sets it again when the conversation is opened again (like the model).
- **Commands**: `session`, `compact` and `thinking`. No `export` or `reload`.
- **Events**: no `tool_output`, `queue`, `title` or subagent events. A Claude Code session isn't named: its title is its first message (skipping `/model` and `/compact` lines).
- **Images** in a message's attachments go to the model as images (PNG, JPEG, GIF and WebP up to 3.75 MB), besides the `Attached files:` list.
- **Usage**: each turn's `result` carries its tokens and Claude Code's cost estimate; the run records their sum when the chat ends.

A chat ends when you `DELETE` it, when `tlon serve` stops, or after 30 minutes without activity while the agent is idle (`tlon serve --idle-limit`). Ending it records the run's end; the conversation stays in the harness's session, so you can continue it later.

### Automatic titles

Tau names each session after its first message, with the session's own model (a call with no tools, alongside the reply; if that call fails, the message's first words). tlon uses that name as the conversation's title. After the first message of a chat whose conversation had no earlier turns, tlon waits for the name: once the first reply is done, it asks the chat's Tau process (`get_state`, its `sessionName`) every second for up to 10 seconds. No other process runs and nothing is added to the conversation. When the name comes, it becomes the conversation's automatic title (`title_source: "model"`, still `title_is_custom: false`) in thread lists, the thread, search and export names, and the chat gets a `title` event:

```json
{"seq": 9, "at": "…", "type": "title", "title": "Post ideas for today"}
```

A title you set always wins, also one set before the name arrives: tlon then keeps yours and sends no event. With `"auto_title": false` on the first message (the default is `true`), tlon ignores the name for that conversation; Tau still names its own session. If no name comes in time, the conversation keeps its first-line title.

Conversations tlon didn't hear named (older chats, or chats from Tau itself) take the name in Tau's session index (`index.jsonl` beside the session file) when they have one, in place of their first message.

### Chat commands

Slash commands an app runs for you (`/session`, `/compact`, …): tlon does the work with the harness's RPC commands; nothing goes to the agent as a message, and they add nothing to the event stream (Claude Code's `/compact` adds an `activity` and a `busy: false`). Tau chats have them all; Claude Code chats have `session`, `compact` and `thinking`. A chat's `commands` lists them.

`POST /api/v1/chats/<chat_id>/commands/<name>` with a JSON object body (`{}` when it takes nothing). Errors are the usual `{"error": "…"}`, some with a `reason`:

| Status | When |
| --- | --- |
| 404 | No such chat. One that has ended (its process stopped) has `reason: "ended"`, for messages too: open the conversation again with `POST /agents/<name>/chats` `{"session_id"}`, then retry. |
| 400 `reason: "unknown_command"` | Not one of the chat's `commands` |
| 400 `reason: "bad_args"` | A field it doesn't take, one that isn't a string, or a thinking level the model doesn't have |
| 409 `reason: "busy"` | A command that needs the agent idle (`compact`, `thinking` with a `level`, `export`, `reload`) while it's replying, or while another of them runs (`command` names it: `{"error": "…", "reason": "busy", "command": "compact"}`). Queue it in the app and run it when the reply ends (the `busy: false` event). Right after a reply ends, tlon gives Tau about a second to settle before saying busy. |
| 409 `reason: "aborted"` | `compact` that Stop ended |
| 409 `reason: "no_downloads"` | `export` with no `~/Downloads` folder |
| 409 `reason: "no_access"` | `export` when tlon can't write to Downloads: `{"error": "tlon can't write to your Downloads folder", "reason": "no_access"}` |
| 409 `reason: "taken"` | `export` when the name and 998 numbered ones are all taken |
| 502 | The harness refused or failed: its own text (`"Nothing to compact (no messages yet)"`). A process that stopped gives the last line of what it printed, never a traceback. |

Errors never show your home folder: paths in it read `~/…`, and the agent's folder reads as its name. A harness's own words may still name a path outside your home folder.

Continuing a conversation that a run is still working in (a run now, retry or resume from the API that's starting or running, a `tlon run`, `tlon resume` or `tlon retry` from the CLI, or a scheduled job) is a 409, so two harness processes never write one session:

```json
{"error": "run 1f0c2a9b is working in this conversation; open it again once that run ends",
 "reason": "running", "run_id": "1f0c2a9b…"}
```

Wait for the run to end (`GET /runs/<run_id>`), then open it again. A new conversation (`{}`) is never refused. While this server is opening a conversation, runs from the API can't start in it either ([Actions](#actions) answer 409, as for an open chat). A run started from the CLI or launchd at the same moment isn't seen until it records its start.

While `export`, `thinking` or `reload` runs, the chat's other requests (messages, `session`, abort, …) wait for it, up to 30 seconds; then they get the 409 `busy` too. While `compact` runs they get the 409 at once, with `command: "compact"` (Tau answers nothing while it compacts), except abort, which stops it.

#### session

Any time, also while the agent replies. Tau's `get_session_stats` and `get_state`:

```json
{"context": {"tokens": 118000, "window": 272000, "percent": 43.4},
 "tokens": {"input": 41000, "output": 9200, "cache_read": 412000, "cache_write": 38000, "total": 500200},
 "cost": 0.41,
 "messages": {"user": 12, "assistant": 12, "tool_calls": 38, "total": 62},
 "model": {"provider": "openai-codex", "id": "gpt-5.5", "name": "GPT-5.5"},
 "thinking": "medium",
 "session_id": "dda63b6c…", "session_file": "/Users/you/.tau/sessions/…/dda63b6c….jsonl"}
```

`context` is how full the model's context is now (Tau's estimate); `tokens` and `cost` add up the conversation's model calls (`input` without cached tokens), those for [suggested messages](#suggested-next-messages) too. For Claude Code, `context` is its `get_context_usage`; `tokens` and `messages` come from its session file, and `cost` adds the cost recorded for the conversation's earlier runs to this chat's so far (Claude Code's estimate; on a subscription it's what the calls would have cost, not a bill). `session_file` is `null` if the harness keeps no file. A reloaded chat's process counts its `messages` from the session it reads again.

#### compact

`{"instructions": "keep the scheduling decisions"}` (optional: what the summary must keep). The harness summarizes the conversation so far for the model and saves the summary in the session, where the thread [shows it](#compactions). It can take minutes: tlon waits up to 15.

```json
{"summary": "## Goal\n…", "tokens_before": 118000, "tokens_after": 14000}
```

`tokens_after` is Tau's estimate of the context after compacting. A Claude Code chat sends Claude Code its own `/compact` (with the instructions after it); `summary` is the summary Claude Code continues from, and the tokens are its count before and after.

To stop it, abort the chat (`POST /chats/<chat_id>/abort`): Tau can't stop a compaction, so tlon ends its process and starts it again on the same session, like [reload](#reload) (same chat, events and model). Tau saves the compaction only when it's done, so nothing is half saved. The abort returns `{"stopped": "compact"}` once the process is back; the compact request gets a 409 with `reason: "aborted"`. If the process doesn't start again, the chat ends (a `closed` event).

#### thinking

`{}` lists the levels of the chat's model: `{"current": "medium", "levels": ["off", "low", "medium", "high"]}` (`levels` is empty for a model without thinking). `{"level": "high"}` switches it: `{"current": "high"}`; its next model call uses it. Like a [model switch](#chat), only this conversation changes: Tau also saves the level as the model's default, so tlon puts Tau's `providers.json` back. Tau keeps the level in the session, so opening the conversation again, or reloading it, starts with it (or with whatever it was last set to in that session, in Tau's own UI say). Switching to a model without that level lets Tau pick one.

For Claude Code, the levels are the model's effort levels (`low`, `medium`, `high`, `xhigh`, `max`, as the model has them), switched with Claude Code's flag settings for this process only. tlon remembers the level and sets it again when the conversation is opened again.

#### export

`{}` saves the conversation as HTML (Tau's `export_html`) in your Downloads folder and returns where:

```json
{"path": "/Users/you/Downloads/what can we post about today.html"}
```

tlon picks the path, never the app: `~/Downloads/<title>.html`, from the conversation's title (else its session id), with `/`, `:`, other characters Finder or Windows refuse, and control and invisible characters made spaces (emoji joined into one, like 👨‍👩‍👧, stay whole), no leading dots, cut to 120 bytes between characters. It never overwrites a file: a name that's taken gets ` 2`, ` 3`, … It creates nothing outside Downloads, and not Downloads itself (409 `no_downloads`); a link left where the file would go is skipped like a taken name. tlon creates the file and Tau writes into it: if Tau fails, the empty file is removed; if it says it wrote somewhere else, that's a 502. If Tau takes over a minute, the file stays (Tau may still write it) and the error says so: `"tau is still exporting; ~/Downloads/<name>.html may still finish"`.

#### reload

`{}` restarts the chat's harness process on the same session, so it reads its context files and skills again (and agent.toml: a broken one is a 502 and leaves the chat as it was). It's the same chat: same `chat_id`, run and event stream (`seq` goes on), same model and thinking level.

```json
{"context_files": [{"path": "AGENTS.md", "changed": true}, {"path": "MISSION.md", "changed": false},
                   {"path": "skills/post", "changed": false, "skill": "post"},
                   {"path": "NOTES.md", "changed": true, "removed": true}],
 "seconds": 0.9}
```

`context_files` are what the agent reads at each start, as `GET /agents/<name>` lists them: its context files, then each skill (a folder with a `SKILL.md`) with `skill` set to its name. What counts is what the harness reads into its context when it starts: the context files and each skill's `SKILL.md`, not the rest of a skill's folder (scripts, `.git`, caches). Links are followed, as the harness follows them (shared context files and skills are links out of the folder); only regular files are read, and a file over 1 MB counts by its size and time. Paths are relative to the agent's folder when inside it (else just the file's name). `changed` means its content differs from when the process last started (new ones count as changed); `null` when tlon can't tell (a file it can't read); one that's gone since has `removed: true`. If the new process doesn't start, the chat ends (a `closed` event) and the reload is a 502 with the harness's error.

## Attachments

Files go to the agent in two steps: upload each one, then send a message that names them.

```bash
curl -X POST --data-binary @chart.png \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  "http://127.0.0.1:7777/api/v1/agents/content-bot/attachments?name=chart.png"
```

```json
{"path": "attachments/2026-12-04/chart.png", "name": "chart.png", "size": 48213,
 "mime": "image/png", "kind": "image"}
```

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "What is in this chart?", "attachments": ["attachments/2026-12-04/chart.png"]}' \
  "http://127.0.0.1:7777/api/v1/chats/$CHAT/messages"
```

tlon adds the paths to the end of the message, as shown in [Attachments in messages](#attachments-in-messages), and the agent reads them with its own tools (Tau's `read` shows it images).

| Route | Does |
| --- | --- |
| `POST /api/v1/agents/<name>/attachments?name=<file name>` | Saves the request body, as is, in the agent's folder. Returns the attachment (201). |

How uploads work:

- The body is the file's bytes, nothing else (not a form), with a `Content-Length`. `Content-Type` isn't used; `mime` comes from the file name.
- The file is saved as `attachments/<YYYY-MM-DD>/<name>` in the agent's folder, under today's local date. `path` is relative to the agent's folder, and is what you pass in a message's `attachments`.
- Only the last part of `name` is kept, without characters that are unsafe in file names or leading dots: `../../x.txt` is saved as `x.txt`. If the name is taken that day, the next free one is used: `chart-2.png`, `chart-3.png`.
- Files over the limit get 413 before anything is saved. The limit is 100 MB, set with `tlon serve --max-upload <MB>`; `GET /api/v1` returns it as `max_upload_bytes`, so check a file's size before you send it. An upload that stops early (or sends nothing for 60 seconds) gets 400 and leaves no file.
- `attachments/` holds a `.gitignore` that ignores everything in it, so uploads don't make the agent's repository dirty and aren't pushed with it. Each upload adds it if it's missing (an existing one is left as it is).

A message's `attachments` must be files in the agent's folder (relative paths, or absolute ones inside it); anything else is a 400 and the message isn't sent.

### Fetching files

`GET /api/v1/agents/<name>/raw?path=<path>` returns a file from the agent's folder as bytes, with its `Content-Type`: for previews of attachments and of files the agent wrote, and for opening them. `path` is relative to the agent's folder, or absolute inside it (threads may show either). `~` isn't your home folder: `~/x` is a file `x` in a folder named `~` inside the agent's folder. Use `?token=` in an `<img src>`, where headers can't be set.

- Only files in the agent's folder: a path that leads out of it, through `..` or a symbolic link, or into a `.git` folder (in any letter case), gets 403 with `reason: "outside"`. A file with more than one hard link gets 403 with `reason: "linked"`, since another name could put it outside the folder or in a `.git`. A path whose `..` leaves the folder is refused by its text, before anything is looked up, so `../x/../<agent>` is a 403 even though it leads back. A missing file, a folder, or a link loop gets 404. The file is checked again once it's open, so a folder swapped for a link out in between can't be read.
- A file that can't be read (no permission) gets 500, `couldn't read '<path>'` (`reason: "unreadable"`); error messages never show the folder's real path.
- Errors are `{"error": "…", "reason": "…"}`: 403 `outside` or `linked` (above), 404 `missing` (no such file, a folder, a link loop) or `unknown_agent`, 500 `unreadable` or `failed` (a bug in tlon). A missing or wrong token gets the usual 401 `{"error": "…"}`.
- HTML, SVG and other active types come with `Content-Security-Policy: sandbox`, so they never run as a page; every file has `X-Content-Type-Options: nosniff`.
- A file that's still being written is sent as it was when the request arrived: the body is never longer than its `Content-Length`. If the file shrinks meanwhile, the body is shorter and the connection closes.

### Downloading files

`GET /api/v1/files/download?path=<path>` sends a file from any agent's folder, to save it on the app's machine: the bytes, its `Content-Type`, and `Content-Disposition: attachment; filename="…"; filename*=UTF-8''…` (the plain `filename` has non-ASCII characters and quotes replaced with `_`; `filename*` is the exact name). The app needs no agent name, so it can download a path it found anywhere, such as a file a thread links to.

```bash
curl -OJ -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:7777/api/v1/files/download?path=~/.tlon/agents/content-bot/outputs/report.pdf"
```

- `path` is absolute, starts with `~/` (the home folder of the user running `tlon serve`), or is relative to the tlon home (`agents/content-bot/outputs/report.pdf`). Encode it once in the query.
- The file must be in a registered agent's folder (the innermost, if one agent's folder is inside another's). Then the [`/raw`](#fetching-files) rules apply in that folder: 403 `outside` for a path outside every agent's folder, through `..` or a link, or in `.git`; 403 `linked`; 404 `missing`; 500 `unreadable`. A missing `path` is 400 `bad_args`. Errors name the path as you sent it.
- `Content-Disposition` is readable from JavaScript (`Access-Control-Expose-Headers`).

To send a file the other way, upload it as an [attachment](#attachments).

### Images from your home folder

`GET /api/v1/agents/<name>/image?path=<path>` returns an image from anywhere in your home folder, for markdown that shows one outside the agent's folder, such as `![Top posts](/Users/you/Downloads/top-posts.png)`. Images in the agent's folder keep using [`/raw`](#fetching-files). `path` is absolute, or starts with `~/` (your home folder); encode it once in the query. Send the token in the `Authorization` header: this route doesn't accept `?token=` (401), so fetch the image and show it from a blob URL.

```
GET /api/v1/agents/demo/image?path=~%2FDownloads%2Ftop-posts.png
Authorization: Bearer <token>

200 OK
Content-Type: image/png
Content-Length: 48213
Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'
X-Content-Type-Options: nosniff
Cache-Control: no-store
```

- Your home folder is the one the user database gives for the user running `tlon serve` (not `HOME`), with its links resolved. If it isn't an absolute path, or it's `/`, nothing is served. A path is matched against it ignoring letter case and Unicode normalisation, as macOS names are; the final check, on the open file, uses the real path as it is on disk.
- For tests, the environment variable `TLON_IMAGE_HOME` replaces that home folder, under the same rules (absolute, not `/`): an app's end-to-end tests start `tlon serve` with it set to a temporary folder. It's safe because only whoever starts `tlon serve` sets its environment; an agent's markdown can't.
- Only from inside your home folder, once symbolic links are resolved: a link that leads out is refused even if it points to nothing. `/tmp` and other places outside home aren't served.
- Never from a `.git` folder, `~/.ssh`, `~/.gnupg`, anything in `~/Library`, or a Photos library (any folder whose name ends in `.photoslibrary`), in any letter case, whether the path names them or a link leads there. Other dot-folders, such as `~/.tlon`, are fine.
- Never a file with more than one hard link: an open file's path is only the name it was opened by, so another name could put it in a private folder or outside home.
- Never a cloud file whose bytes aren't on this Mac (iCloud Drive or another File Provider, marked dataless): reading it would download it.
- At most 20 MB (20,971,520 bytes), checked before anything is read.
- Only images: PNG, JPEG, GIF, WebP, BMP, AVIF and SVG, recognised by their first bytes, never by name (a PNG named `chart.txt` is served as `image/png`; text named `x.png` isn't served). A PNG must start with a whole `IHDR` chunk with the right checksum. An SVG may start with a byte order mark, whitespace, an XML declaration, comments and an SVG doctype (as matplotlib writes) before `<svg`, all within its first 8 KB; a doctype that defines entities isn't accepted, and neither is a stylesheet instruction. TIFF and HEIC aren't served: browsers can't show them.
- Only the start of a file is checked: a file that begins with a valid image header and goes on with something else is still served, as that image type. `nosniff` and the sandbox keep it from being read or run as anything else.
- The file is opened once, without waiting (a FIFO can't hold the request), and without following a link in its last part. Where it really is, that it's a regular file, its links, its size and its type are all checked on that open file, and that file is what's sent, so a file or folder swapped for a link meanwhile can't be read.
- The agent must exist, but doesn't limit where the image may be.
- Every image comes with `Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'` and `X-Content-Type-Options: nosniff`, so an SVG opened on its own can't run script or load anything. There's no `Content-Disposition`: the name it would carry may be a link's target.

Errors are `{"error": "…", "reason": "…"}`, and never show an absolute path (a missing or wrong token gets the usual 401 `{"error": "…"}`):

| Status | `reason` | When |
| --- | --- | --- |
| 400 | `bad_path` | No path, a relative one, `~user/…`, or a NUL byte |
| 403 | `outside_home` | Not in your home folder, by its text or where its links lead; or no usable home folder |
| 403 | `private` | In a `.git` folder, `~/.ssh`, `~/.gnupg`, `~/Library` or a `.photoslibrary` |
| 403 | `linked` | The file has more than one hard link |
| 403 | `not_downloaded` | A cloud file that isn't on this Mac |
| 403 | `not_image` | Not one of the image types above |
| 404 | `missing` | No such file, a folder, a FIFO or other special file, or a link loop |
| 404 | `unknown_agent` | No agent by that name |
| 413 | `too_large` | Over 20 MB |
| 500 | `unreadable` | The file can't be read (no permission) |
| 500 | `failed` | A bug in tlon |

### Listing folders

`GET /api/v1/agents/<name>/dir?path=<folder>` lists a folder of the agent's folder: for browsing the files it wrote, and for resolving relative links in a previewed file. `path` is relative to the agent's folder (`""`, or no `path`, for the folder itself), or absolute inside it; `~` is a name, as for `/raw`. `offset` (default 0) skips that many entries, for the next page.

```json
{"path": "drafts/2026-12-07-harness-optimization",
 "entries": [
   {"name": "images", "path": "drafts/2026-12-07-harness-optimization/images", "kind": "dir",
    "bytes": null, "modified": "2026-12-07T10:02:11+00:00", "type": null},
   {"name": "README.md", "path": "drafts/2026-12-07-harness-optimization/README.md", "kind": "file",
    "bytes": 3141, "modified": "2026-12-07T10:04:52+00:00", "type": "text/markdown"}],
 "offset": 0, "total": 2, "truncated": false}
```

- The same rules as [`/raw`](#fetching-files): a folder that leads out of the agent's folder, through `..` or a symbolic link, or into a `.git` folder (in any letter case), gets 403. A missing folder, a path that isn't a folder, or a link loop gets 404; a folder that can't be read gets 500, `couldn't list '<path>'`. The folder listed is the one that was checked, and each link is checked by what it opens, so changes made meanwhile can't lead out.
- `path` is the folder's real path, relative to the agent's folder (`""` for the folder itself), in the letter case it has on disk (`?path=DRAFTS` answers `drafts`): a folder reached through a link inside the agent's folder is answered under the folder it points to. Each entry's `path` is that path and its `name`, ready for `/raw` or `/dir`.
- Folders come first, then files, each sorted by name ignoring case. Dotfiles such as `.gitignore` are listed and sorted with the rest; `.git` (in any case) never is.
- `kind` is `file`, `dir` or `link`. A symbolic link is listed only if its target is inside the agent's folder and not in a `.git`; then `bytes`, `modified` and `type` describe the target, and it sorts with the folders when it points to one. Links that lead out, broken links and link loops are left out, and so is anything that's neither a file nor a folder (a socket, a FIFO).
- `bytes` is `null` for folders (and links to them). `modified` is in UTC (`null` in the rare case it's out of range). `type` is the MIME type guessed from the name, `null` if unknown and for folders.
- At most 1,000 entries from `offset` on, in that order. `total` counts every entry listed (after hiding `.git` and links that lead out), `truncated` is `true` when there are more after this page: ask again with `offset` + 1,000. Only the entries on the page are read in full, so a page of a huge folder stays quick.

### Paths to mention

`GET /api/v1/agents/<name>/paths?q=<words>&limit=<n>` finds files and folders in the agent's folder by every word of `q` (any case; `/` breaks words too), for the app's `@` completion, as Tau's own `@` completion does in its terminal UI:

```json
{"paths": [{"path": "drafts/post-notes.md", "kind": "file"}, {"path": "drafts/launch/", "kind": "dir"}],
 "truncated": false, "partial": false}
```

Paths are relative to the agent's folder; folders end with `/`. Best first: names that start with the last word, then names that have it, then shallower and shorter paths (with no `q`, the folder's top first). `limit` is 1 to 200 (default 50); `truncated` says more matched. The folders Tau skips aren't searched (`.git`, `node_modules`, `.venv`, `build`, `dist`, caches); hidden and gitignored files are (`outputs/`, `attachments/`). Symlinks are listed but not followed. A folder with more than 20,000 entries is searched only that far: `partial` says so. The message carries `@path` as written: the agent reads the file itself.

## Databases

An agent's databases, read-only, for tlon-app's Data tab: list them, browse a table, and run one `SELECT`. An agent has the SQLite files directly in its `data/` folder, plus any it declares in `agent.toml` under [`[data.<id>]`](agent-toml.md#data): SQLite files elsewhere, and [Postgres databases](#postgres-databases) you connect. Browsing never writes to a database: see [Read-only](#read-only) for how tlon makes sure.

```bash
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:7777/api/v1/agents/financials/data"
```

```json
{"databases": [
  {"id": "finance", "title": "Finance", "description": "Every transaction since 2024",
   "kind": "sqlite", "path": "outputs/finance/finance.sqlite3", "origin": "declared", "exists": true,
   "size": 16384, "mtime": "2026-12-21T11:33:27+00:00", "tables": 3, "error": null},
  {"id": "reading-list", "title": "reading-list", "description": "",
   "kind": "sqlite", "path": "data/reading-list.db", "origin": "found", "exists": true,
   "size": 8192, "mtime": "2026-12-21T11:33:27+00:00", "tables": 1, "error": null}]}
```

| Route | Does |
| --- | --- |
| `GET /api/v1/agents/<name>/data` | Lists its databases (above). |
| `GET /api/v1/agents/<name>/data/<id>/tables` | Each [table and view](#tables), its columns, and how many rows it has. |
| `GET /api/v1/agents/<name>/data/<id>/rows?table=&offset=0&limit=50&sort=&desc=0&filter=` | A [page of a table](#rows), sorted and filtered. |
| `POST /api/v1/agents/<name>/data/<id>/query` | Runs one [reading query](#queries), `{"sql": "…"}`. |
| `GET /api/v1/agents/<name>/data/<id>/download` | A [copy of the database](#download), as a download. |

The routes that connect a Postgres database are [below](#postgres-databases).

In the list:

- Declared databases come first, in `agent.toml`'s order, then the ones found in `data/`, by file name. `origin` says which (`declared` or `found`). A file that's both is listed once, as declared.
- `id` is what the other routes take. A declared database's is its key in `agent.toml`; a found one's is its file name without the extension, in lowercase letters, digits and hyphens (`Finance 2025.db` is `finance-2025`; a second `finance-2025` becomes `finance-2025-2`). `title` is the declared title, else the id (for a found one, its file name without the extension).
- `kind` is `sqlite` or `postgres`. The rest of this list is about files; see [Postgres databases](#in-the-list) for the others.
- `path` is relative to the agent's folder. `size` is the file's size in bytes. `mtime` is when it last changed, in UTC: for a WAL database, the later of the file and its `-wal`.
- `tables` counts its tables and views (SQLite's own `sqlite_*` tables aren't counted or shown).
- A declared file that isn't there has `exists: false`, and `size`, `mtime` and `tables` are `null`. tlon never creates it.
- `error` says why a file that's there can't be read, else `null`: it isn't an SQLite database, SQLite can't open it read-only, or it's outside the agent's folder or has other hard links (then `size` and `mtime` are `null` too).

### Tables

`GET …/data/<id>/tables`:

```json
{"tables": [
  {"name": "categories", "kind": "table", "rows": 3,
   "columns": [{"name": "name", "type": "TEXT"}, {"name": "budget", "type": "REAL"}]},
  {"name": "transactions", "kind": "table", "rows": 4,
   "columns": [{"name": "id", "type": "INTEGER"}, {"name": "date", "type": "TEXT"},
               {"name": "payee", "type": "TEXT"}, {"name": "amount", "type": "REAL"},
               {"name": "category", "type": "TEXT"}, {"name": "receipt", "type": "BLOB"}]},
  {"name": "monthly", "kind": "view", "rows": 1,
   "columns": [{"name": "month", "type": ""}, {"name": "total", "type": ""}]}]}
```

- Tables first, then views (`kind`), each by name ignoring case.
- `columns` are the ones `SELECT *` gives, in order, with their declared type (`""` for none, as for a view's computed columns).
- `rows` is counted for at most 1 second per table and 3 seconds for the whole database; past that it's `null`.
- A view that can't be read (its table is gone) has `columns: []`, `rows: null` and an `error`.

### Rows

`GET …/data/<id>/rows?table=transactions&sort=amount&limit=2&filter=food`:

```json
{"columns": ["id", "date", "payee", "amount", "category", "receipt"],
 "rows": [[4, "2026-12-05", "Grocer", -82.3, "food", null],
          [2, "2026-12-02", "Coffee Lab", -4.5, "food", {"blob": 8}]],
 "total": 2}
```

| Parameter | Meaning |
| --- | --- |
| `table` | Required. A table or view, exactly as `/tables` names it. Anything else is 404. |
| `offset` | Rows to skip, from 0 (default 0). |
| `limit` | Rows to send, 1 to 500 (default 50). |
| `sort` | A column of the table to sort by, exactly as `/tables` names it; another name is 400. Without it, rows come in the table's own order. |
| `desc` | `1` to sort largest first (default `0`). |
| `filter` | Only rows where a text column contains this text, ignoring case for ASCII letters. `%` and `_` are plain characters. Text columns are those whose declared type has `CHAR`, `CLOB` or `TEXT` in it, and those with no type. |

- `rows` are arrays in the order of `columns`. `total` counts the rows that match `filter` (all of them without it), for at most 3 seconds; past that it's `null`.
- A page stops after 5 seconds, like a [query](#queries).
- The table and column names are checked against the database's schema, and only the schema's own names go into the SQL, quoted; `filter` is sent as a parameter. Nothing from the request is put into SQL as text.

### Queries

`POST …/data/<id>/query` with `{"sql": "…"}` runs one reading statement:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"sql": "SELECT category, sum(amount) AS total FROM transactions GROUP BY category ORDER BY total"}' \
  "http://127.0.0.1:7777/api/v1/agents/financials/data/finance/query"
```

```json
{"columns": ["category", "total"],
 "rows": [["housing", -1450.0], ["food", -86.8], ["income", 5200.0]],
 "truncated": false, "ms": 0}
```

- `SELECT`, `WITH … SELECT`, `VALUES`, `EXPLAIN` and pragmas that only read (`PRAGMA table_info(transactions)`, `PRAGMA user_version`) run. Anything else is refused.
- At most 1,000 rows: past that, `truncated` is `true`. `ms` is how long it took, in milliseconds.
- A query that runs longer than 5 seconds is stopped: 400 `{"error": "The query ran longer than 5 seconds and was stopped.", "timeout": true}`.
- A query that would write, or do anything but read, gets 400 `{"error": "Only reading queries run here. This database is read-only.", "refused": true}`. So do two statements at once (`SELECT 1; SELECT 2`).
- Any other SQL error is 400 with SQLite's message: `{"error": "no such table: nope"}`. Parameters (`?`, `:name`) aren't supported: write the values into the query.

### Values

Integers, real numbers, text and `NULL` are sent as JSON numbers, strings and `null`. A blob is sent as its size, `{"blob": 8}`, never as bytes (download the database to get them). Infinite numbers are sent as the strings `"Infinity"` and `"-Infinity"`. Text that isn't valid UTF-8 has its bad bytes replaced with `�`.

### Download

`GET …/data/<id>/download` sends a copy of the database, made with SQLite's backup API, so it's consistent even while the agent writes, and a WAL database's `-wal` is in it. It comes with `Content-Disposition: attachment` and the file's name (`finance.sqlite3`), as for [downloading files](#downloading-files). The copy is made in a private temporary folder, which is removed before it's sent.

### Read-only

This is about SQLite; Postgres has [its own rules](#browsing-one). tlon enforces it on the server; the app doesn't need to check queries. Each request opens its own connection to the file, and every connection:

- opens the file read-only (SQLite's `mode=ro`), so SQLite never creates or writes it, and turns on `PRAGMA query_only`;
- can't attach another database or load an extension;
- has an authorizer, which SQLite asks about every part of a statement before it runs: it allows reading tables and columns, functions (except `load_extension` and a few that touch files), recursive `WITH` and the pragmas above, and denies everything else, such as writes, `ATTACH`, transactions and writing pragmas;
- only runs a statement whose first word is `SELECT`, `WITH`, `VALUES`, `EXPLAIN` or `PRAGMA` (some statements, such as `REINDEX`, never reach the authorizer).

A WAL database whose writer has closed (no `-wal` file beside it) is read without creating `-wal` or `-shm` files. One that's being written, or whose `-wal` is left from a crash, is read with its `-wal`, as SQLite does. A database that can't be read read-only, such as a WAL database whose folder you can't write when its `-shm` file is missing, gets 422 with the reason. While a long query reads a database that isn't in WAL mode, the agent's writes to it wait, at most the 5 seconds a query may run.

### Errors

Errors are `{"error": "…"}`, with a `reason` where it helps:

| Status | `reason` or key | When |
| --- | --- | --- |
| 400 | `refused: true` | The query would do more than read |
| 400 | `timeout: true` | The query or page ran longer than 5 seconds |
| 400 | | A bad parameter (`limit`, `sort`…), an empty `sql`, or SQLite's error |
| 403 | `outside`, `linked` | The file is outside the agent's folder, or has other hard links, by the [`/raw`](#fetching-files) rules |
| 404 | `missing` | No database with that id, a declared file that isn't there, or no such table |
| 404 | | No agent by that name |
| 422 | `unreadable` | The file isn't an SQLite database, or SQLite can't read it read-only |

[Postgres databases](#when-it-fails) have more.

### Postgres databases

A [Postgres database](../guides/databases.md#postgres) is connected to one agent. `agent.toml` has the names of its addresses, and the Keychain has the addresses.

| Route | Does |
| --- | --- |
| `POST /api/v1/agents/<name>/data/test` `{"url": "postgresql://…", "read_url": "…"}` | Tries one or both addresses. Saves nothing. |
| `POST /api/v1/agents/<name>/data/reader` `{"url": "postgresql://…", "dry_run": true}` | Makes a login that can only read. With `dry_run`, only shows the SQL. |
| `POST /api/v1/agents/<name>/data` `{"title": "Subscribers", "url": "…", "read_url": "…"}` | Connects it (201). |
| `PUT /api/v1/agents/<name>/data/<id>` `{"title", "url", "read_url", "accept_unverified"}` | Changes what you send and keeps the rest. `"read_url": null` removes the read-only address. |
| `POST /api/v1/agents/<name>/data/<id>/check` `{}` | Tries it again now. Returns the database as the list has it. |
| `DELETE /api/v1/agents/<name>/data/<id>` | Disconnects it: its lines in `agent.toml` and its addresses. The database itself isn't touched. |

`/test` and `/reader` also take the `id` of a connected database, and use its saved addresses for the ones you leave out.

Only the computer itself can use these routes, except `/check`: a [paired phone](#over-the-network) gets 403 `mac_only`.

Testing answers:

```json
{"where": "db.example.com / main", "version": "18", "database": "main",
 "tables": 3, "writes": true, "tls": "verified",
 "read": {"where": "db.example.com / main", "version": "18", "database": "main",
          "tables": 3, "writes": false, "tls": "verified"}}
```

- `writes` says whether that login could change data, from the server's own list of what it may do. tlon doesn't try to write.
- `tables` counts the tables and views it can read.
- `read` is `null` without a `read_url`.

`/reader` answers `{"sql", "role"}`, plus `read_url` (the new login's address) and `read` (its test) when it made one. It's the only answer that has an address in it. Send it back in `read_url` to save it.

`POST`, `PUT` and `DELETE` commit `agent.toml`, and answer `{"database", "committed", "sha", "short", "pushed", "push_error"}`. They take `"push": true`, as [saving a file](#save-a-file) does. An address in them is tested first: if it doesn't work, nothing is saved. A `PUT` with only a `title` doesn't ask the server.

#### When a certificate can't be verified

A server shows a certificate, so that you know it's the real one. If tlon can't verify it, tlon stops before sending the login or anything else:

```json
{"error": "Can't tell whether db.example.com is the real server: its certificate is self-signed, which anyone can make for any name.",
 "reason": "unverified", "field": "url"}
```

Show that to the person. If they accept it, send the same request again with `"accept_unverified": true`. `/data`, `/data/test`, `/data/reader` and `PUT` take it. The connection is then encrypted, and `tls` is `unverified`.

- Accepting covers both addresses in the request. If it was needed, `agent.toml` gets [`certificate = "unchecked"`](agent-toml.md#postgres), and nothing asks again.
- `false` is the same as leaving it out: it doesn't take back what you accepted before.
- An address on another host or port isn't covered: it's `unverified` again, unless you accept again.
- When the server's certificate can be verified, a `PUT` that tests it removes the line.
- With `sslmode=verify-ca` or `verify-full` in the address, the server is refused (`tls`) whatever you accept. `sslmode=require` accepts nothing.
- A server on this machine (`localhost`, `127.0.0.1` or `::1`) needs no accepting.
- A server that asks for the password as plain text never gets it over a connection that isn't verified, accepted or not.

#### In the list

```json
{"id": "subscribers", "title": "Subscribers", "description": "",
 "kind": "postgres", "path": "", "origin": "declared", "exists": true,
 "size": null, "mtime": null, "tables": 3, "error": null,
 "status": "ok", "reason": null, "since": null,
 "where": "db.example.com / main", "version": "18", "tls": "verified",
 "login": "read-only", "read_address": true}
```

- `status` is `ok`, `failed`, or `checking` while tlon looks for the first time. Listing never waits for a server: ask again a moment later.
- tlon remembers what it found for an hour. It doesn't ask more often, so a database that sleeps when idle stays asleep. Opening it, or `/check`, asks again.
- When it failed, `error` says why in words, `reason` is one of the [reasons below](#when-it-fails), and `since` is when it started.
- `where` is the server and database, never the login.
- `login` is `read-only` or `can-write`: what the login that browses it could do. `read_address` says whether it has its own.

#### Browsing one

`tables`, `rows` and `query` work as for SQLite, with these differences:

- Each request is one transaction that Postgres itself keeps read-only, and it runs one statement: `SELECT`, `WITH`, `VALUES`, `TABLE`, `EXPLAIN` or `SHOW`. It uses the read-only address if there is one.
- In `tables`, and in a page of rows, `estimated: true` means the count is Postgres's estimate, because counting a big table is slow.
- Tables outside the `public` schema are named with theirs, such as `billing.invoices`.
- `download` is 400 `remote`: there's no file.

#### When it fails

| Status | `reason` | When |
| --- | --- | --- |
| 400 | `address` | It isn't a Postgres address. `field` says which one, `url` or `read_url` |
| 400 | `unverified` | Its certificate [can't be verified](#when-a-certificate-cant-be-verified), and nobody accepted that |
| 400 | `too_big` | The answer is over 32 MB |
| 400 | `remote`, `not_remote` | The route is for the other kind of database |
| 409 | `changed` | Someone else changed this database while yours was being tested |
| 502 | `no_answer` | The server didn't answer, or not as Postgres does |
| 502 | `password` | It refused the login |
| 502 | `no_database` | It has no database by that name |
| 502 | `tls` | It can't encrypt the connection, or the address asks for more than it can do (`sslmode=verify-full`, `channel_binding=require`) |
| 502 | `no_address` | The address isn't saved on this machine |
| 400 | `locked`, `no_address` | The same two, when you connect, change or test one |
| 400 | `not_allowed` | This login may not make another one (`/reader`) |
| 502 | `server` | Postgres answered with another error, given in `error` |
| 502 | `locked` | The Keychain couldn't be read |

No error has an address or a password in it.

## Actions

Apps can start runs and change jobs. Runs start in the background as `tlon` processes of their own, the same as from the CLI, so they keep going if `tlon serve` stops. A route that starts one answers once the run is recorded, with status 202 and the new run.

| Route | Does |
| --- | --- |
| `POST /api/v1/agents/<name>/jobs/<job>/run` `{}` | Runs a job now, as `tlon run <name> --job <job>`: its prompt and retries from `agent.toml`. Works while it's paused. 409 if that job is already running (two requests at once start one run; the other gets 409). |
| `POST /api/v1/agents/<name>/runs` `{"prompt": "…"}` | A one-off run with this prompt, as `tlon run <name> -p`. |
| `POST /api/v1/runs/<id>/retry` `{}` | Sends it again, as [`tlon retry`](cli.md#tlon-retry-run): a job's run runs the job as defined now; a one-off sends the same prompt in a new session; a resume follow-up sends the same message to the same session again. 409 while it, a retry of it, its job or its conversation is busy (or open in a chat); 400 for a chat or a prompt longer than tlon keeps. |
| `POST /api/v1/runs/<id>/resume` `{"message": "…"}` | Continues its conversation with a message, as `tlon resume <id> -p`. 409 while a chat in this server has it open or is opening it (send the message there), or a run is starting or still working in it. |
| `POST /api/v1/agents/<name>/jobs/<job>/pause` `{}` | Pauses a job. Returns the job, plus `warning` if pausing [doesn't apply yet](#pause-and-resume-jobs). |
| `POST /api/v1/agents/<name>/jobs/<job>/resume` `{}` | Resumes a paused job, from its next time (times missed while paused aren't caught up). Returns the job. |
| `POST /api/v1/agents/<name>/pause` `{}`, `/resume` `{}` | Pauses or resumes all of its jobs: `{"paused": true, "jobs": [...]}` (and `warning`, as above). 400 if it has none. |
| `PATCH /api/v1/agents/<name>/jobs/<job>` | [Edits a job](#edit-a-job). |

`<id>` may be a unique prefix of a run id. A started run (202):

```json
{"run_id": "1f0c…", "agent": "content-bot", "session_id": "1f0c…", "kind": "dream",
 "job": "dream", "mode": "run", "status": "running", "started_at": "…", "retry_of": "9f31…", "…": "…"}
```

That's a [run summary](#a-run-summary) plus `agent` and `session_id`. Follow it with `GET /runs/<run_id>` (its status, then its reply) or `GET /threads/<session_id>`. A retry has `retry_of`; a resume has `mode: "resume"`, `resumed_from` and the conversation's `session_id`. The `tlon` process's own output (its stderr, with the harness's) goes to `~/.tlon/logs/<agent>/<run_id>.err.log`. If the process exits before it records the run, you get a 502 with its last line of error; if it hasn't recorded it after 15 seconds, it's stopped and you get a 502, so it can't start later unseen. A double click or two windows can't start the same job, retry or resume twice: a run being started counts as running for its job, its conversation and the run it retries until it has recorded its start, so the second request gets 409. Starts of other jobs, runs or agents don't wait for it.

### Pause and resume jobs

Pausing only sets a flag in tlon (`~/.tlon/paused.json`, the same as [`tlon pause`](cli.md#tlon-pause-name-job)): launchd keeps the job, and its scheduled runs exit without running while it's paused. Jobs show it as `paused` in [agent status](#agent-status). Runs you start (run now, retry) still run.

Jobs installed by a tlon from before pausing existed run without `--scheduled`, so they never check the flag. Pausing one still sets the flag, and the response has a `warning` that says so and to run `tlon schedule` (launchd isn't touched). Its `state` is `out of date`; after `tlon schedule` the pause applies.

### Edit a job

`PATCH /api/v1/agents/<name>/jobs/<job>` with any of `schedule`, `prompt` and `retries`:

```json
{"schedule": "weekdays 08:30", "prompt": "Dream: follow the dreaming skill.", "retries": 2}
```

`push` is optional: the commit is pushed unless you send `"push": false` (see below).

tlon checks them as `agent.toml` would (a [schedule](../guides/jobs.md#schedule-format) such as `daily 07:00`, a non-empty prompt, retries from 0 to 5; anything else is a 400 and nothing changes), then rewrites only those lines of the job's `[jobs.<job>]` table, keeping everything else in the file as written. If the job is installed in launchd, it's updated, keeping the `tlon` and `PATH` that `tlon schedule` gave it.

If `agent.toml` was committed with no changes of its own, the edit is committed as `<agent>: edit <job> job (<fields>)`, the way [saving a file](#save-a-file) commits: only `agent.toml`, in a temporary index (other agents' staged work stays as it is), with the `Edited-in: tlon-app` line (so [commits](#commits) show it `by: "you"`). If the file has changes of its own, isn't in git or git doesn't track it, the edit is written but not committed (`committed: false`). Job edits are pushed by default, as they always were (apps from before `push` existed don't send it); `"push": false` commits without pushing. The push is a save's: only if the branch tracks a remote (else `pushed: false` with no error), after the commit and outside its locks, without pulling first or asking for a password or SSH host key, stopped after 60 seconds. If it fails, the answer is still 200, with `pushed: false` and `push_error`, the end of git's message with paths and remote addresses taken out; the commit stays. In particular, if someone else pushed first (a non-fast-forward), tlon doesn't pull or rebase: the commit goes out with the next push from that repository (an agent's, or yours after a `git pull --rebase`).

```json
{"job": {"name": "dream", "schedule": "weekdays 08:30", "…": "…"},
 "changed": true, "committed": true, "reinstalled": true, "pushed": true, "push_error": null}
```

`changed` is `false` when the values were already those. `warning` says why launchd couldn't be updated, if that failed (the file is saved; run `tlon schedule`). A job written in a form tlon can't edit safely, such as an inline table, gets a 400 asking you to edit `agent.toml` by hand.

| Answer | When |
| --- | --- |
| 400 | A bad field, as above; `push` not a boolean (`reason: "bad_args"`). Nothing changes. |
| 409 `repo_busy` | The repository is on a detached HEAD or in the middle of a rebase, merge, cherry-pick or revert (an agent pulling): the edit is refused, as a [settings](#save-the-settings) save is, rather than committed onto a half-done operation. Nothing is written; try again when it's done. |
| 409 | `repo_moved` (someone committed while tlon was committing), or `uncommitted` (the agent started writing `agent.toml` meanwhile), with `reason`, as for [saving a file](#save-a-file). Nothing is written. |
| 503 `busy` | Another git process held the repository's `index.lock` for 10 seconds. Nothing is written; try again. |

### Subagents

A Tau agent can hand tasks to subagents: helper agents with its model and tools that work on their own and report back (see Tau's subagents guide). Tau runs them; tlon passes the agent's settings and reads what they did.

- **Settings**: `[subagents]` in [agent.toml](agent-toml.md#subagents), else `subagents` in config.toml's `[defaults]` (see [tlon's settings](#tlons-settings)), else Tau's own settings (on with 2 levels, unless you changed them in Tau). tlon starts Tau with `TAU_SUBAGENTS` and `TAU_SUBAGENTS_MAX_DEPTH` for what its files set, and nothing for what they leave out, for chats and runs alike. A chat can change it for itself (`POST /chats/<id>/subagents`); that choice lasts until the chat ends, reloads included.
- **Live**: a chat's `subagent` events carry each subagent's summary as it changes. Its conversation is saved as it goes, so refetch `/threads/<session_id>/subagents/<id>` on its `subagent` events to show it live.
- **Saved**: Tau keeps each subagent beside the main session, in `<session>.subagents/` (`<id>.json`, the summary, and `<id>.jsonl`, its session). Subagents' conversations are not in [search](#search).

A summary:

```json
{"id": "3f2a9c1b7e04", "title": "Read payments service", "task": "In services/payments, …",
 "depth": 1, "parent_id": null, "background": false, "status": "done",
 "result": "3 retry sites: …", "error": null, "model": "gpt-6.2-sol",
 "created_at": "2026-12-13T10:21:04.120+00:00", "started_at": "…", "ended_at": "…",
 "turns": 4, "tool_calls": 9, "activity": null, "tokens": 18342, "cost_usd": 0.12}
```

`status` is `queued` (waiting for one of the 4 slots), `running`, `done`, `failed` or `stopped`. `depth` is 1 for the agent's own subagents, 2 for theirs; `parent_id` is the subagent that started it; `tool_call_id` the `agent` tool call that did. `activity` is the tool it's running. `tokens` and `cost_usd` count its model calls only (`cost_usd` `null` when free or unknown); a run's and a chat's recorded usage include them once a subagent ends.

`/threads/<session_id>/subagents/<id>` adds `conversation`: its turns, as a [thread's](#turns), from its first message (the task) to its final answer. 404 for an unknown id.

Steering one that has finished is a 409 `finished`; an unknown id is a 404; a Tau too old for subagents gets a 409 `unsupported`.

## Apps

An agent's [apps](agent-toml.md#appsid) are the pages and small web servers it declares in `agent.toml`, for tlon-app's Apps tab. A page is an HTML file in its folder; a server is a command that `tlon serve` runs only while you use it.

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}' \
  http://127.0.0.1:7777/api/v1/agents/financials/apps/dashboard/start
```

```json
{"id": "dashboard", "title": "Finance dashboard", "description": "Spending by month",
 "kind": "server", "data": ["finance"], "command": "uv run apps/dashboard/server.py",
 "status": "running", "port": 51234, "started_at": "2026-12-21T10:02:11+00:00",
 "last_used": "2026-12-21T10:02:11+00:00", "exit_code": null}
```

Then open `http://127.0.0.1:51234/`.

| Route | Does |
| --- | --- |
| `GET /api/v1/agents/<name>/apps` | Its apps, in `agent.toml`'s order: `{"apps": […]}`. |
| `GET /api/v1/agents/<name>/apps/<id>` | One app. |
| `POST /api/v1/agents/<name>/apps/<id>/start` `{}` | Starts a server app and answers once it's `running` or `failed` (about 30 seconds at most). If it's already starting or running, it's touched instead, and you get it as it is (a start already under way is waited for), so two windows share one server. |
| `POST /api/v1/agents/<name>/apps/<id>/stop` `{}` | Stops it: SIGTERM to its process group, then SIGKILL after 5 seconds. Returns it. |
| `POST /api/v1/agents/<name>/apps/<id>/touch` `{}` | Marks it used now. Send it every minute while a tab shows the app, so it isn't stopped as idle. Returns it. |
| `GET /api/v1/agents/<name>/apps/<id>/log?lines=200` | The last lines (1–2000) it printed since its latest start, stdout and stderr together: `{"id": "dashboard", "status": "running", "lines": ["tlon: starting uv run apps/dashboard/server.py on port 51234", "…"]}`. |

A page:

```json
{"id": "report", "title": "November report", "description": "", "kind": "page", "data": [],
 "page": "outputs/reports/2026-11.html", "exists": true, "mtime": "2026-12-01T09:12:03+00:00"}
```

`page` is the path as `agent.toml` writes it; fetch its bytes with [`/raw?path=`](#fetching-files) (HTML comes with a `sandbox` CSP). `exists` is `false`, and `mtime` left out, while the file isn't there. Starting, stopping, touching a page or asking for its log is a 400 `not_server`.

A server has `command` (as written) and:

| Key | Meaning |
| --- | --- |
| `status` | `stopped`: not running (not started since `tlon serve` started, stopped, idle, or it exited with 0). `starting`: started, its port doesn't accept connections yet. `running`: it does. `failed`: it exited before it listened, didn't listen within 30 seconds (then it's stopped), or exited with an error later. |
| `port` | Its port on `127.0.0.1` while it's `starting` or `running`; else `null`. A new start picks a new one. |
| `started_at`, `last_used` | Its latest start, and its latest start or touch; kept after it stops. `null` if it hasn't started since `tlon serve` did. |
| `exit_code` | Once it has ended: its exit code, or minus the signal that ended it (`-15` after a stop, `-9` if it had to be killed). A command that handles the stop itself ends with its own code: `uv run` gives 143. 127 if the command wasn't found. |
| `last_lines` | Only when `failed`: its last 20 lines of output. tlon's own lines start with `tlon: `, such as `tlon: exited with 1 before it was ready`. |

How `tlon serve` runs a server app:

- **Only when asked.** Never when `tlon serve` starts, and never on a timer.
- **No shell.** The command is split like a shell would, then run in the agent's folder, in a process group of its own, with `tlon serve`'s environment plus `PORT`, `HOST=127.0.0.1` and `TLON_AGENT=<name>`. Never with tlon's token. See [`agent.toml`](agent-toml.md#how-a-server-app-runs).
- **Stopped when idle.** 10 minutes after its latest start or touch.
- **Never outlives the server.** Every app stops when `tlon serve` exits: Ctrl-C, SIGTERM, or SIGHUP (a closed terminal, unless it runs under `nohup`). A server killed with `kill -9` can't stop them.
- **Its output** goes to `~/.tlon/logs/<agent>/apps/<id>.log`, rewritten at each start, and its last 200 lines are kept in memory.

On a [remote server](../guides/server.md), the app listens on that machine's `127.0.0.1`: forward its port as you do the API's (`ssh -N -L 9001:127.0.0.1:51234 myserver`), then open the local one.

| Answer | When |
| --- | --- |
| 400 `not_server` | Start, stop, touch or log of a page. |
| 400 | The agent's `agent.toml` doesn't load, for example a page outside its folder. |
| 404 `unknown_app` | The agent has no app with that id. |
| 404 | No such agent. |
| 503 `stopping` | `tlon serve` is exiting. |

## Backups

Copies of agents' databases and files: see the [guide](../guides/backups.md). `GET /api/v1/backups` answers from this machine alone, so it's quick and never asks the place:

```json
{"place": {"kind": "hf", "to": "hf://buckets/you/tlon-backups", "command": null, "restore_command": null,
           "url": "https://huggingface.co/buckets/you/tlon-backups", "machine": "my-mac"},
 "state": "ok", "bytes": 31412000, "error": null,
 "keep": 7, "new_agents": true, "time": "03:00", "next": "2026-12-25T03:00:00+01:00", "has_key": false,
 "agents": [{"name": "content-bot", "title": "Content Bot", "on": true, "private": false,
             "databases": 0, "files": 48, "bytes": 31000000, "encrypted": false, "plain_copies": 0,
             "last_ok": "2026-12-24T02:00:04+00:00", "last_try": "2026-12-24T02:00:01+00:00",
             "error": null, "running": false}]}
```

- `place` is `null` when backups aren't set up. `kind` is `hf`, `folder` or `command` (then `to` is the command). `machine` is this machine's folder there.
- `state` is `off`, `ok`, `running`, or `failing` as soon as an agent's last try failed.
- `error`, the whole one and each agent's, is `{"kind", "message", "since"}` or `null`. `kind` is `auth`, `missing`, `public`, `space`, `network` or `other`. The first sentence of `message` says what's wrong. `since` is when it began. A backup that was cut short is an error too, until the next one.
- `on` without a place is what would be chosen: every agent that isn't private. A private agent with no recovery key is `false`.
- `next` is `null` if the daily backup isn't scheduled.
- `plain_copies` is how many unencrypted copies a private agent has from before it was private.

An agent's [status](#agent-status) has `backup`: `null` when it isn't backed up, else `{"failing": false, "since": null}`. It's failing after 36 hours without a good copy, and then `problems` has a line with the word "backup".

| Route | Does |
| --- | --- |
| `GET /api/v1/backups/hf` | Whether the `hf` command is ready: `{"installed": true, "signed_in": true, "user": "you", "install": "uv tool install huggingface_hub", "login": "hf auth login"}`. The last two are the commands to show. |
| `PUT /api/v1/backups` | Any of `{"place": {"kind", "to", "command", "restore_command"}, "agents": {"diary": true}, "keep": 7, "new_agents": true}`. A place is checked, and its bucket made, before anything is saved (an empty `to` with `hf` is `you/tlon-backups`). Only agents sent as `true`, or already on, are backed up. The ones turned on get their first backup at once. Returns the same as `GET`, plus `warning` if the daily backup couldn't be scheduled. |
| `DELETE /api/v1/backups/place` | Stops. The copies stay. |
| `POST /api/v1/backups/run` `{"agents": ["diary"]}` | Backs up now, in the background (202). Without `agents`, every one that's on. |
| `GET /api/v1/backups/key` | The recovery key, `{"key": "…"}`, or `null`. For the key's routes, the token must be in the `Authorization` header. |
| `POST /api/v1/backups/key` `{}` | The same, making the key if there's none. |
| `PUT /api/v1/backups/key` `{"key": "…", "machine": "old-mac"}` | Saves a key you already have: this machine's, or with `machine`, the one that opens that machine's backups. |
| `GET /api/v1/backups/agents/<name>/copies?machine=` | [Its copies](#an-agents-copies). |
| `POST /api/v1/backups/agents/<name>/restore` | `{"database": "books", "copy": "20261224T020001Z"}` restores that copy and answers `{"kept": "data/books.before-restore.db"}`, where the current one was saved (`null` if there was none). `{"files": true}` puts back the files that aren't here: `{"restored": 12, "different": 3}`, where `different` ones were left alone. `machine` is optional in both. |
| `POST /api/v1/backups/agents/<name>/look` | `{"database", "copy", "machine"}` opens a copy to look inside: `{"look": "<id>"}`. |
| `GET /api/v1/backups/looks/<id>/tables`, `/rows` | As the agent's [tables](#tables) and [rows](#rows). `POST …/query` as its [queries](#queries). A look ends half an hour after its last use (404 `ended`), or with `DELETE /api/v1/backups/looks/<id>`. |
| `DELETE /api/v1/backups/agents/<name>/plain` | Deletes the unencrypted copies of a private agent. |

### An agent's copies

```json
{"machine": "my-mac", "machines": ["my-mac", "old-mac"],
 "databases": [{"id": "books", "title": "Books",
                "copies": [{"id": "20261224T020001Z", "at": "2026-12-24T02:00:01+00:00", "size": 380928,
                            "tables": 2, "encrypted": false}]}],
 "files": {"count": 3, "bytes": 32000, "at": "2026-12-24T02:00:04+00:00"}}
```

Newest first. `machines` are the ones with copies of this agent, and always this one. `tables` is `null` when it isn't known. `files` is `null` when there are none.

### When a backup route refuses

| Answer | When |
| --- | --- |
| 400 `bad_args` | A field that's wrong or unknown. |
| 400 `auth`, `missing`, `public`, `space`, `network`, `other` | The place in `PUT /backups` can't be used. Nothing was saved. |
| 400 `typo` | That isn't a recovery key. |
| 403 or 409 `outside` | The copy would go somewhere that isn't the agent's data. |
| 404 `unknown_agent`, `missing`, `ended` | No such agent, copy or look. |
| 409 `off` | Backups, or this agent's, are off. |
| 409 `busy` | A backup is running, or the agent is working or in a chat, or its database is locked. |
| 409 `key` | It needs a recovery key: turning on a private agent before there's one, or opening a copy locked with a key that isn't here. Ask for it and send it with `PUT /backups/key`. |
| 409 `other_key` | This machine has another recovery key already, and its backups need it. |
| 409 `manual` | Copies made by a command with no `restore_command`. `error` says where they are. |
| 409 `not_private` | `DELETE …/plain` for an agent that isn't private. |
| 422 `damaged` | The copy is damaged. Nothing was changed. |
| 502 | The place can't be reached now; `reason` is the error's kind. |

## Remote access

A phone uses the same API, through a second listener with rules of its own. It's off until you turn it on; [Use your phone](../guides/remote.md) explains it from your side.

### Turning it on and pairing

These routes answer only on `127.0.0.1`, with the token in the `Authorization` header (never `?token=`).

| Route | |
| --- | --- |
| `GET /api/v1/remote` | How it is (below) |
| `PUT /api/v1/remote` | Any of `on`, `port`, `local`, `phone_port` and `phone_addresses` (below); the others stay as they are. Answers like `GET`. It applies at once; a new `port` or `local` ends open connections. If the port can't be opened: 409 `reason: "port"`, and the settings stay as they were. A setting that isn't right: 400 `reason: "bad_args"`. Phones know the port and addresses they were paired with: if those no longer answer, pair them again. |
| `POST /api/v1/remote/pair` | A new one-time code, instead of any other. 409 `reason: "off"` while nothing is listening, `"no_address"` while `addresses` is empty. |
| `GET /api/v1/remote/pair` | What became of the code |
| `DELETE /api/v1/remote/pair` | Cancel it; answers `{}` |
| `DELETE /api/v1/remote/devices/<id>` | Unpair a device, ending its connections at once; answers `{}`, or 404 `reason: "unknown_device"` |

```json
{"on": true, "port": 7443, "local": false, "phone_port": null, "phone_addresses": [],
 "listening": true, "error": null, "name": "my-mac",
 "addresses": ["my-mac.local", "192.168.1.20", "100.101.102.103"],
 "fingerprint": "mZ0v…",
 "devices": [{"id": "3f9c0a1b2c4d", "name": "My phone", "paired_at": "2026-12-25T10:00:00+00:00",
              "last_seen": "2026-12-25T18:30:00+00:00", "connected": true}]}
```

- `listening` can be `false` while `on` is `true`: `error` says why (another program has the port), and tlon tries again every 10 seconds.
- `port` is the one tlon listens on: on every address, or with `local` on `127.0.0.1` only, for a forwarder such as [`tailscale serve`](../guides/remote.md#through-tailscale).
- `phone_port` is the port phones connect to, if it's another one than `port`; `null` if not.
- `phone_addresses` are the IP addresses or host names you chose for phones, without a port, 8 at most; empty (or `null` in a `PUT`) for those tlon finds.
- `addresses` (empty while not listening) are the ones a phone may try: `phone_addresses`; else the `.local` name, then this machine's network and VPN addresses, without loopback and link-local ones, 8 at most. With `local`, tlon finds only Tailscale's (`100.64.0.0/10` and `fd7a:115c:a1e0::/48`), since nothing else would answer; there are none while Tailscale is off.
- `fingerprint` is the SHA-256 of the certificate (DER), as base64url without padding; `null` while not listening.

`POST /remote/pair` answers:

```json
{"code": "pX3…", "expires_at": "2026-12-25T10:05:00+00:00",
 "text": "tlon://pair?v=1&n=my-mac&p=7443&a=my-mac.local&a=192.168.1.20&f=mZ0v…&c=pX3…"}
```

`text` goes in the QR code: `v` (always 1), `n` the machine's name, `p` the port (`phone_port`, else `port`), one `a` per address in `addresses`, `f` the fingerprint and `c` the code, each percent-encoded. Never log it or keep it. `GET /remote/pair` answers `{"state": "waiting", "expires_at": "…", "device": null}`. `state` is `none`, `waiting`, `paired` (then `device` is the new one) or `expired` (its 5 minutes are over, or it had 5 wrong tries).

### Over the network

The listener speaks TLS 1.3 only, on the port you chose, over IPv4 and IPv6 (with `local`, on `127.0.0.1` only, whatever forwards to it). Its certificate is self-signed: a client must compare the certificate's SHA-256 with the `f` it was paired with, on every connection, before sending anything. Every request needs a paired device's token, `Authorization: Bearer <token>`. Each connection carries one request.

`POST /api/v1/pair` is the only route without a token. It trades the code for one:

```json
{"code": "pX3…", "name": "My phone"}
```

```json
{"device": {"id": "3f9c0a1b2c4d", "name": "My phone", "paired_at": "2026-12-25T10:00:00+00:00", "last_seen": "2026-12-25T10:00:00+00:00"},
 "token": "kT9…", "machine": {"name": "my-mac", "version": "0.1.0"}}
```

The token is shown this once: tlon keeps only its SHA-256. The other routes are the ones on this page, with these differences:

| Status | `reason` | When |
| --- | --- | --- |
| 400 | `bad_args` | `/pair` without a `code`, or over 4 KB |
| 401 | `token` | No token, a wrong one, a removed device's, or any `?token=` in the URL. The answer comes later each time an address gets it wrong, up to 5 seconds. The token of `serve.json` doesn't work here, nor a device's on `127.0.0.1`. |
| 403 | `mac_only` | Only on the computer itself: anything under `/remote`, `/backups/key`, and connecting, testing, changing or disconnecting a [Postgres database](#postgres-databases) (`POST` to `/data`, `/data/test` and `/data/reader`, `PUT` and `DELETE` of `/data/<id>`). A device may still browse, query and `/check` one. |
| 403 | `origin` | The request has an `Origin` header. Web pages can't use this listener, and there's no CORS. |
| 403 | `wrong_code` | `/pair` with a wrong code |
| 404 | `not_pairing` | `/pair` while no code is active |
| 429 | `too_many` | The device has 64 connections open |
| 503 | `failed` | tlon can't read its list of devices, so it lets nobody in |

A connection that hasn't sent its token within 15 seconds is closed. So are the oldest of those when there are too many: 96 in all, or 32 from one address. Everyone who comes through a forwarder has the address `127.0.0.1`, so only the first limit counts there, and a wrong token makes the next wrong one's answer slower for everyone. A right token or code never waits.

### Tunnel to a server app

A server [app](#apps) listens on this machine's `127.0.0.1`, where a phone can't reach it. This route becomes a raw connection to it, for HTTP, WebSockets or anything else:

```http
GET /api/v1/agents/financials/apps/dashboard/tunnel HTTP/1.1
Host: my-mac.local
Connection: Upgrade
Upgrade: tlon-tunnel
Authorization: Bearer kT9…
```

```http
HTTP/1.1 101 Switching Protocols
Connection: Upgrade
Upgrade: tlon-tunnel
```

From there, bytes go both ways as they are, until either side closes, the app stops or the device is removed. [Start the app](#apps) first, and touch it while it's open, as on the Mac: a tunnel counts as one use, when it opens. Errors are JSON: 404 `unknown_app`, 400 `not_server` (a page), 409 `not_running`, 426 `upgrade` (without the `Upgrade` header) and 502 `unreachable`. It exists only over the network.

## Create an agent

`POST /api/v1/agents` does what [`tlon new`](cli.md#tlon-new-name) does, for apps:

```json
{"name": "reading-buddy", "title": "Reading Buddy", "description": "Keeps my reading list",
 "mission": "Summarise what I saved this week, every Sunday.", "harness": "tau",
 "model": "huggingface/moonshotai/Kimi-K3", "thinking": "high", "dream": true,
 "look": {"color": "teal", "shape": "drop", "top": "cap", "extra": "book"}}
```

Only `name` is required: lowercase letters, digits and hyphens. It's the agent's id and folder name, and never changes. The rest:

| Field | Default | Meaning |
| --- | --- | --- |
| `mission` | none | What goes in `MISSION.md`. Leave it out (or empty) and `MISSION.md` starts as `tlon new` writes it without `--mission`: the agent interviews you the first time you chat with it. |
| `title` | the name | The name apps show, any text on one line (up to 200 characters). Rename it later through [the settings](#save-the-settings). A line break is a 400. |
| `description` | `""` | One line, shown in listings. A line break is a 400. |
| `harness` | config.toml's `[defaults] harness`, or `tau` | `tau`, `pi` or `claude`. [tlon's settings](#tlons-settings) say which is the default. |
| `model` | config.toml's `[defaults] models`, else the harness's | Its model, in `[models]` for its harness (Tau: `provider/id`, from [Tau's models](#taus-models)). No spaces. |
| `thinking` | Tau's default for the model | Tau's thinking level, `thinking` in agent.toml (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Tau agents only. |
| `look` | worked out from the name and description, in a color no other agent has while one is free | How apps draw it: all four [parts](agent-toml.md#look). Written to `[look]` either way. From an app older than `shape`: `color`, `top`, `eyes`, `mouth`, `hands` and `extra`, saved as sent. |
| `dream` | `true` | Add the daily `dream` job, at the next free 15-minute slot from 07:00, and install it with the scheduler (launchd or systemd). |
| `path` | `~/.tlon/agents/<name>` | Create it in this folder instead (absolute, or starting with `~/`), in its own git repository, and list it in config.toml, as `tlon new --path` does. |
| `push` | `true` | Push the commit, as a save does: only if the branch tracks a remote, without pulling or asking for a password. |

The answer is 201 with the agent, as [`GET /agents/<name>`](#agent-status) returns it, plus how it was saved:

```json
{"name": "reading-buddy", "harness": "tau", "jobs": [{"name": "dream", "schedule": "daily 07:15", "…": "…"}],
 "…": "…", "committed": true, "pushed": true, "push_error": null}
```

The new folder is committed as `<name>: create agent` (an agent made with `path` gets its own repository, and config.toml's new line is committed to the home). `committed` is `false` if git couldn't commit it (or `path` is inside another repository: commit it there yourself). `pushed` and `push_error` work as for a [job edit](#edit-a-job). `warning` is there if launchd couldn't take the dream job: the agent is created, and `tlon schedule` installs the job later.

| Answer | When |
| --- | --- |
| 400 | A bad name, harness, model or thinking level (or a thinking level for an agent not on Tau), a `look` with a part missing, unknown or badly written, a field of the wrong type, an unknown field, a description with a line break, a relative `path`. Nothing is written. |
| 409 `exists` | An agent has that name already, or its folder exists and isn't empty. Nothing is written. |

Two requests at once (from the app and `tlon new` too) can't both take one name or the same dream time: creations take turns.

## tlon's settings

`GET /api/v1/settings`: `{"subagents": true, "subagents_depth": 1, "suggestions": true, "scoped_models": ["openai-codex/gpt-6.2-sol"], "harness": "tau", "harnesses": ["tau", "pi", "claude"]}`. `scoped_models` is the [scoped list](#scoped-models), one for every agent (`[]` when none). `subagents_depth` is the depth agents get when theirs doesn't say. `harness` is the harness [new agents](#create-an-agent) get unless they ask for another (config.toml's `[defaults] harness`, else `tau`); `harnesses` are the ones tlon knows. `subagents` is the default for agents whose `agent.toml` doesn't say (Settings › Chat in tlon-app). `subagents` is `true` when config.toml doesn't say (Tau's own default). `PUT /api/v1/settings` `{"subagents": false}` sets it: tlon rewrites that line of config.toml's `[defaults]` (everything else as written, line endings too) and commits only that file, as [settings saves](#agent-settings) are committed, then pushes if it can. `{"suggestions": false}` turns [suggested next messages](#suggested-next-messages) off for every chat, open ones too (`true` when config.toml doesn't say). `{"scoped_models": ["…/…"]}` sets the scoped list the same way (`provider/id` models; `[]` for none). Returns the settings. 400 `invalid` when config.toml doesn't parse or can't be edited safely; 409 `uncommitted` when it has changes not committed yet (try again once they are).

## Agent settings

The Settings tab of tlon-app edits a few keys of an agent's `agent.toml`: `title` (the name it shows; renaming), `description`, `private`, `ideas` and `[look]` for any agent, and for Tau agents `[models] tau`, `thinking`, `context`, `workspace_prompt` and `[subagents]`. Everything else (name, harness, skills, jobs) stays read-only here; jobs have [their own route](#edit-a-job). tlon writes `agent.toml` and nothing else: never a context file, never `CLAUDE.md`.

### Read the settings

`GET /api/v1/agents/<name>/settings`:

```json
{"hash": "<sha256 of agent.toml's bytes>", "name": "content-bot", "harness": "tau", "editable": true,
 "title": "Content Bot",
 "description": "Resurfaces and creates posts on X and LinkedIn", "model": "openai-codex/gpt-6.2-sol",
 "thinking": null,
 "context": ["MISSION.md", "USER.md", "MEMORY.md"],
 "context_files": [{"path": "MISSION.md", "link": false, "shared": false},
                   {"path": "USER.md", "link": true, "shared": true},
                   {"path": "MEMORY.md", "link": false, "shared": false}],
 "skills": {"path": ".agents/skills", "count": 6},
 "workspace_prompt": true, "workspace_prompt_text": "<tlon's workspace guide>",
 "subagents": null, "subagents_depth": null, "subagents_default": true,
 "look": {"color": "pink", "shape": "star", "top": "cap", "extra": "pencil"},
 "private": false, "ideas": true,
 "folder": "~/.tlon/agents/content-bot", "in_home": true, "git": true, "toml": "<agent.toml>"}
```

- `title` is the name to show: `title`, or the `name` when agent.toml has none.
- `model` is `[models] tau`, or `null` when Tau picks its own default.
- `thinking` is Tau's thinking level (`thinking`), or `null` for Tau's default for the model.
- `context` is the list exactly as `agent.toml` writes it. `context_files` has one entry per item: `link` when some part of the path in the agent's folder is a symlink, `shared` when the real file is outside the agent's real folder (the shared `USER.md`).
- `skills` is the `skills` key as written and how many skills (folders with a `SKILL.md`) it has; `null` without one.
- `subagents` is `[subagents] enabled` and `subagents_depth` its `max_depth`; `null` when unset, so the agent follows `subagents_default` (tlon's default) and 1 level.
- `look` is the saved [`[look]`](agent-toml.md#look), with only the parts the file has, or `null` without one. [The agent's status](#agent-status) has all four parts to draw.
- `private` is whether its data is only [backed up](#backups) encrypted (`private`).
- `ideas` is whether its jobs leave [ideas](#ideas) for what to ask it next.
- `workspace_prompt_text` is the workspace guide (`prompts/workspace.md`), even when turned off. It's `null` if this install has none.
- `folder` starts with `~` under your home folder; `in_home` is true for agents in the tlon home's `agents/`; `git` is true when the folder is in a git repository.
- `editable` is false for agents that don't run on Tau, and when `agent.toml` doesn't load, is missing (then `hash` is `null` and `toml` is empty) or is a symlink. In those last cases `error` has tlon's message, with the agent's folder shown as its name and other paths shortened (`~/…`) or hidden.

404 with `reason: "unknown_agent"` for an agent that isn't registered.

### Save the settings

`PUT /api/v1/agents/<name>/settings` (or `PATCH`, the same) with `base` (the `hash` you read) and only the fields that changed:

```json
{"base": "<hash>", "title": "Content Bot ✨", "description": "…", "model": "huggingface/moonshotai/Kimi-K2.5",
 "thinking": "high",
 "context": ["MISSION.md", "USER.md", "MEMORY.md"], "workspace_prompt": false,
 "subagents": true, "subagents_depth": 2,
 "look": {"color": "teal", "shape": "drop", "top": "cap", "extra": "book"},
 "private": true, "ideas": false, "dry_run": false, "push": false}
```

tlon rewrites only those keys, keeping everything else in the file as written: comments (also a comment at the end of a value it changes), jobs, blank lines, order and line endings (CRLF stays CRLF). A key that isn't there yet goes in its usual place (`title` and `description` after `name`, `context` after `harness`, `workspace_prompt` and `ideas` after the last top-level key, and a new `[models]` table before the first table, such as `[jobs.dream]`). `title` is trimmed; `null`, blank or the agent's `name` removes the line, so the title is the name again. Renaming never changes `name` or the folder. `workspace_prompt: true` or `ideas: true` (the default) removes the line, and `model: null` removes `tau` from `[models]`, and the table too when nothing else is in it. `thinking` goes after `context`; `null` removes it. `private: true` adds `private = true`, and `false` (the default) removes the line. `subagents` (true, false, or `null` to follow the default) and `subagents_depth` (1 or 2, or `null`) go in a `[subagents]` table the same way, as `enabled` and `max_depth`. `look` is the whole look: `[look]` ends up with exactly the parts you send, except that a look without a `shape` (an older app's) keeps the saved one, and `null` removes the table (one with comments of its own stays, empty, which counts as no look).

Some ways of writing `agent.toml` can't be edited without losing something, so they get a 400 `invalid` asking you to edit the file by hand: a value that spans lines with comments inside it (say a `context` list with a comment per item; `field` is that field), and models set on one line (`models = { tau = "…" }` or `models.tau = "…"`; `field: "model"`), or a look (`field: "look"`).

Before writing, tlon checks that the new `agent.toml` loads, the same way every run loads it. It doesn't check the model against [Tau's list](#taus-models): that's for the app to warn about.

With `"dry_run": true` nothing is written:

```json
{"toml": "<the new agent.toml>", "diff": "--- a/agent.toml\n+++ b/agent.toml\n@@ -5,7 +5,7 @@\n…", "changes": ["model"]}
```

`diff` is a unified diff of `agent.toml` as one string (empty when nothing changes). `changes` lists the fields whose values change, in the order `title`, `description`, `model`, `thinking`, `context`, `workspace_prompt`, `subagents`, `subagents_depth`, `look`, `private`, `ideas`; a field sent with its current value isn't one.

Otherwise tlon commits only `agent.toml`, the same way [saving a file](#save-a-file) does (in a temporary index, never touching other agents' work, with the `Edited-in: tlon-app` line and the same `push` flag), as `<name>: settings: <changes joined by ", ">`:

```json
{"hash": "<new hash>", "sha": "<full sha>", "short": "5e1f2a0", "committed": true, "changes": ["model"],
 "pushed": false, "push_error": null}
```

`committed` is false, and `sha` and `short` are `null`, when nothing changed, and when there's nothing to commit to: the folder isn't in git, or git doesn't track `agent.toml` (ignored, or never added). Then the file is written, not committed. With `push`, a branch that tracks no remote isn't pushed and that's no error (`pushed: false`, `push_error: null`). `push_error` has paths and remote addresses taken out.

| Answer | When |
| --- | --- |
| 400 `bad_args` | A field of the wrong type, an unknown field, `base` missing, or `dry_run`/`push` not a boolean. |
| 400 `invalid` | The new `agent.toml` wouldn't load, or can't be edited safely: `{"error": "GONE.md doesn't exist", "reason": "invalid", "field": "context", "path": "GONE.md"}`. `field` is `title` (two lines, a control character, or over 200 characters), `description`, `model`, `thinking`, `context`, `workspace_prompt`, `subagents`, `subagents_depth` or `look` (an unknown or badly written part), or `null` when the problem is elsewhere in the file (or `agent.toml` is missing). `path` is there when the problem is one context entry: that entry, as you sent it. For example: a context file that doesn't exist, one listed twice, a file whose real place is outside the agent's folder (a link in the folder to a file elsewhere, such as `USER.md`, is fine; a file reached through a linked folder isn't, unless `agent.toml` already lists it), or an empty model. Nothing is written. |
| 400 `not_tau` | The agent doesn't run on Tau, and you sent a field other than `title`, `description`, `private`, `ideas` and `look` (those save for any agent). |
| 404 `unknown_agent` | No agent by that name is registered. |
| 409 `changed` | `agent.toml` changed since `base`. Nothing is written. |
| 409 `symlink` | `agent.toml` is a symlink (on disk, or in git's last commit): edit the file it points to by hand. |
| 409 | `uncommitted` (`agent.toml` has changes git hasn't committed), `repo_busy` or `repo_moved`, as for [saving a file](#save-a-file). |
| 503 `busy` | The repository's locks are held, as for saving a file. |

A `changed` answer:

```json
{"error": "content-bot's agent.toml changed since you opened it", "reason": "changed", "hash": "<current hash>",
 "theirs": {"short": "a1b2c3d", "subject": "content-bot: settle on Kimi", "by": "agent", "when": "…"},
 "overlap": false}
```

`theirs` is the commit that made the file what it is now (`by` as in [commits](#who-changed-it)), or `null` if that change isn't committed. `overlap` is true when a field you sent changed between `base` and now. tlon knows `base`'s text if this server showed it (from a read, dry run or save) or from the file's last 50 versions in git; if it can't tell, `overlap` is true. To save on top of theirs, send the same fields again with the new `hash`.

### Tau's models

`GET /api/v1/tau/models?agent=<name>` asks Tau which models it can use: the providers it's signed in to.

```json
{"providers": [{"name": "openai-codex", "default": true,
                "models": [{"id": "gpt-6.2-sol", "name": "GPT 6.2 Sol",
                            "thinking_levels": ["off", "low", "medium", "high", "xhigh"], "thinking_default": "medium"},
                           {"id": "gpt-6.1", "name": "gpt-6.1", "thinking_levels": [], "thinking_default": null}]},
               {"name": "huggingface", "default": false, "models": [{"id": "moonshotai/Kimi-K2.5", "name": "Kimi K2.5"}]}],
 "default": {"provider": "openai-codex", "id": "gpt-6.2-sol"}, "cached": false,
 "scoped": {"models": ["openai-codex/gpt-6.2-sol"]}}
```

Providers and models are in Tau's order. `default` is the model Tau uses when an agent names none (`null` if Tau didn't say), and its provider has `"default": true`.

`thinking_levels` are the model's thinking levels (`[]`: none), and `thinking_default` the one a conversation started on it uses (`null` for none). A Tau from before [huggingface/tau#837](https://github.com/huggingface/tau/pull/837) doesn't say: then both are missing, and the levels are known only once a chat runs on the model ([`thinking`](#thinking)).

`scoped` is the [scoped list](#scoped-models), the same for every agent (`models` is `[]` when there's none).

#### Scoped models

A short list of models the app offers first, and steps through with Ctrl+P: one list for every agent, `scoped_models` in config.toml's `[defaults]`, saved with [tlon's settings](#tlons-settings). It's tlon's list: Tau's own (`/scoped-models` in its terminal UI) is separate, and tlon doesn't change it.

tlon starts `tau --cwd <folder> --mode rpc` in the agent's folder (without `agent`, in the tlon home), sends `get_state` and `get_available_models`, and lets it exit. It never sends `set_model`, which would change Tau's saved default. It runs Tau with `TAU_OFFLINE=1`, so Tau answers from its own caches and makes no network call: it never refreshes a sign-in. Tau's RPC mode always makes a session (an empty transcript, a lock and an index entry), so tlon also sets `TAU_HOME` to a temporary folder only you can read: copies of your Tau folder's files and its `state`, empty `sessions`, `logs` and `cache`, and links to its other folders (extensions, prompts, themes). That folder is deleted afterwards, and nothing in it goes back: tlon never writes your Tau folder. Temporary folders a killed tlon left behind are deleted after an hour.

If Tau can't answer that way (for example its default provider isn't signed in, or its offline cache lacks the default model), tlon asks `tau providers` instead and answers from its table: the providers whose credentials aren't `missing`, each with its default model first and the models Tau knows built in (their names are their ids). That answer adds `"partial": true` and a `note` to show; `default` is `null` there when Tau's default provider isn't signed in. Only when both fail is it a 502.

Answers are kept in memory for 5 minutes per folder (`cached: true`); `refresh=1` asks Tau again. Tau is asked for one folder at a time, and requests for the same folder while it's being asked share that answer.

| Answer | When |
| --- | --- |
| 502 `tau_failed` | Tau didn't start, stopped, or didn't answer within 20 seconds: `{"error": "tau stopped before it answered: …", "reason": "tau_failed", "stderr": "<the end of Tau's error output>"}`, with paths shortened or hidden. |
| 404 `unknown_agent` | No agent by that name is registered. |
| 400 `not_tau` | The agent doesn't run on Tau. |

## Context files

An agent's context files (`MISSION.md`, `MEMORY.md`, `USER.md`, …) and its skills' `SKILL.md` are in git, so apps can show who changed them and when, what a dream changed, edit them, and undo a change. Everything here comes from git: in the tlon home that's the one repository all home agents share.

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:7777/api/v1/agents/content-bot/history?path=MEMORY.md&limit=2"
```

```json
{"path": "MEMORY.md",
 "commits": [{"sha": "ce1d4b7…", "short": "ce1d4b7", "date": "2026-12-08T10:35:02+01:00",
              "subject": "content-bot: record recent cross-platform post results", "by": "agent",
              "added": 4, "removed": 0},
             {"sha": "dd7a4e8…", "short": "dd7a4e8", "date": "2026-12-08T07:02:14+01:00",
              "subject": "DREAM(content-bot): Record sent harness copy and clarify Buffer review",
              "by": "dream", "added": 2, "removed": 0}]}
```

| Route | Does |
| --- | --- |
| `GET /api/v1/agents/<name>/files?path=` | The file's text, plus `hash`, `editable`, `shared` and `link` (below). |
| `GET /api/v1/agents/<name>/context` | Every context file and skill, with its last change, and the last dream. |
| `GET /api/v1/agents/<name>/history?path=&limit=50` | The commits that changed one file, newest first, across renames (`limit` 1–500). 404 for a path that isn't one of its context files or skills. |
| `GET /api/v1/agents/<name>/commits?limit=20&by=dream&context=1` | Commits that touch the agent's files, newest first (`limit` 1–500; `by` is optional: `dream`, `you` or `agent`; `context=1` keeps only commits that touch its context files or skills). |
| `GET /api/v1/agents/<name>/commits/<sha>` | One commit's changes to the agent's files, with diffs. |
| `POST /api/v1/agents/<name>/files/diff?path=` `{"text": "…"}` | What saving `text` would change. Writes nothing. |
| `POST /api/v1/agents/<name>/files/merge?path=` `{"base": "…", "text": "…"}` | Your edits merged onto the file as it is now. Writes nothing. |
| `PUT /api/v1/agents/<name>/files?path=` | [Saves a file](#save-a-file) and commits only it. |
| `POST /api/v1/agents/<name>/commits/<sha>/revert` | [Undoes a commit](#undo-a-change) in a new commit. |

### Paths and links

`path` is what `/files?path=` takes: a context file as `agent.toml` lists it (`MEMORY.md`), the agent folder's `AGENTS.md` (listed even when `agent.toml` doesn't name it, since every harness loads it), or `skills/<skill>/SKILL.md`.

- **A symlink is followed.** In the tlon home every agent's `USER.md` links to the shared `~/.tlon/USER.md`: its history and diffs are the real file's, saving writes the real file, and it's `shared: true`. A skill folder that links elsewhere in the same repository (such as `shared/skills/dreaming`) works the same way.
- **A file that isn't UTF-8 text** is shown with replacement characters (�) and has `editable: false`, since saving it would change bytes you didn't edit.
- **A skill linked from another repository** (say `content-ledger -> ~/repos/content-ledger/skills/content-ledger`) has `link` set to that folder and `editable: false`. Its history comes from the repository it's in, named by `repo`. Saving it here, or undoing one of its commits, is a 400; edit it through [a skill's files](#a-skills-files), which commits it in its own repository.

**The agent's files** are everything in its folder, plus the real files of its context files and skills that live elsewhere in the same repository (so the shared `USER.md` counts). Other agents' folders never count, even when a commit changes them too: a dream of one agent that also touched another agent's `MEMORY.md` shows only its own files, counts only their lines, and an undo leaves the other agent's change alone.

### Who changed it

Every commit is a Commit object. `by` says who made it:

| `by` | When |
| --- | --- |
| `dream` | The subject starts with `DREAM(`, as the dreaming skill writes them. |
| `you` | The message has the line `Edited-in: tlon-app`: tlon adds it to every commit it makes for an app (saves, undos, settings and job edits). |
| `agent` | Anything else. |

```json
{"sha": "dd7a4e803e1d…", "short": "dd7a4e8", "date": "2026-12-08T07:02:14+01:00",
 "subject": "DREAM(content-bot): Record sent harness copy and clarify Buffer review",
 "title": "Record sent harness copy and clarify Buffer review",
 "by": "dream", "added": 5, "removed": 3}
```

`title` is the subject without this agent's own `<name>: ` or `DREAM(<name>): ` prefix (another agent's prefix stays).

`date` is the committer date as git has it (ISO 8601, with its own offset). `added` and `removed` are the lines changed in the files the response is about: the one file in a history, the agent's files in a list of commits. Binary files count 0. Merge commits are left out of histories and lists.

### Context and skills

`GET /api/v1/agents/<name>/context`:

```json
{"files": [{"path": "MEMORY.md", "kind": "context", "name": "MEMORY.md",
            "description": "Content results", "bytes": 5534,
            "modified": "2026-12-08T09:35:02+00:00", "editable": true, "shared": false,
            "link": null, "repo": "/Users/you/.tlon", "last": {"sha": "…", "by": "agent", "…": "…"}},
           {"path": "skills/content-ledger/SKILL.md", "kind": "skill", "name": "content-ledger",
            "description": "Search and analyze everything Alejandro has published…",
            "editable": false, "shared": false,
            "link": "/Users/you/repos/content-ledger/skills/content-ledger",
            "repo": "/Users/you/repos/content-ledger", "last": {"…": "…"}, "…": "…"}],
 "last_dream": {"sha": "dd7a4e8…", "by": "dream", "added": 5, "removed": 3, "…": "…",
                "files": [{"path": "MEMORY.md", "added": 2, "removed": 0},
                          {"path": "skills/buffer-publishing/SKILL.md", "added": 2, "removed": 2}]},
 "git": true}
```

Context files come first: `AGENTS.md` (when the folder has one and `agent.toml` doesn't name it), then `agent.toml`'s order. Skills follow, by name. `description` is a skill's front-matter `description`, or a context file's first line (without `#`), and may be `""`. `last` is the newest commit that changed the file, and `last_dream` the newest dream commit, with the files it changed. An agent whose folder isn't in a git repository has `git: false`, `last: null` and `last_dream: null`.

### History of a file

`GET /history?path=` returns `{"path": …, "commits": [Commit, …]}` newest first, following the file across renames. `added` and `removed` are that file's lines.

### Commits

`GET /commits` returns `{"commits": [{Commit, "files": [{"path", "added", "removed"}]}]}`: commits that changed the agent's files, newest first, filtered by `by` if you pass it. With `context=1` it keeps only the commits that changed one of its context files or a file in one of its skills (a skill is a folder with a `SKILL.md`; git gets those paths, so this stays fast), for a "how its context changed" list (the commit's `files` still lists all of the agent's files it changed).

A file's `path` is its context path (`MEMORY.md`, `skills/dreaming/SKILL.md`) when it is one; otherwise it's relative to the agent's folder (`drafts/x.md`), or relative to the repository for a shared file outside it.

### One commit

`GET /commits/<sha>` takes a full or short sha:

```json
{"sha": "dd7a4e8…", "short": "dd7a4e8", "date": "…", "subject": "DREAM(content-bot): …",
 "by": "dream", "added": 5, "removed": 3,
 "body": "- MEMORY.md: Record the five-to-nine-entry harness thread changes…",
 "run_id": "be6ee0dc-55a4-4127-bd29-56712fbd5aaa", "parent": "1dd3be3…",
 "files": [{"path": "MEMORY.md", "context": true, "change": "modified", "added": 2,
            "removed": 0, "binary": false,
            "diff": ["@@ -12,6 +12,8 @@ ## Content results", " ## Content results", "+- 2026-12-07 …"],
            "diff_truncated": false,
            "changed_since": [{"sha": "ce1d4b7…", "short": "ce1d4b7", "date": "…",
                               "subject": "content-bot: record recent cross-platform post results",
                               "by": "agent"}]}]}
```

- Only the agent's files are listed. 404 if the sha is unknown or changed none of them. A commit of a linked skill's repository (from its history) works too: its files are named `skills/<skill>/…`.
- `body` is the message without its subject. `parent` is the first parent (`null` for the first commit).
- `run_id` is the agent's run that was going when the commit was made (its start and end contain the commit's author date), or `null`. Commits made from an app (`by: "you"`) have `null`.
- `context` says whether `path` is one of the agent's context files or skills. `change` is `added`, `modified`, `deleted` or `renamed` (`path` is the new name).
- `diff` holds the unified diff's lines from the first `@@` on, the same lines as an edit in a [thread](#turns): `@@` hunk headers, then lines starting with ` `, `-` or `+`. It stops after 4,000 lines, with `diff_truncated: true`. Binary files have `binary: true` and no diff.
- `changed_since` lists the later commits (up to `HEAD`) that changed the same file, newest first, so an app can warn that undoing this may not be clean.

### Diff and merge

Both read the file as it is on disk now and write nothing. Each returns the file's current `hash`, the sha256 of its bytes, which is what saving checks. A change to the newline at the end of the file counts as a changed line, as it does in the commit.

`POST /files/diff?path=` with `{"text": "…"}` compares the file with `text`:

```json
{"diff": ["@@ -1,2 +1,3 @@", " # Mission", "-Write posts.", "+Write good posts.", "+Daily."],
 "added": 2, "removed": 1, "hash": "9f2c…"}
```

`POST /files/merge?path=` with `{"base": "<the text you started from>", "text": "<your text>"}` applies your edits to the file as it is now, with `git merge-file`: `{"text": "<merged>", "conflicts": 0, "hash": "…"}`. Use it when a save got a 409 because the agent changed the file meanwhile. Overlapping edits are left as standard conflict markers, yours first:

```text
<<<<<<< yours
- line nine
=======
- line 9
>>>>>>> saved
```

### Save a file

`PUT /api/v1/agents/<name>/files?path=MEMORY.md`:

```json
{"text": "<the whole new file>", "base": "<hash from when you opened it>",
 "message": "fix the Buffer note", "push": false}
```

tlon commits only that file, with the message `<name>: <message>` and an `Edited-in: tlon-app` line, then writes it (keeping its mode; through the `USER.md` link to the real file). A message that already starts with `<name>: ` isn't prefixed twice.

The commit is built without touching the repository's index (in a temporary one, with `commit-tree`), and the branch moves only if nobody committed meanwhile. So other agents' staged or unstaged work stays exactly as it is, and an agent committing at the same moment can't take your change into its commit. Then the file is written and only its own index entry is updated. Git hooks don't run for these commits.

```json
{"path": "MEMORY.md", "hash": "<new hash>",
 "commit": {"sha": "…", "short": "5e1f2a0", "subject": "content-bot: fix the Buffer note", "by": "you",
            "added": 1, "removed": 1, "date": "…"},
 "pushed": false, "push_error": null}
```

| Answer | When |
| --- | --- |
| 400 | The file isn't `editable` (a linked skill, or a file that isn't UTF-8 text), `text` isn't a string or is over 1 MB, `message` is empty, `base` is missing, or `push` isn't a boolean. |
| 409 | Nothing was written. `reason` says why (see the table below); for `changed` the error also has the current `hash` and `changed_by`, the newest commit that changed the file (or `null`): `{"error": "MEMORY.md changed since you opened it", "reason": "changed", "hash": "…", "changed_by": {"sha": "…", "…": "…"}}`. [Merge](#diff-and-merge) your edits onto it and save again with the new hash. |
| 503 | Another git process (often an agent committing) held the repository's locks for 10 seconds in all. Nothing changed; try again. tlon never deletes a lock. |
| 200, `commit: null` | `text` is what the file already holds (nothing is written), or the file isn't in a git repository (it's written, not committed). |

With `"push": true` tlon runs `git push` after committing, if the branch tracks a remote (else it's skipped, with no error) (other saves and undos don't wait for it), without pulling first and without asking for a password or SSH host key (`BatchMode`, unless you set your own `GIT_SSH_COMMAND` or `core.sshCommand`). If it fails or takes over 60 seconds, the answer is still 200, with `pushed: false` and `push_error`, the end of git's message; the commit is safe.

Every 409 from saving or undoing has a `reason`:

| `reason` | Means |
| --- | --- |
| `changed` | Save: the file changed since `base` (it has `hash` and `changed_by`). |
| `uncommitted` | The file has changes git hasn't committed (on disk or staged), so the agent may be writing it: `{"error": "MEMORY.md has uncommitted changes (the agent may be writing it); try again after it commits", "reason": "uncommitted", "files": ["MEMORY.md"]}`. Saving would commit the agent's half-done work as yours, so try again after it commits. |
| `repo_busy` | The repository is on a detached HEAD or in the middle of a rebase, merge, cherry-pick or revert (an agent pulling). Try again when it's done. |
| `repo_moved` | Someone committed while tlon was saving. Try again. |
| `overlap` | Undo: later commits changed the same lines (`files`). |
| `already_undone` | Undo: the files already are as the undo would make them (`files`). |
| `symlink` | A folder on the way to the file is now a symlink (say a skill that became a link to another repository), so writing it could change files outside the repository (`files`). |

### A skill's files

An editor can open every file of a skill, not just its `SKILL.md`: its scripts, references and templates, in a file tree. These routes work for any skill of the agent, including one whose folder is a link out of the agent's folder (the shared `dreaming` skill, a skill kept in another repository), which `/raw` and `/dir` refuse. Paths are relative to the skill's folder.

| Route | Does |
| --- | --- |
| `GET /api/v1/agents/<name>/skills/<skill>/dir?path=` | A folder of the skill (`""` for its top), shaped as [`/dir`](#listing-folders), plus `skill`. |
| `GET /api/v1/agents/<name>/skills/<skill>/raw?path=` | A file's bytes, as [`/raw`](#fetching-files) sends them. |
| `GET /api/v1/agents/<name>/skills/<skill>/files?path=` | A file's text, with `hash`, `editable`, `link`, `repo` and `shared_by` (below). |
| `PUT /api/v1/agents/<name>/skills/<skill>/files?path=` | Saves the file and commits only it, as [saving a file](#save-a-file) does. |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:7777/api/v1/agents/content-bot/skills/dreaming/files?path=SKILL.md"
```

```json
{"skill": "dreaming", "path": "SKILL.md", "text": "---\nname: dreaming\n…",
 "hash": "9f2c…", "editable": true, "link": "/Users/you/.tlon/shared/skills/dreaming",
 "repo": "~/.tlon", "shared_by": ["reading-buddy"]}
```

- `link` is the folder a linked skill really is (`null` if the skill isn't a link), `repo` the git repository that holds the file (`null` if none), and `shared_by` the other agents whose skill is the same folder. Before saving a shared skill, say who else it changes.
- `editable` is `false` for a file that isn't UTF-8 text or is over 1 MB (then `text` is its first MB and `hash` is `null`).
- Everything stays in the skill's real folder: a path with `..` that leaves it, a link inside it that leads out, and anything in a `.git` folder are a 403 with `reason: "outside"` (a file with other hard links: `linked`), and nothing is read or written. A skill the agent doesn't have, or a missing file, is a 404 with `reason: "missing"`.
- Saving takes the same body (`text`, `base`, `message`, `push`) and gives the same answers and 409 reasons as [saving a file](#save-a-file), with `skill` and `path` added. The commit is `<name>: <message>` with an `Edited-in: tlon-app` line, made in the repository that holds the file (the tlon home for the shared skills, the other repository for a skill linked from one), and only that file is in it: other agents' staged or unstaged work there stays as it is. A file git doesn't track can't be saved (409 `uncommitted`); a file outside git, or ignored by it, is written without a commit. `"push": true` pushes that repository.

### What it reads automatically

At every start an agent also reads things that aren't in its `agent.toml`. A chat lists them in [`context_auto`](#chat), and these routes open them:

| Route | Does |
| --- | --- |
| `GET /api/v1/agents/<name>/context/auto?path=` | One file's text. |
| `GET /api/v1/agents/<name>/context/auto/dir?path=` | A folder of a global skill, shaped as [`/dir`](#listing-folders), plus `skill`. |
| `PUT /api/v1/agents/<name>/context/auto?path=` | Saves a file in `~/.agents`: `{"text", "base"}`, where `base` is the `hash` you read. |

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:7777/api/v1/agents/content-bot/context/auto?path=~/.agents/AGENTS.md"
```

```json
{"path": "~/.agents/AGENTS.md", "source": "global", "file": "/Users/you/.agents/AGENTS.md",
 "text": "Be concise.\n", "hash": "5d1e…", "editable": true, "link": null}
```

What's listed, by `source`:

- `tlon`: `workspace.md`, tlon's [workspace guide](../guides/context.md#added-automatically), unless `agent.toml` has `workspace_prompt = false`. Every harness gets it.
- `global`: what Tau loads by itself, so only for Tau agents (an agent on Claude Code or pi lists just the note):
    - `AGENTS.md` in `~/.agents` and in Tau's folder (`~/.tau`, or `$TAU_HOME`), and Tau's `SYSTEM.md` and `APPEND_SYSTEM.md`.
    - `AGENTS.md` in the folders above the agent's, from the project's root down (the nearest folder with a `.git`, `pyproject.toml`, `uv.lock`, `setup.py` or `package.json`).
    - The same files in the agent's own `.tau/` folder, and `.agents/AGENTS.md`. The agent's `.tau/SYSTEM.md` replaces Tau's.
    - Each skill in `skills/` in `~/.agents` and Tau's folder. A skill in `~/.agents` hides one of the same name in Tau's folder, and the agent's own skill hides both.

A file that's already one of the agent's context files or skills isn't listed again. The list supposes that Tau trusts the agent's folder, as `context_read` does; [if it doesn't](../troubleshooting.md), Tau skips the files in the project.

About the routes:

- `path` is an item's `path` from `context_auto`, or a file in a listed skill's folder (`~/.agents/skills/web-search/scripts/go.py`). It starts with `~/`, or `/` if it's outside your home folder. A skill's own path means its `SKILL.md`; the answer's `path` says so. `/dir` gives every `path` in the same form.
- Anything that isn't listed is a 404 with `reason: "missing"`. In a skill, the rules of [a skill's files](#a-skills-files) apply: what leads out of its folder is a 403 (`outside`, or `linked`).
- `file` is where the file is on disk. `link` is the real file, or the skill's real folder, if a link leads elsewhere, else `null`.
- `editable` is `true` only for UTF-8 text files of up to 1 MB that are really in `~/.agents`. The note, Tau's folder, the folders above the agent's, and links that lead out of `~/.agents` are read-only: saving is a 403 with `reason: "read_only"`. Over 1 MB, `text` is the first MB and `hash` is `null`.
- Saving answers `{"path", "hash", "commit": null}`. It never makes a commit, even if a git repository holds the file, so there's no history or undo in tlon. If the file changed since `base`, it's a 409 with `reason: "changed"` and the new `hash`. It can't create files.
- A global file changes every agent that reads it: say so before saving.

### Undo a change

`POST /api/v1/agents/<name>/commits/<sha>/revert`, with any of:

```json
{"paths": ["MEMORY.md"], "reason": "the dream dropped a rule I want", "push": false}
```

tlon makes a new commit that reverses what `sha` changed in the agent's files, or only in `paths` (paths as the [commit](#one-commit) lists them). Like `git revert`, it keeps later changes elsewhere in the same files. It commits only those files, as `<name>: undo “<subject>” (<short>)` (plus ` in <path>` when `paths` has one), with `reason` as the body and the `Edited-in: tlon-app` line. The commit is built the same way as a [save](#save-a-file)'s, so other agents' work in the repository is never touched.

```json
{"commit": {"sha": "…", "subject": "content-bot: undo “…” (dd7a4e8) in MEMORY.md", "by": "you", "…": "…"},
 "reverted": "<full sha>", "files": ["MEMORY.md"],
 "pushed": false, "push_error": null}
```

To redo, undo the undo: revert the commit it returned.

| Answer | When |
| --- | --- |
| 400 | The repository's first commit, a merge commit, a commit that isn't in the current branch's history, a linked skill's commit, or a path the commit didn't change. |
| 404 | The sha is unknown or changed none of the agent's files. |
| 409 | Nothing is changed; `reason` says why. A later commit changed the same lines: `{"error": "Later changes to MEMORY.md overlap this one; edit the file instead", "reason": "overlap", "files": ["MEMORY.md"]}`. Or one of the files has uncommitted changes (`uncommitted`), it's already undone (`already_undone`), it's behind a symlink now (`symlink`), or the repository is busy or moved (`repo_busy`, `repo_moved`). |
| 503 | The repository's locks are held, as for saving. |

Saves and undos run one at a time; reads don't wait for them.
