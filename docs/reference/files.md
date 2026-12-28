# Where files live

Everything lives in the tlon home, `~/.tlon`. Set `TLON_HOME` to use another folder.

| Path | What | In git? |
| --- | --- | --- |
| `config.toml` | `[defaults]` harness and models for new agents, `subagents` (true/false), the default for agents that don't set it, `suggestions` (true/false, on by default), whether chats in the app [suggest your next message](api.md#suggested-next-messages), and `scoped_models`, the app's short list of Tau models, one for every agent; `[agents]`, the agents kept outside the home (name → folder) | Yes |
| `USER.md` | About you; every agent's `USER.md` links here | Yes |
| `shared/skills/dreaming/` | The dreaming skill agents link to | Yes |
| `agents/<name>/` | One agent each; found automatically | Yes |
| `runs.jsonl` | Run history: a `start` and an `end` line per run | No |
| `paused.json` | Paused jobs, by agent (`tlon pause`) | No |
| `backups.json` | Where [backups](../guides/backups.md) go, which agents are on, and how each one's last backup went (only you can read it; no keys) | No |
| `titles.json` | Conversation titles you set from an app, by session id ([rename](api.md#rename-a-conversation)). The names Tau gives new chats are kept in `runs.jsonl`, as `model_title` on the conversation's first run | No |
| `active.json` | The conversations you marked done or moved back to active, by session id ([done](api.md#mark-a-conversation-done)), and `since`: conversations that ended before then count as done. Deleting it starts over: what ended in the last 24 hours is active, the rest done | No |
| `read.json` | How far you've read each conversation, or that you marked it as unread, by session id ([read](api.md#mark-a-conversation-read-or-unread)), and `since`: what ended before then counts as read. Deleting it marks everything as read | No |
| `logs/<agent>/<run_id>.jsonl` | Full transcript of each headless run | No |
| `logs/<agent>/<job>.out.log`, `.err.log` | Output of the `tlon` command when the scheduler runs a job | No |
| `logs/<agent>/<run_id>.err.log` | Output of the `tlon` command for a run an app started (run now, retry, resume) | No |
| `logs/<agent>/apps/<id>.log` | Output of a server [app](agent-toml.md#appsid) since `tlon serve` last started it | No |
| `.cache/` | Files tlon can rebuild: Claude Code plugin folders, `serve.json` (the running `tlon serve`'s URL and token), `search.db` (the [search](api.md#the-index) index), `ideas.json` (each agent's [ideas](api.md#ideas), and the ones you used) and `schedules.json` (when each job was last installed or unpaused, and the time it last ran for, so a [missed time](../guides/jobs.md#when-the-machine-was-off) runs once), and `backups/` (copies on their way to or from a backup, removed after) | No |
| `logs/backup.out.log`, `.err.log` | Output of the daily `tlon backup` | No |
| `~/Library/LaunchAgents/com.alejandro.tlon-backup.plist`, or `~/.config/systemd/user/tlon-backup.service` and `.timer` | The daily backup (outside the home) | `tlon backup connect` and `disconnect` manage it |
| The Keychain's `tlon-secrets` items, or `~/.local/share/tlon/secrets.json` on Linux | The addresses, passwords included, of agents' [Postgres databases](../guides/databases.md#postgres) (outside the home) |
| The Keychain's `tlon-backups` items, or `~/.local/share/tlon/recovery-keys.json` on Linux | The [recovery key](../guides/backups.md#private-agents) of private agents' backups (outside the home) | Never in git |
| `~/.local/share/tlon/remote/` | [Remote access](../guides/remote.md) (outside the home, only you can read it): `config.json` (on or off, where it listens and where phones find it), `cert.pem` and `key.pem` (the certificate your phones trust, and its key), `devices.json` (the paired devices, with a hash of each one's token). With `TLON_HOME` set, the folder is `remote@<id>`, one per home | Never in git. Deleting it unpairs every phone |
| `~/Library/LaunchAgents/com.alejandro.tlon-serve.plist`, or `~/.config/systemd/user/tlon-serve.service` | `tlon serve` in the background (outside the home) | `tlon service` manages it |
| `~/Library/LaunchAgents/com.alejandro.tlon.<agent>.<job>.plist` | Generated launchd jobs on macOS (outside the home) | Let `tlon schedule` manage them |
| `~/.config/systemd/user/tlon.<agent>.<job>.service`, `.timer` | Generated systemd jobs on Linux (outside the home) | Let `tlon schedule` manage them |
| `~/.config/systemd/user/tlon-serve.service` | `tlon serve` as a background service on Linux (outside the home) | Let `tlon service` manage it |

`config.toml` is yours to edit. `tlon add` and `tlon remove` only rewrite its `[agents]` table, and commit the file. If an agent is committing at that moment, tlon waits for it (up to 10 seconds) rather than leave the change uncommitted; it never deletes git's lock.

Apps can edit an agent's context files, settings and jobs, and undo changes to context files, through `tlon serve`. Each edit or undo is a commit of only the files it changes (for settings and jobs, `agent.toml`), marked with an `Edited-in: tlon-app` line in its message. Job edits are pushed unless the app says not to; the others only when it asks. See [Context files](api.md#context-files) and [Edit a job](api.md#edit-a-job).

Files you attach to a chat message from an app are saved in the agent's own folder, under `attachments/<YYYY-MM-DD>/`. That folder ignores itself in git, so they aren't committed or pushed. See [Attachments](api.md#attachments).

An agent keeps its SQLite databases in its own folder too: in `data/`, or anywhere else it declares under [`[data.<id>]`](agent-toml.md#data). An agent made with `tlon new` has a `.gitignore` with `data/` in it, so they aren't committed. Apps read them, never write them, through `tlon serve`: see [Databases](api.md#databases).

Harness sessions are stored by the harness itself (for Tau, under `~/.tau/sessions/`, with each session's subagents in a `<session>.subagents/` folder beside it). The run history only keeps their ids; `tlon serve` reads the files to show [threads](api.md#threads).

## A run record

`tlon runs --json` prints one merged object per run:

```json
{
  "run_id": "7d0e4b11-…",
  "agent": "content-bot",
  "harness": "tau",
  "session_id": "7d0e4b11-…",
  "mode": "run",
  "job": "dream",
  "log": "/Users/you/.tlon/logs/content-bot/7d0e4b11-….jsonl",
  "started_at": "2026-12-05T06:00:02+00:00",
  "pid": 48213,
  "pid_start": "Sat Dec  5 06:00:01 2026",
  "ended_at": "2026-12-05T06:03:41+00:00",
  "exit_code": 0,
  "prompt": "Dream: follow the dreaming skill…",
  "usage": {"model": "gpt-6.2-sol", "tokens": 161442}
}
```

`prompt` is the task a headless run was given (its first 4,000 characters). `usage` comes from the run's log: the model, total tokens, and `cost_usd` when the harness reports a price. Chats from `tlon chat` have none, since tlon doesn't see their output; chats from apps (`"via": "api"`) do. Runs from before tlon kept usage get it read from their log by `tlon status`.

`pid` is the process that records the run's end (for a chat from an app, `tlon serve`'s), and `pid_start` when that process started, as `ps -o lstart=` says. A run with no end whose process is gone is shown as `lost`, and so is one whose pid now belongs to a process that started at another time (the Mac restarted, or tlon crashed, and the pid was reused). Runs recorded before tlon kept `pid_start` count any process with their pid. A chat from an app starts with `"sent": false` and notes `"sent": true` when its first message is sent; a conversation whose runs are all chats that never sent one isn't listed or searched. A chat from an app whose model you switched has `model_choice` (`provider/model`), the model it starts with when it's opened again. A Tau chat that made [suggested messages](api.md#suggested-next-messages) has `suggestions`, the tokens and cost they took (already in its `usage`): Tau's own statistics leave them out. The first run of a conversation that took Tau's name has `model_title`, its [automatic title](api.md#automatic-titles); one whose first message was sent with `auto_title: false` has `"auto_title": false`.

Resumed runs also have `resumed_from`, the id of the run they continue. Automatic retries of a failed job also have `"retry": true`; the failed run they retry gets `retry_at` (when the retry is due, written as tlon starts waiting) and then `retried_by` (the retry's id). Runs started with `tlon retry` have `retry_of`, the id of the run they repeat. Times are stored in UTC and shown in local time.
