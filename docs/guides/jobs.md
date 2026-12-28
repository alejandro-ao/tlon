# Scheduled jobs

A job runs an agent with a fixed prompt at set times, such as a daily dream or a Monday planning pass. It runs even when no terminal is open.

## The daily dream

Every agent made with `tlon new` gets a `dream` job and is scheduled right away. Dream times are staggered by 15 minutes (07:00, 07:15, …) so agents sharing the home repository don't commit at once. Change the time in `agent.toml` like any other job, or skip it with `tlon new --no-dream`.

## Add a job

Jobs live in the agent's `agent.toml`, one `[jobs.<name>]` table each:

```toml
[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream: follow the dreaming skill. You are running unattended, so don't ask questions."
```

`tlon schedule --help` shows an example in your terminal. `tlon schedule` updates jobs for **all agents** (launchd on macOS, systemd on Linux). Check the preview for unrelated changes before applying it:

```bash
tlon schedule --dry-run   # see what would change
tlon schedule             # apply only if the preview matches what you intended
```

```console
add: content-bot dream (daily 07:00)
```

!!! tip "Write prompts for an empty room"
    Nobody is there to answer questions when a job runs. Say so in the prompt, and tell the agent where to leave anything it needs from you, for example in its commit message.

## Schedule format

All times are the machine's local time, in 24-hour `HH:MM`.

| Schedule | Runs |
| --- | --- |
| `daily 07:00` | Every day at 07:00 |
| `weekdays 09:30` | Monday to Friday |
| `weekends 10:00` | Saturday and Sunday |
| `mon 09:00` | Mondays |
| `mon,thu 18:00` | Mondays and Thursdays |

Days are `mon tue wed thu fri sat sun`.

## Check your jobs

```bash
tlon jobs
```

```console
AGENT        JOB    SCHEDULE     NEXT              LAST RUN                 EXIT  STATE
content-bot  dream  daily 07:00  Sat 05 Dec 07:00  9158a981 2026-12-04 07:00  0     scheduled
```

