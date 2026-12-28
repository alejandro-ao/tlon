# Command reference

```text
tlon <command> [options] [-- harness arguments]
```

Every command accepts `--help`. On `chat`, `run`, `resume` and `retry`, anything after `--` is passed to the harness unchanged. Errors print one line starting with `tlon:`, and the command exits with `1`. `run`, `resume` and `retry` exit with the harness's own exit code.

## Agents

### `tlon new <name>`

Create an agent from the template in `~/.tlon/agents/<name>`, commit it to the home repository, and schedule its daily dream (launchd on macOS, systemd on Linux). Names use lowercase letters, digits and hyphens.

| Option | |
| --- | --- |
| `--mission <text>` | What the agent is for. Without it (or `--edit`), the agent asks you on the first chat. |
| `--edit` | Open `MISSION.md` in `$VISUAL` or `$EDITOR` before finishing. |
| `--description <text>` | One line shown in listings. |
| `--title <text>` | The name apps show (`title` in agent.toml), any text. Default: the name, which stays the agent's id and folder. |
| `--path <folder>` | Create it in `<folder>`, in its own git repository, and register it. It gets a copy of the dreaming skill instead of a link. |
| `--no-dream` | Don't add the daily `dream` job. |
| `--harness {tau,pi,claude}` | The harness it runs on. Default: config.toml's `[defaults] harness`, else `tau`. |
| `--model <model>` | Its model, written to `[models]` for its harness (Tau: `provider/id`, e.g. `huggingface/moonshotai/Kimi-K3`). Default: config.toml's `[defaults] models`, else the harness's own. |
| `--thinking <level>` | Tau's thinking level (`thinking` in agent.toml): `off`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max`. Tau agents only. |

The dream time is the first free 15-minute slot from 07:00, so agents don't dream at the same moment.

