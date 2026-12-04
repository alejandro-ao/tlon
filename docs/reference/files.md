# Where files live

The CLI keeps a few files of its own, separate from your agents' folders.

| Path | What | Safe to delete? |
| --- | --- | --- |
| `~/.config/agents/registry.toml` | Registered agents: name → folder | Yes, then re-run `agents add` |
| `~/.local/state/agents/runs.jsonl` | Run history: a `start` and an `end` line per run | Yes, but you lose `runs` and `resume` |
| `~/.local/state/agents/logs/<agent>/<run_id>.jsonl` | Full transcript of each headless run | Yes |
| `~/.local/state/agents/logs/<agent>/<job>.out.log`, `.err.log` | Output of the `agents` command when launchd runs a job | Yes |
| `~/Library/LaunchAgents/com.alejandro.agents.<agent>.<job>.plist` | Generated launchd jobs | Let `agents schedule` manage them |

`XDG_CONFIG_HOME` and `XDG_STATE_HOME` move the first four if set.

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
  "log": "/Users/you/.local/state/agents/logs/content-bot/7d0e4b11-….jsonl",
  "started_at": "2026-12-05T06:00:02+00:00",
  "ended_at": "2026-12-05T06:03:41+00:00",
  "exit_code": 0
}
```

Resumed runs also have `resumed_from`, the id of the run they continue. Times are stored in UTC and shown in local time.