| Column | Meaning |
| --- | --- |
| `NEXT` | When it runs next, or `paused` |
| `LAST RUN` | The id and start time of its latest run; pass the id to `tlon resume`. A run that [caught up](#when-the-machine-was-off) a missed time adds `(catch-up for <time>)` |
| `EXIT` | `0` means success; `running` means it's still going |
| `STATE` | `scheduled`, `not scheduled`, or `out of date` (run `tlon schedule`) |

## Change or remove a job

Edit or delete the `[jobs.<name>]` table. A job's `prompt` and `retries` are read from `agent.toml` each time it runs, so changing them needs nothing else. After changing a `schedule`, adding or deleting a job, run `tlon schedule` again: it updates changed jobs and removes deleted ones. `tlon remove <agent>` removes all of an agent's jobs along with it.

Apps can edit a job's schedule, prompt and retries through the [API](../reference/api.md#edit-a-job): tlon rewrites only those lines of `agent.toml`, commits it, and updates the scheduled job if it's installed.

Installing or changing a job never runs it for a time that's already past: a job you add at 10:00 with `daily 07:00` first runs tomorrow at 07:00.

## Pause a job

To stop a job for a while without deleting it:

```bash
tlon pause content-bot          # every job of the agent
tlon pause content-bot dream    # just this one
```

```console
paused content-bot: dream; scheduled runs are skipped until `tlon unpause content-bot`
```

While it's paused, the scheduler still starts it at its time, but the run exits right away without running the agent (a line in `<job>.err.log` says so). `tlon jobs` and `tlon status` show `paused` instead of the next run. You can still run it yourself. Undo it with `tlon unpause content-bot` (or `tlon unpause content-bot dream`). Unpausing doesn't run the times you skipped: the job runs again at its next time.

The flag lives in `~/.tlon/paused.json`, on this Mac only (it isn't committed).

If a job was installed by a tlon from before pausing existed, launchd runs it without checking the flag. `tlon pause` then warns you (`warning: dream was installed before pausing existed, …`); run `tlon schedule` once and the pause applies.

## Run a job now

To run a job without waiting for its time:

```bash
tlon run content-bot --job dream
```

This sends the job's prompt and retries it as a scheduled run would, but in your terminal, and even if the job is paused. To start it the way the scheduler does, on macOS:

```bash
launchctl kickstart gui/$(id -u)/com.alejandro.tlon.content-bot.dream
```

That start, like the scheduler's, runs the agent only if the job is due: not paused, and not run since its last time. Otherwise it writes why it skipped to `<job>.err.log`.

## What happens at the scheduled time

1. launchd (macOS) or systemd (Linux) starts `tlon run <agent> --job <job> --scheduled` in the agent's folder. If the job is [paused](#pause-a-job), or has already run since its last time, it stops here and says why in `<job>.err.log`.
2. It sends the job's `prompt` from `agent.toml`. It's a normal headless run: recorded in `tlon runs` with the job's name, with its transcript saved as a log.
3. If the run fails, `tlon` waits 30 seconds and resumes the same session once. The agent is told the last attempt stopped with an error and asked to check its partial work and finish. Set `retries` on the job to change how many times (0 turns it off).
4. Output from the `tlon` command itself goes to `~/.tlon/logs/<agent>/<job>.out.log` and `<job>.err.log`.

Retries are for transient failures, such as a provider timeout in the middle of a turn. Resuming keeps the conversation, so the agent doesn't redo work it already did. A retry shows up in `tlon runs` as `<job> (retry)`, and `tlon jobs` shows the exit code of the last attempt.

To run a failed job again from the start, use `tlon retry <run>`: it runs the job as `agent.toml` defines it now, in a new session. To continue the failed run's conversation instead, use `tlon resume <run> -p "carry on"`.

## When the machine was off

A job whose time passed while the machine was asleep, off or logged out runs once when it's back, for the latest time it missed. A daily job missed for four days runs once, not four times.

Say `content-bot`'s `dream` runs `daily 07:00`, and the Mac was off from Wednesday evening to Saturday 09:30. When you log in on Saturday, it runs once, for Saturday's 07:00, and `<job>.err.log` says so:

```console
content-bot: dream missed Sat 05 Dec 07:00; running it now to catch up
content-bot: run 3f2a91c0 started; log: ~/.tlon/logs/content-bot/3f2a91c0-….jsonl
```

`tlon jobs` marks it:

```console
AGENT        JOB    SCHEDULE     NEXT              LAST RUN                                                   EXIT  STATE
content-bot  dream  daily 07:00  Sun 06 Dec 07:00  3f2a91c0 2026-12-05 09:30 (catch-up for 2026-12-05 07:00)  0     scheduled
```

The rules:

- **Only the latest missed time runs**, and only if no run of the job started after it. A run you started yourself counts, and so does one that failed: it already had its `retries`.
- **A catch-up waits for the next time when that's less than an hour away.** If you log in at 06:30 and the job runs at 07:00, it runs at 07:00, not twice. A run at its normal time is never skipped.
- **Times before the job was installed, rescheduled or unpaused don't count.**
- **A paused job stays skipped.**

How the scheduler gets there:

- **macOS.** launchd runs a time missed during sleep when the Mac wakes, but forgets one missed while it was off or logged out. So each job also starts at login (`RunAtLoad`); that start runs the agent only when a time was missed, and otherwise writes why it skipped to `<job>.err.log`.
- **Linux.** systemd's timers run a time missed while the machine was off once at the next boot (`Persistent=true`). The same rules apply, the hour rule included.

Jobs installed by an older tlon don't start at login yet. `tlon jobs` shows them as `out of date`; run `tlon schedule` once to update them. Editing a job from the app updates it too.

## Tools and PATH

launchd and systemd start jobs with an almost empty environment. So that the harness and the tools it calls (git, gh, node tools…) are still found, `tlon schedule` saves your current `PATH` into each job. Per-shell folders such as fnm's are resolved to stable paths.

Run `tlon schedule` from a normal terminal, and run it again after installing a tool a job needs.

## Under the hood

Each job is a launchd agent:

- **File:** `~/Library/LaunchAgents/com.alejandro.tlon.<agent>.<job>.plist`
- **Status:** `launchctl print gui/$(id -u)/com.alejandro.tlon.<agent>.<job>`

You never need to edit these files; `tlon schedule` writes them from the manifests. Each job runs at its times and at login (`RunAtLoad`, see [When the machine was off](#when-the-machine-was-off)). The CLI only touches files whose names start with `com.alejandro.tlon.`, so your other launchd jobs are left alone.

### On Linux

Each job is a pair of systemd user units: a service that runs the job once, and a timer that starts it at the job's times.

- **Files:** `~/.config/systemd/user/tlon.<agent>.<job>.service` and `.timer`
- **Status:** `systemctl --user list-timers 'tlon.*'`, and `systemctl --user status tlon.<agent>.<job>.service` for the last run
- **Run it now:** `systemctl --user start tlon.<agent>.<job>.service`

The CLI only touches units whose names start with `tlon.`. A user's timers run while their systemd user manager does. On a server you log out of, turn on lingering once so jobs keep running after you disconnect (and start at boot); `tlon schedule` reminds you when it's off:

```bash
sudo loginctl enable-linger $USER
```
