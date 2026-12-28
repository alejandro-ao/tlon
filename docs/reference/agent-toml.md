# `agent.toml` reference

The manifest sits at the root of the agent's folder. Unknown keys are rejected, so a typo never fails silently.

```toml
name = "content-bot"                                  # required
title = "Content Bot"                                 # default: the name
description = "Resurfaces and creates posts on X and LinkedIn"
harness = "tau"                                       # default: tau
context = ["MISSION.md", "USER.md", "MEMORY.md"]
skills = ".agents/skills"

[models]
tau = "openai-codex/gpt-6.2-sol"

[look]
color = "pink"
shape = "star"
top = "cap"
extra = "pencil"

[jobs.dream]
schedule = "daily 07:00"
prompt = "Dream: follow the dreaming skill."
```

## Top-level keys

tlon-app can rename any agent (`title`) and edit its `description`, `private`, `ideas` and [`[look]`](#look); for Tau agents its Settings tab can also edit `context`, `workspace_prompt`, `[models] tau`, `thinking` and `[subagents]`; it rewrites only those lines and commits `agent.toml` (see the [API](api.md#agent-settings)).

| Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `name` | string | yes | The name used in every command. Lowercase letters, digits and hyphens; must start with a letter or digit. |
| `title` | string | no | The name apps show, any text on one line (up to 200 characters), such as `Content Bot ✨`. Default: `name`. Renaming changes only this: `name` and the folder stay, so commands, jobs and history keep working. |
| `description` | string | no | One line about what the agent does. |
| `private` | bool | no | Default `false`. With `true`, its databases and files are only ever [backed up](../guides/backups.md#private-agents) encrypted, and only once you turn that on. |
| `harness` | string | no | `tau` (default), `pi` or `claude`. See [how each loads an agent](../concepts.md#harness). |
| `context` | list of paths | no | Files appended to the system prompt at every start, in order. Relative to the agent's folder; `~` is expanded. Each must exist. |
| `skills` | path | no | Folder of skills. Must exist. Tau finds them on its own; pi and Claude Code are pointed here. |
| `models` | table | no | Model to use for each harness. |
| `thinking` | string | no | Tau's thinking level for chats and runs: `off`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max` (passed as `tau --thinking`, for that process only; Tau picks the nearest level a model has). Without it, Tau's remembered default for the model. Other harnesses ignore it. |
| `jobs` | table | no | Scheduled jobs, one sub-table each. |
| `apps` | table | no | Pages and small servers to open from tlon-app, one sub-table each. See [below](#appsid). |
| `data` | table | no | SQLite databases apps can browse, read-only, one sub-table each. See [below](#data). |
| `look` | table | no | How the small being apps draw for the agent looks. See [below](#look). |
| `subagents` | table | no | Whether the agent may hand tasks to subagents, and how deep. See below. |
| `workspace_prompt` | bool | no | Default `true`: after the context files, tlon adds a [workspace guide](../guides/context.md#added-automatically) covering settings, commands, scheduled jobs, files, apps and databases. It tells the agent to keep files in its folder and link them with relative paths so tlon-app can preview them. When a session starts and the folder has no `outputs/` yet, tlon makes it with a `.gitignore` of `*`, so what lands there stays out of git; an `outputs/` that's already there is left alone (delete its `.gitignore` to commit its files). Set `false` to skip both the guide and creating `outputs/`. |
| `ideas` | bool | no | Default `true`: at the end of each job, the agent leaves up to three [ideas](../guides/everyday.md#let-an-agent-suggest-what-to-ask) for what to ask it next, on its page in the apps. tlon adds a short instruction for that to the system prompt of its jobs' runs only, and reads `.tlon/ideas.json` in the agent's folder afterwards. With `false`, nothing is added and the apps hide the ideas. |

The app's scoped models (a short list of Tau models) are one list for every agent, `scoped_models` in config.toml's `[defaults]`: an `agent.toml` with `scoped_models` doesn't load.

## `[models]`

Map a harness name to a model:

```toml
[models]
tau = "openai-codex/gpt-6.2-sol"   # → --provider openai-codex --model gpt-6.2-sol
pi = "openai-codex/gpt-6.1-sol"    # → --model openai-codex/gpt-6.1-sol
claude = "sonnet"                  # → --model sonnet (an alias or a full model id)
```

For Tau, a value without `/` is passed as just `--model`. Without an entry, the harness uses its own default.

## `[subagents]`

Tau agents can hand a task to a subagent: a helper agent with the same model and tools that works on its own and reports back.

```toml
[subagents]
enabled = true   # default: config.toml's [defaults] subagents, else on
max_depth = 1    # 1 or 2: levels of subagents below the agent; default 1
```

With `max_depth = 1` (the default) only the agent itself starts subagents, and they can't start their own; with 2, its subagents may start one more level. tlon always passes the depth, so Tau's own setting doesn't apply. At most 4 run at once. Applies to chats and scheduled runs; a run ends only after its background subagents finish. Other harnesses ignore it.

tlon always starts Tau with its `subagents` extension loaded and with this setting, so turning subagents off in Tau's own UI (`/extensions`, or `~/.tau/settings.json`) only affects `tau` itself, not tlon's agents. That needs a Tau that knows `TAU_ENABLED_EXTENSIONS`; an older one ignores it.

## `[look]` { #look }

tlon-app draws each agent as a small being: a 3D shape made by a formula, wrapped in a grid of lines, with two eyes and one or two things it wears or holds. `[look]` says which:

```toml
[look]
color = "teal"      # its lines
shape = "drop"
top = "party hat"   # what it wears; "plain" for nothing
extra = "book"      # what else it holds or wears; "none" for nothing
```

| Key | Parts |
| --- | --- |
| `color` | `orange`, `pink`, `red`, `purple`, `blue`, `teal`, `green`, `yellow` |
| `shape` | `ball`, `cube`, `gem`, `drop`, `star`, `wave`, `pebble`, `egg` |
| `top` | `plain`, `beanie`, `cap`, `party hat`, `sprout`, `bow tie`, `moustache`, `monocle` |
| `extra` | `none`, `glasses`, `pencil`, `headphones`, `book`, `magnifier`, `calendar`, `heart` |

`tlon new` writes one for you, worked out from the agent's name and description, in a color no other agent has while there's one free. Change any line you like.

Without `[look]`, or for a key it leaves out, tlon works out the part from the name and description. It's the same one every time, and nothing is written to the file. `extra` comes from what the agent is for: one that "drafts posts" gets a pencil, and `none` if no word fits. One with glasses never gets a worked-out monocle.

The parts of older looks (`eyes`, `mouth`, `hands`, and tops such as `cat ears`) are still read, but not drawn; `bow` is drawn as `bow tie`.

A value is lowercase letters, digits and spaces, starting with a letter, 24 characters at most. tlon doesn't check it against the lists above, so an agent with a part from a newer app still loads; an app that doesn't know a part draws the worked-out one. An unknown key is an error.

## `[jobs.<name>]`

The job name uses the same characters as agent names.

| Key | Type | Meaning |
| --- | --- | --- |
| `schedule` | string | When to run: `daily 07:00`, `weekdays 09:30`, `weekends 10:00`, `mon 09:00`, `mon,thu 18:00`. Local time, 24-hour clock. |
| `prompt` | string | The task sent to the agent, as with `tlon run -p`. Read when the job runs. |
| `retries` | integer | Optional. How many times a failed run resumes its session to finish, 0 to 5. Default 1. |

After adding or removing jobs or changing a `schedule`, run `tlon schedule`. See [Scheduled jobs](../guides/jobs.md).

## `[apps.<id>]`

New to this? [Apps](../guides/apps.md) makes one step by step.

An **app** is something the agent made for you to open from tlon-app's Apps tab: an HTML page in its folder, or a small web server it runs. Declare each one under `[apps.<id>]`:

```toml
[apps.dashboard]
title = "Finance dashboard"
description = "Spending by month, from the bank exports"
server = "uv run apps/dashboard/server.py"
data = ["finance"]

[apps.report]
title = "November report"
page = "outputs/reports/2026-11.html"
```

The id uses the same characters as agent names. Each app sets either `page` or `server`, not both.

Keep an app's code in `apps/<id>/`, committed to git, and use `outputs/`, which isn't committed, only for one-off pages like the report above. The `workspace_prompt` instruction tells agents so. This is recommended, not enforced: an app works from anywhere in the agent's folder.

| Key | Type | Meaning |
| --- | --- | --- |
| `title` | string | Optional. The name the app shows, on one line. Default: the id. |
| `description` | string | Optional. One line about it. |
| `page` | path | An HTML file in the agent's folder, relative to it. It must stay inside the folder: no `..`, no `.git`, no link that leads out (the same rules as [`/raw`](api.md#fetching-files)). It doesn't have to exist yet: the [API](api.md#apps) says whether it does. |
| `server` | string | A command that starts a web server, such as `uv run apps/dashboard/server.py`. It's split like a shell would split it, but runs without a shell (no pipes, `&&` or `$VARS`), in the agent's folder. |
| `data` | list of strings | Optional. The ids of the agent's databases the app uses. |

### How a server app runs

`tlon serve` starts a server app only when you open it in tlon-app, never by itself. It picks a free port and runs the command with these variables added to its own environment:

| Variable | Value |
| --- | --- |
| `PORT` | The port to listen on, such as `51234`. |
| `HOST` | `127.0.0.1`. Listen there, not on `0.0.0.0`, so nothing else on the network can reach the app. |
| `TLON_AGENT` | The agent's name. |
| Such as `SUBSCRIBERS_DATABASE_URL` | The address of each [Postgres database](#postgres) the agent has, by its secret's name. |

The server must listen on `$HOST:$PORT` within 30 seconds and keep running in the foreground. A small Python one:

```python
import http.server, os

http.server.ThreadingHTTPServer(
    (os.environ["HOST"], int(os.environ["PORT"])),
    http.server.SimpleHTTPRequestHandler,  # serves the agent's folder; use your own handler
).serve_forever()
```

tlon stops it 10 minutes after it was last opened or looked at (the app checks in every minute while a tab shows it), when you stop it from the app, and when `tlon serve` exits. What it prints goes to `~/.tlon/logs/<agent>/apps/<id>.log`, which the app can show.

If `tlon serve` runs on a [server](../guides/server.md), so do the apps: each listens on the server's own `127.0.0.1`, and tlon-app forwards its port through SSH, as it does for the API.

An agent can point to an app in a reply with a link to `app:<id>`, like `[Finance dashboard](app:dashboard)`. On a line of its own, tlon-app shows it as a card with the app's status and Open beside chat; inside a sentence, as a chip. Nothing opens until you click it. The `workspace_prompt` instruction tells the agent so.

## `[data.<id>]` { #data }

New to this? See [Databases](../guides/databases.md).

tlon-app's Data tab shows an agent's SQLite databases, read-only: their tables, their rows, and the answers to `SELECT` queries. tlon finds the ones in the agent's [`data/` folder](#the-data-folder) on its own. Declare one that's kept anywhere else in the agent's folder:

```toml
[data.finance]
path = "outputs/finance/finance.sqlite3"
title = "Finance"
description = "Every transaction since 2024"
```

The id (`finance` here) uses the same characters as agent names. An agent can have as many as it needs.

| Key | Type | Meaning |
| --- | --- | --- |
| `path` | string | Required, unless there's a `url`. The database file, relative to the agent's folder (or absolute inside it). It must stay in the folder and out of `.git`: a path with `../` that leaves it is rejected when `agent.toml` loads. When it's read, the [`/raw`](api.md#fetching-files) rules apply, so a link that leads out of the folder, or a file with other hard links, isn't read. The file may not exist yet: apps show it as missing. |
| `title` | string | Optional. The name apps show, one line. Default: the id. |
| `description` | string | Optional. A line about what's in it. |

### A Postgres database { #postgres }

With `url` in place of `path`, it's a [Postgres database](../guides/databases.md#postgres) on a server:

```toml
[data.subscribers]
title = "Subscribers"
url = "secret:SUBSCRIBERS_DATABASE_URL"
read_url = "secret:SUBSCRIBERS_DATABASE_READ_URL"
```

tlon-app writes these lines when you connect one. `title` and `description` are as above.

| Key | Type | Meaning |
| --- | --- | --- |
| `url` | string | Required. The name of the secret with the database's address, after `secret:`. The agent uses this address. |
| `read_url` | string | Optional. The name of the one with a read-only login. The Data tab uses it. Without it, the tab uses `url`. |
| `certificate` | string | Optional. Only `"unchecked"`: tlon connects even though it can't verify the server's certificate. tlon-app writes it when you accept that. Without it, tlon refuses such a server before sending the login. |

- The address itself never goes here: `agent.toml` is in git, and the address has a password. An `agent.toml` with one doesn't load.
- A secret's name is `DATABASE_URL` or ends in `_DATABASE_URL` (`_DATABASE_READ_URL` for a read-only one), in capitals, digits and underscores.
- `certificate` is about tlon's own connections. The agent's driver follows the address, such as its `sslmode`.
- A tlon from before Postgres databases doesn't know these keys, and doesn't load an agent that has them. Update tlon on every machine that shares the agent.
- The secrets are in the macOS Keychain, or on Linux in `~/.local/share/tlon/secrets.json`. They belong to one agent on one machine: `tlon remove` deletes them, and on another machine you enter them again.
- The agent, its jobs and its [apps](#appsid) get each address in an environment variable with the secret's name.

### The `data/` folder

Any SQLite file directly in the agent's `data/` folder is listed too, with nothing to declare. tlon knows it by its first bytes (SQLite's `SQLite format 3` header), whatever its name or extension. Its id is its name without the extension, in lowercase letters, digits and hyphens: `Finance 2025.db` is `finance-2025`, and if that's taken, `finance-2025-2`. SQLite's own `-wal`, `-shm` and `-journal` files, other files and subfolders are left out. A declared file that's in `data/` is listed once, as declared.

`tlon new` gives each new agent a `.gitignore` with `data/` in it, so its databases stay on this machine and out of git. Agents made before don't have it: add `data/` to their `.gitignore` if you want the same.

tlon only reads these files, and never writes to them. See [Databases](api.md#databases) in the API for the routes and how read-only is enforced.
