# Where files live

Everything lives in the agents home, `~/.custom-agents`. Set `AGENTS_HOME` to use another folder.

| Path | What | In git? |
| --- | --- | --- |
| `config.toml` | `[defaults]` harness and models for new agents; `[agents]`, the agents kept outside the home (name → folder) | Yes |
| `USER.md` | About you; every agent's `USER.md` links here | Yes |
| `shared/skills/dreaming/` | The dreaming skill agents link to | Yes |
| `agents/<name>/` | One agent each; found automatically | Yes |
| `runs.jsonl` | Run history: a `start` and an `end` line per run | No |
| `logs/<agent>/<run_id>.jsonl` | Full transcript of each headless run | No |
| `logs/<agent>/<job>.out.log`, `.err.log` | Output of the `agents` command when launchd runs a job | No |
| `~/Library/LaunchAgents/com.alejandro.agents.<agent>.<job>.plist` | Generated launchd jobs (outside the home) | Let `agents schedule` manage them |

`config.toml` is yours to edit. `agents add` and `agents remove` only rewrite its `[agents]` table, and commit the file.

Older versions kept these files in `~/.config/agents` and `~/.local/state/agents`. The CLI moves them into the home the first time it runs, merges the run history, and removes the old folders only if nothing else is left in them.

Harness sessions are stored by the harness itself (for Tau, under `~/.tau/sessions/`). The run history only keeps their ids.

## A run record

`agents runs --json` prints one merged object per run:

```json
{
  "run_id": "7d0e4b11-…",
  "agent": "content-bot",
  "harness": "tau",
  "session_id": "7d0e4b11-…",
  "mode": "run",
  "job": "dream",
  "log": "/Users/you/.custom-agents/logs/content-bot/7d0e4b11-….jsonl",
  "started_at": "2026-12-05T06:00:02+00:00",
  "ended_at": "2026-12-05T06:03:41+00:00",
  "exit_code": 0
}
```

Resumed runs also have `resumed_from`, the id of the run they continue. Times are stored in UTC and shown in local time.
