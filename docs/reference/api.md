# Local API

`tlon serve` runs a JSON API on your Mac for apps such as tlon-app. It reads the same files as the CLI, so it shows the same agents, runs and jobs, and it lets apps [chat](#chat) with Tau agents. Actions (run a job now, resume, pause) come next.

```bash
tlon serve              # http://127.0.0.1:7777/api/v1
tlon serve --port 0     # any free port
```

## Starting it from an app

`tlon serve` prints one JSON line on stdout when it's ready, and writes the same to `~/.tlon/.cache/serve.json` (readable only by you):

```json
{"url": "http://127.0.0.1:7777/api/v1", "token": "…", "api": "v1", "pid": 4242}
```

An app can start `tlon serve --port 0` itself and read that line, or attach to a server that's already running by reading `serve.json`. Check that the pid is alive or call `GET /api/v1` first: a server that was killed with `kill -9` leaves a stale file. Stop it with SIGTERM or Ctrl-C; either one removes the file.

Set `TLON_SERVE_TOKEN` to choose the token instead of getting a random one.

## Access

| Rule | Why |
| --- | --- |
| Listens on `127.0.0.1` only | Nothing else on the network can reach it. |
| Every request needs the token: `Authorization: Bearer <token>`, or `?token=<token>` where headers can't be set (EventSource) | Other programs and websites can't read your agents. |
| Requests must be addressed to `127.0.0.1:<port>` or `localhost:<port>` | Blocks DNS rebinding. |
| CORS allows any origin | The token grants access, not the origin; no cookies are used. |

Errors are JSON: `{"error": "…"}`, with status 400 (bad parameter or body), 401 (token), 403 (host), 404 (unknown agent, run, session, chat or path), 500, or 502 (the harness failed to start or answer).

## Routes

Routes live under `/api/v1`; these are `GET`. [Chat](#chat) adds `POST` and `DELETE` routes. Times are ISO 8601 in UTC.

| Route | Returns |
| --- | --- |
| `/api/v1` | `{"name": "tlon", "api": "v1", "version": "0.1.0"}` |
| `/api/v1/status` | Every agent, the same as `tlon status --json` |
| `/api/v1/agents/<name>` | One agent's status |
| `/api/v1/agents/<name>/runs?limit=100` | Its runs, newest first (`limit` 1–1000) |
| `/api/v1/agents/<name>/threads` | Its conversations, newest first |
| `/api/v1/agents/<name>/files?path=MISSION.md` | One of its context files, or `skills/<skill>/SKILL.md` |
| `/api/v1/runs/<id>` | A run: summary, prompt, final reply and transcript from its log (`id` may be a prefix) |
| `/api/v1/threads/<session_id>?since=0` | A conversation as the harness saved it |

### Agent status

The objects `tlon status --json` prints: `name`, `path`, `description`, `harness`, `model`, `last_model`, `health` (`invalid`, `running`, `failing`, `attention`, `new` or `ok`), `problems`, `last_run`, `recent_runs`, `week` (`runs`, `failed`, `tokens`, `cost_usd`), `jobs`, `git`, `context` and `skills`. See [`tlon status`](cli.md#tlon-status-name) for what health means.

### A run summary

```json
{
  "run_id": "6ac80897-…", "kind": "dream", "job": "dream", "mode": "run", "retry": false,
  "harness": "claude", "started_at": "…", "ended_at": "…", "duration_s": 38,
  "exit_code": 0, "status": "ok", "log": "/Users/you/.tlon/logs/content-bot/6ac80897-….jsonl",
  "usage": {"model": "claude-opus-5-5", "tokens": 480532, "cost_usd": 0.4647}
}
```

`status` is `ok`, `failed`, `stopped` (Ctrl-C), `running`, or `lost` (no end recorded after 12 hours). Retries have `"retry": true` and resumes have `resumed_from`. `/runs/<id>` adds `agent`, `prompt`, `session_id`, `final_text` and `transcript`.

### Threads

A thread is one harness session. A run, its automatic retries and any later `tlon resume` continue the same session, so they're one thread. A chat is a thread on its own.

`/agents/<name>/threads` lists them:

```json
[{"session_id": "e7bedbcc…", "harness": "tau", "title": "what can we post about today?",
  "kinds": ["chat"], "runs": 1, "started_at": "…", "last_at": "…", "last_status": "ok"}]
```

`/threads/<session_id>` returns the conversation, read from the harness's own session file:

```json
{
  "session_id": "e7bedbcc…", "agent": "content-bot", "harness": "tau",
  "file": "/Users/you/.tau/sessions/…/e7bedbcc….jsonl",
  "runs": ["…run summaries, oldest first…"],
  "live": false, "total": 107, "since": 0,
  "steps": [
    {"kind": "user", "text": "what can we post about today?", "id": "1ab5….0", "at": "2026-12-04T19:01:17+00:00"},
    {"kind": "tool", "name": "read", "text": "{\"path\": \"…\"}", "id": "6dc4….0", "at": "…"},
    {"kind": "result", "name": "read", "text": "…", "id": "d33d….0", "at": "…"}
  ]
}
```

| Step `kind` | `text` |
| --- | --- |
| `user` | A message you (or the run's prompt) sent |
| `text` | The agent's reply |
| `thinking` | Its reasoning, when the model shares it |
| `tool` | A tool call; `name` is the tool, `text` its input as JSON |
| `result` | What the tool returned; `name` is the tool |
| `error` | An error the harness recorded |

Long text is cut at 4,000 characters; the session file has all of it. To follow a live conversation, poll with `since` set to the `total` you already have: only newer steps come back. Use each run's `started_at` to mark where it begins.

Sessions can branch (an edited or retried message starts a new one). The thread follows the current branch: from the newest message back through its parents. Claude Code's subagent work and the context it injects aren't shown.

Where each harness keeps sessions:

| Harness | Session file |
| --- | --- |
| Tau | `~/.tau/sessions/<folder>/<session_id>.jsonl` |
| pi | `~/.pi/agent/sessions/<folder>/<time>_<session_id>.jsonl` |
| Claude Code | `~/.claude/projects/<folder>/<session_id>.jsonl` (`$CLAUDE_CONFIG_DIR` if set) |

Only sessions that a tlon run recorded are served. A Tau chat started with `tlon chat` gets its session id when it ends, so it doesn't have a thread while it's open; a chat started from an app has one from the start. If the harness deleted the file, `file` is `null` and `steps` is empty.

## Chat

An app can chat with an agent: `tlon serve` starts the harness in its RPC mode (`tau --mode rpc`) and keeps it running between messages. Only Tau agents for now; pi and Claude Code agents get a 400.

| Route | Does |
| --- | --- |
| `POST /api/v1/agents/<name>/chats` `{}` | Starts a new conversation. Returns the chat (201). |
| `POST /api/v1/agents/<name>/chats` `{"session_id": "…"}` | Continues one of the agent's recorded conversations. If an open chat already holds it, that chat is returned, so two windows share it. |
| `GET /api/v1/chats` | Open chats |
| `GET /api/v1/chats/<chat_id>` | One chat |
| `POST /api/v1/chats/<chat_id>/messages` `{"text": "…"}` | Sends a message: `{"sent": "prompt"}`, or `{"sent": "steer"}` while the agent is working, which it reads before its next step |
| `POST /api/v1/chats/<chat_id>/abort` `{}` | Stops what the agent is doing |
| `DELETE /api/v1/chats/<chat_id>` | Ends the chat and its harness process |
| `GET /api/v1/chats/<chat_id>/events?after=0` | Its live events, as Server-Sent Events |

`POST` bodies must be JSON objects sent with `Content-Type: application/json` (1 MB at most).

A chat:

```json
{"chat_id": "0a2766c4-…", "agent": "content-bot", "harness": "tau",
 "session_id": "dda63b6c…", "busy": false, "closed": false, "last_seq": 7}
```

`chat_id` is also the id of its run: each chat is recorded in `runs.jsonl` with `"mode": "chat"` and `"via": "api"`, and its usage when it ends. Its `session_id` is a thread from the start, so `/threads/<session_id>` shows the saved conversation.

### Events

`/events` streams `data: <json>` lines, each with an `id:` line set to its `seq`, so a reconnecting `EventSource` picks up where it stopped. Pass the token as `?token=`, since `EventSource` can't set headers. A `: ping` comment comes every 15 seconds when nothing happens.

| `type` | Means |
| --- | --- |
| `busy` | `busy: true` when the agent starts working, `false` when it's done and waiting for you |
| `partial` | The message being written, so far; `steps` as in a thread. Each one replaces the last. |
| `step` | A finished message (yours, the agent's, or a tool result); `steps` as in a thread |
| `activity` | What the agent is doing, such as `running bash` |
| `error` | The harness reported an error |
| `closed` | The harness process ended; the chat is over |

Steps in events have no `id` or `at`. To show the conversation, load `/threads/<session_id>` and refetch it on `step` events; draw `partial` events below it while the agent writes.

A chat ends when you `DELETE` it, when `tlon serve` stops, or after 30 minutes without activity while the agent is idle. Ending it records the run's end; the conversation stays in the harness's session, so you can continue it later.