The agent also gets a look, the small being tlon-app draws for it: a shape, a color and what it wears, worked out from its name and description. The color is one your other agents don't have, while one is free. They're in [`[look]`](agent-toml.md#look) in its `agent.toml`; change them there or in the app.

### `tlon add <folder>`

Register an agent whose folder is outside the tlon home. The folder must contain a valid `agent.toml`, and its `name` must not already be taken. Registering the same folder again is harmless. Agents inside `~/.tlon/agents/` are found automatically and need no registering.

### `tlon remove <name>`

For an agent inside the home, delete its folder and commit that as `<name>: remove agent`. It asks first, and stops if the folder has files git doesn't have (changed, untracked or ignored, such as draft media), since those would be lost. The agent's history stays in git: `git -C ~/.tlon revert <commit>` brings it back.

For an agent added with `add` or `new --path`, forget it. Its folder and files are untouched.

Either way, its scheduled jobs are removed, and so are the saved addresses of its [Postgres databases](../guides/databases.md#postgres) (not the databases). Run history and logs are kept.

| Option | |
| --- | --- |
| `-y, --yes` | Delete without asking. Needed when not run from a terminal. |
| `--force` | Also delete files git doesn't have. |

### `tlon ls`

List all agents (in the home and registered) with their harness, last git commit and folder. An agent whose manifest has a problem is shown as `invalid`, with the reason.

### `tlon status [name]`

Each agent's health, harness and model, last run, next job and the last 7 days, then any problems below the table. With a name, that agent in detail: problems, jobs, recent runs (duration, tokens, cost, model), its folder's git state and recent commits, context files and skills.

Health is the first that applies:

| Health | Meaning |
| --- | --- |
| `invalid` | `agent.toml` has a problem. |
| `running` | A run started less than 12 hours ago and hasn't ended. |
| `failing` | A job's last run failed, or never recorded an end (`lost`). A successful retry clears it. |
| `attention` | Something to look at: a job not scheduled or out of date, uncommitted files, unpushed commits, or a failed manual run. |
| `new` | No runs yet. |
| `ok` | None of the above. |

Cost is shown only when the harness reports a price (Claude Code does; subscription models through Tau report zero, which is left out rather than shown as free).

| Option | |
| --- | --- |
| `--json` | Print everything as JSON: the data a dashboard reads. |

### `tlon serve`

Serve the local JSON API that apps such as tlon-app use: status, runs, threads (full conversations from the harness's session files), context files, and chat with Tau and Claude Code agents. It listens on `127.0.0.1` and every request needs the token it prints at startup. While [remote access](#tlon-remote-action) is on, it also listens for your paired phones. See the [API reference](api.md).

| Option | |
| --- | --- |
| `--port N` | Port to listen on (default 7777; `0` picks a free one). |
| `--max-upload MB` | Largest file apps can attach to a message (default 100). |
| `--idle-limit MIN` | Ends a chat's harness process after this many idle minutes (default 30; `0` never). Writing in the conversation again reopens it on the same session. |

### `tlon service <action>`

Keep `tlon serve` running in the background, without a terminal or tlon-app open. On Linux it's a systemd user service, which keeps running after you disconnect and starts again at boot; tlon-app uses it to connect to a server over SSH (see [Run on a server](../guides/server.md)). On macOS it's a launchd LaunchAgent, which starts when you log in; it's what lets [your phone](../guides/remote.md) reach your agents while tlon-app is closed.

```bash
tlon service install
```

```console
tlon serve: active (installed and started)
unit: ~/.config/systemd/user/tlon-serve.service (enabled)
url: http://127.0.0.1:7777/api/v1 (token in ~/.tlon/.cache/serve.json)
```

On macOS, the second line is `unit: ~/Library/LaunchAgents/com.alejandro.tlon-serve.plist (enabled)`.

| Action | |
| --- | --- |
| `install` | Write the unit (`tlon-serve.service`, or the plist), enable it and start it. Run again, it only reports (`changed: null`); with a new `--port` or `tlon` path, it rewrites the unit and restarts. On Linux it also turns lingering on if you're allowed to, else it warns with the command to run. |
| `start`, `stop`, `restart` | Start, stop or restart the installed service. |
| `status` | Show whether it's installed, enabled and running, and its URL. |
| `uninstall` | Stop and disable it, and delete the unit. Nothing happens if it isn't installed. |

| Option | |
| --- | --- |
| `--port N` | With `install`: the port on `127.0.0.1` (default 7777). |
| `--json` | Print the result as one JSON object, and errors as `{"error": "…"}`. |

`--json` prints:

```json
{
  "unit": "tlon-serve.service",
  "file": "~/.config/systemd/user/tlon-serve.service",
  "installed": true,
  "enabled": true,
  "running": true,
  "state": "active",
  "changed": null,
  "port": 7777,
  "pid": 41234,
  "url": "http://127.0.0.1:7777/api/v1",
  "serve_json": "~/.tlon/.cache/serve.json",
  "linger": true,
  "warnings": []
}
```

`changed` is `installed`, `updated` or `removed` when the command changed something, else `null`. `url` and `pid` are set once the service's `tlon serve` has written `serve.json`; read the token from that file. `linger` is `null` when `loginctl` can't tell, and on macOS. There `unit` is `com.alejandro.tlon-serve`, `file` its plist, and `enabled` is `false` if you switched it off in System Settings › General › Login Items. `install`, `start` and `restart` exit with 1 if the server isn't running afterwards (a warning says where to look); other failures exit with 1 too.

The service runs with the `PATH` of your login shell, so the harnesses you installed are found; run `tlon service install` again after installing one somewhere new. It never prompts, so apps can run it over SSH. On macOS, what `tlon serve` says goes to `~/.tlon/logs/serve.err.log`, never its token.

### `tlon remote <action>`

Let your phone reach this machine's agents over the network. Off by default. See [Use your phone](../guides/remote.md), which also says what a paired phone can do.

```bash
tlon remote on
```

```console
remote access is on, port 7443
a paired phone can do what you can do in tlon-app, and agents run commands on this machine: pair only your own
pair one with `tlon remote pair`
```

| Action | |
| --- | --- |
| `on` | Listen for paired phones, with TLS. A running `tlon serve` starts listening at once; else the next one does. Its options are below. |
| `off` | Stop listening and end every phone's connections. Devices stay paired for next time. |
| `status` | Whether it's on, the addresses it listens on and how many devices are paired. |
| `pair` | Print a one-time link that pairs a phone, for 5 minutes. Needs a running `tlon serve`. In a terminal it waits until the phone is paired; Ctrl-C cancels the link. |
| `devices` | List the paired devices, and when each was last here. |
| `remove <id>` | Unpair a device. Its connections end at once and its token never works again. |

`on` remembers its options for next time:

| Option | |
| --- | --- |
| `--port N` | The port to listen on (7443) |
| `--local` | Listen on `127.0.0.1` only, for `tailscale serve` to pass phones on: see [Through Tailscale](../guides/remote.md#through-tailscale). `--no-local` listens on every address again. |
| `--phone-port N` | The port in new codes, if phones connect to another one than `--port`. `auto`: the same one. |
| `--phone-address ADDRESS` | An address or name for new codes, instead of those tlon finds. Repeat it for more, 8 at most. `auto`: those tlon finds. |

`status`, `pair` and `devices` take `--json`. `status --json` prints what [`GET /remote`](api.md#remote-access) answers, with `serving`: whether a `tlon serve` is running. `pair --json` prints the code, when it expires and the link, and doesn't wait.

## Conversations

### `tlon chat <name>`

Open the harness's interactive interface for the agent, in its folder and with its context files loaded. When you quit, the CLI records the session and prints the command to continue it.

| Option | |
| --- | --- |
| `--harness {tau,pi,claude}` | Use a different harness than the manifest's. |
| `--dry-run` | Print the harness command and stop. |

### `tlon run <name> -p <task>`

Run one task headless, then print the agent's final answer. The run is recorded and its full transcript is saved as a log. `tlon run <name> --job <job>` runs one of the agent's jobs now, with the job's prompt.

| Option | |
| --- | --- |
| `-p, --prompt <task>` | The task. Use `-` to read it from stdin. Required unless `--job` names one of the agent's jobs. |
| `--json` | Print `{"run_id", "agent", "harness", "session_id", "text", "exit_code"}` instead of the text. |
| `--job <name>` | Run this job of the agent (its prompt is the default task), or record the run under this name. |
| `--scheduled` | With `--job`: run only if the job is due, else print why and exit 0. It's skipped if the job is [paused](#tlon-pause-name-job), if a run of it started since its last time, if that time came before the job was installed, rescheduled or unpaused, or if that time is late and the next is less than an hour away. A late run records `trigger: "catch-up"` (see [When the machine was off](../guides/jobs.md#when-the-machine-was-off)). This is what scheduled jobs pass. |
| `--retries <n>` | If the run fails, resume its session up to `n` times (0 to 5). Defaults to the job's `retries` (1) with `--job`, and 0 without. With `--json`, each attempt prints its own line. |
| `--harness {tau,pi,claude}` | Use a different harness than the manifest's. |
| `--dry-run` | Print the harness command and stop. |

### `tlon run <name> --ideas`

Ask the agent for up to three [ideas](../guides/everyday.md#let-an-agent-suggest-what-to-ask) for what to ask it next, and nothing else: it's told to change nothing, and it's stopped after 5 minutes. They replace the ones on the agent's page. "New ideas" in the apps does the same.

```console
$ tlon run content-bot --ideas
- Plan next week's posts (Nothing is scheduled after Thursday.)
```

It uses the agent's own model, on Tau with `--thinking low` if the model has thinking levels. It isn't a conversation: `tlon runs` lists it as `ideas`, but `tlon resume`, `tlon search` and `tlon status` don't know it, except that its tokens count in the week's. It fails if the agent leaves no ideas to read, if one is going already, or with `ideas = false` in its `agent.toml`.

| Option | |
| --- | --- |
| `--json` | Print `{"run_id", "agent", "harness", "exit_code", "ideas"}`, with [`ideas`](api.md#ideas) as the API has them. |
| `--harness {tau,pi,claude}` | Use a different harness than the manifest's. |
| `--dry-run` | Print the harness command and stop. |

### `tlon resume <run>`

Continue an earlier run's conversation, using the harness that started it. `<run>` is a run id, a unique prefix of one, or `last`.

| Option | |
| --- | --- |
| `--agent <name>` | With `last`: the newest run of this agent. |
| `-p, --prompt <message>` | Send a follow-up headless instead of opening the interface. `-` reads stdin. |
| `--json` | With `-p`: print the result as JSON. |
| `--dry-run` | Print the harness command and stop. |

### `tlon retry <run>`

Run a finished run's task again, from the start, in a new session. A job's run runs the job as `agent.toml` defines it now (with its retries); a one-off run sends the same prompt; a `tlon resume -p` follow-up sends the same message to the same session again. An automatic retry counts as the run it retried. The new run records `retry_of`.

Chats can't be retried (continue them with `tlon resume`), and neither can a one-off whose prompt was longer than the 4,000 characters tlon keeps.

| Option | |
| --- | --- |
| `--agent <name>` | With `last`: the newest run of this agent. |
| `--json` | Print the result as JSON. |
| `--dry-run` | Print the harness command and stop. |

### `tlon runs [name]`

List recent runs, oldest first: id, agent, kind (`chat`, `run`, `resume`, `ideas` or the job name, with `(retry)` for an automatic retry and `(catch-up)` for a scheduled run that ran late), harness, start time and exit code (`running` if it hasn't finished, `lost` if it never recorded an end and its process is gone or 12 hours have passed).

| Option | |
| --- | --- |
| `-n, --limit <n>` | How many runs to show. Default 20. |
| `--json` | One JSON object per run, with every recorded field, including the log path. |

### `tlon search <query>`

Search the conversations tlon started: your messages, the agents' replies and notes, and their tool calls. Words, `"exact phrases"` and filters work as in the [search API](api.md#search): `agent:<name>`, `from:me` or `from:agent`, `after:2026-12-01`, `before:2026-12-08`, `in:tools` (also search what tools returned), `is:failed`, `kind:chat` or `kind:run`.

```console
$ tlon search caching from:me
content-bot · what can we post about today? · 2026-12-06 19:44 · run e7bedbcc, turn 1
  you    go with caching, but make it shorter. add this chart at the end

1 message in 1 conversation · 4 ms
```

Each match shows the agent, the conversation's title, when it was said, and the run and turn it's in (continue it with `tlon resume <run>`). On a terminal, the matching words are bold. When tool output matches too, a last line says how many: add `in:tools` to see them. Quote the query if it has `"` or other characters your shell treats specially.

| Option | |
| --- | --- |
| `--agent <name>` | Only this agent's conversations. |
| `-n, --limit <n>` | How many matches to show. Default 20. |
| `--json` | Print the API's JSON ([message results](api.md#message-results)). |

## Jobs

### `tlon jobs`

List every agent's jobs: schedule, next run (`paused` when paused), last run and its exit code, and state (`scheduled`, `not scheduled` or `out of date`). A last run that caught up a missed time says `(catch-up for <time>)`. Only jobs defined in agent manifests are listed.

### `tlon pause <name> [job…]`

Skip the scheduled runs of an agent's jobs (all of them, or the ones named) until `tlon unpause`. The scheduler keeps the jobs; at their time they exit without running the agent. Running a paused job yourself (`tlon run <name> --job <job>`) still works. `tlon jobs` and `tlon status` show `paused`.

Jobs installed by a tlon from before pausing existed don't check the flag. Pausing one still sets it, and prints a warning to run `tlon schedule` so the pause applies:

```console
$ tlon pause content-bot dream
paused content-bot: dream; scheduled runs are skipped until `tlon unpause content-bot`
warning: dream was installed before pausing existed, so launchd still runs it; run `tlon schedule` so the pause applies
```

### `tlon unpause <name> [job…]`

Run paused jobs (all of the agent's, or the ones named) on schedule again, from their next time: times missed while paused aren't caught up.

### `tlon schedule`

Make the scheduler match `agent.toml` for **all agents**: add new jobs, update changed ones, and remove jobs that no longer exist. Check `tlon schedule --dry-run` first for changes you didn't intend. `tlon schedule --help` shows an example job and the schedule format.

Each change is printed, and nothing is printed for jobs that are already up to date. On macOS jobs are launchd agents; on Linux, systemd user timers (see [Scheduled jobs](../guides/jobs.md#on-linux)). On Linux it adds a `note:` line when lingering is off, since jobs then stop when you log out.

| Option | |
| --- | --- |
| `--dry-run` | Print the changes without making them. |

## Backups

Copies of what git doesn't keep: agents' databases, and the files in their `outputs/` and `data/`. The [guide](../guides/backups.md) explains it step by step.

### `tlon backup`

Back up now: every agent that's on, or with `--agent`, only that one. It prints a line per agent, and exits with 1 if any wasn't backed up. One backup runs at a time. The scheduler runs the same command every day at 03:00.

| Option | |
| --- | --- |
| `--agent NAME` | Only this agent. Repeat it for more. |

### `tlon backup connect <place>`

Choose where backups go, and make the first one. It lists your agents and asks before anything is copied.

`<place>` is `hf` (the private bucket `you/tlon-backups`), `hf://buckets/you/name`, or a folder's path. The folder must exist.

| Option | |
| --- | --- |
| `--command "…"` | Your own command instead of a place, with `{folder}` where the folder to copy goes. `{agent}` and `{machine}` are filled in too. |
| `--restore-command "…"` | The command that copies back into `{folder}`. |
| `--agents A,B` | Only these agents. |
| `--all` | Every agent that isn't private. |
| `--keep DAYS` | Days of dated copies to keep, from 1 to 365. Default: 7. |
| `--no-new-agents` | Leave out agents made later, until you turn them on. |
| `-y`, `--yes` | Don't ask. The first time, it needs `--agents` or `--all`. |

### `tlon backup status`

Where backups go, and each agent's sizes, last good copy and problem. `--json` prints [the API's JSON](api.md#backups).

### `tlon backup on <agent>`, `off <agent>`

Back up this agent too, starting now, or stop. Its copies stay. A private agent needs a recovery key first.

### `tlon backup copies <agent>`

List an agent's copies, newest first.

| Option | |
| --- | --- |
| `--machine NAME` | The copies another machine made. |
| `--json` | Print the API's JSON. |

### `tlon backup restore <agent>`

Bring back the newest copy of each database, and the files that aren't here. It asks first. The database that's there now is kept beside the restored one, as `<name>.before-restore.<ext>`. Files are never replaced.

| Option | |
| --- | --- |
| `--database ID` | Only this database. |
| `--copy ID` | This copy of it, from `tlon backup copies`, instead of the newest. |
| `--files` | Only the missing files. |
| `--machine NAME` | From the copies another machine made. |
| `-y`, `--yes` | Don't ask. |

### `tlon backup key`

Show the recovery key that opens the backups of [private agents](../guides/backups.md#private-agents), making it the first time. Save it away from this machine.

| Option | |
| --- | --- |
| `--enter` | Type in a key you already have, for a new machine. |
| `--machine NAME` | Type in the key of another machine's backups, to restore from them. |

### `tlon backup delete-plain <agent>`

Delete the copies of a private agent that were made before it was private, so aren't encrypted. It asks first, and they can't be brought back. `-y` doesn't ask.

### `tlon backup disconnect`

Stop backing up. The copies stay where they are.
