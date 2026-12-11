# Where files live

Everything lives in the tlon home, `~/.tlon`. Set `TLON_HOME` to use another folder.

| Path | What | In git? |
| --- | --- | --- |
| `config.toml` | `[defaults]` harness and models for new agents; `[agents]`, the agents kept outside the home (name → folder) | Yes |
| `USER.md` | About you; every agent's `USER.md` links here | Yes |
| `shared/skills/dreaming/` | The dreaming skill agents link to | Yes |
| `agents/<name>/` | One agent each; found automatically | Yes |
| `runs.jsonl` | Run history: a `start` and an `end` line per run | No |
| `paused.json` | Paused jobs, by agent (`tlon pause`) | No |
| `titles.json` | Conversation titles you set from an app, by session id ([rename](api.md#rename-a-conversation)). Titles the chat's model gives are kept in `runs.jsonl`, as `model_title` on the conversation's first run | No |
| `logs/<agent>/<run_id>.jsonl` | Full transcript of each headless run | No |
| `logs/<agent>/<job>.out.log`, `.err.log` | Output of the `tlon` command when launchd runs a job | No |
| `logs/<agent>/<run_id>.err.log` | Output of the `tlon` command for a run an app started (run now, retry, resume) | No |
| `logs/titles.log` | Chats tlon couldn't [name automatically](api.md#automatic-titles), and why | No |
| `.cache/` | Files tlon can rebuild: Claude Code plugin folders, `serve.json` (the running `tlon serve`'s URL and token), `search.db` (the [search](api.md#the-index) index), and `titles/`, where the calls that [name new chats](api.md#automatic-titles) run | No |
| `~/Library/LaunchAgents/com.alejandro.tlon.<agent>.<job>.plist` | Generated launchd jobs (outside the home) | Let `tlon schedule` manage them |

`config.toml` is yours to edit. `tlon add` and `tlon remove` only rewrite its `[agents]` table, and commit the file.

Apps can edit an agent's context files and undo changes to them through `tlon serve`. Each edit or undo is a commit of only the files it changes, marked with an `Edited-in: tlon-app` line in its message; see [Context files](api.md#context-files).

Files you attach to a chat message from an app are saved in the agent's own folder, under `attachments/<YYYY-MM-DD>/`. That folder ignores itself in git, so they aren't committed or pushed. See [Attachments](api.md#attachments).

Harness sessions are stored by the harness itself (for Tau, under `~/.tau/sessions/`). The run history only keeps their ids; `tlon serve` reads the files to show [threads](api.md#threads).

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
  "ended_at": "2026-12-05T06:03:41+00:00",
  "exit_code": 0,
  "prompt": "Dream: follow the dreaming skill…",
  "usage": {"model": "gpt-6.2-sol", "tokens": 161442}
}
```

`prompt` is the task a headless run was given (its first 4,000 characters). `usage` comes from the run's log: the model, total tokens, and `cost_usd` when the harness reports a price. Chats from `tlon chat` have none, since tlon doesn't see their output; chats from apps (`"via": "api"`) do. Runs from before tlon kept usage get it read from their log by `tlon status`.

`pid` is the process that records the run's end (for a chat from an app, `tlon serve`'s). A run with no end whose process is gone is shown as `lost`. A chat from an app whose model you switched has `model_choice` (`provider/model`), the model it starts with when it's opened again. The first run of a conversation the chat's model named has `model_title`, its [automatic title](api.md#automatic-titles).

Resumed runs also have `resumed_from`, the id of the run they continue. Automatic retries of a failed job also have `"retry": true`; the failed run they retry gets `retry_at` (when the retry is due, written as tlon starts waiting) and then `retried_by` (the retry's id). Runs started with `tlon retry` have `retry_of`, the id of the run they repeat. Times are stored in UTC and shown in local time.
