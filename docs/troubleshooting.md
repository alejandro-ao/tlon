# Troubleshooting

Errors from the CLI start with `agents:` and say what to do. Here are the common ones.

## `agents: command not found`

uv installs tools into `~/.local/bin`. Run `uv tool update-shell`, open a new terminal, and check with `which agents`.

## `unknown agent 'x' (…); create one with agents new or register a folder with agents add`

No agent has that name. `agents ls` shows what exists. Create one with `agents new x`, or register an existing folder with `agents add <folder>`. The name comes from `name` in that folder's `agent.toml`.

## `…/agent.toml is named 'x', but its folder is 'y'; make them match`

For agents in `~/.custom-agents/agents/`, the folder name is the agent's name, so it must match `name` in `agent.toml`. Rename one of them.

## `no agent.toml in /path`

The folder you passed to `agents add` has no manifest. See the [`agent.toml` reference](reference/agent-toml.md).

## `…agent.toml: context files not found: …`

A file listed in `context` doesn't exist. Relative paths are relative to the agent's folder; `~` works too. Fix the path or create the file.

## `…agent.toml: jobs.dream: invalid schedule '…'`

Use a [supported schedule](guides/jobs.md#schedule-format), such as `daily 07:00` or `mon,thu 18:00`.

## `tau not found on PATH`

The harness isn't installed, or isn't on the `PATH` the command ran with. Check `which tau`. For scheduled jobs, run `agents schedule` again from a normal terminal so the job gets your current `PATH`.

## `run 1f3c9a2b has no recorded session to resume`

The CLI couldn't tell which harness session that chat created, so it can't reopen it. This happens with chats from before a fix, or if the harness failed before creating a session. Start a new chat instead.

## `'1f' matches 3 runs; use more characters`

A run id prefix must match exactly one run. Copy more of the id from `agents runs`.

## `the claude adapter isn't implemented yet; use --harness tau`

Only Tau works today; pi and Claude Code are on the [roadmap](roadmap.md).

## A scheduled job didn't run

1. `agents jobs`: is the state `scheduled`? If it says `not scheduled` or `out of date`, run `agents schedule`.
2. Read the job's error log: `~/.custom-agents/logs/<agent>/<job>.err.log`.
3. Ask launchd: `launchctl print gui/$(id -u)/com.alejandro.agents.<agent>.<job>` shows the last exit code and the number of runs.
4. Was the Mac off? A job that's due while the Mac is asleep runs on wake, but one that's due while it's off is skipped.

## A job ran but failed

`agents jobs` shows the run id and a non-zero `EXIT`. Open the conversation with `agents resume <run id>` to see what happened, or read the log file listed in `agents runs --json`.

## The agent ignores its skills or `AGENTS.md`

Tau only loads a folder's project files (`AGENTS.md`, `.agents/skills`) if you trust that folder; look for `project-trust: … untrusted` in the output. Anything under your home folder is usually trusted already. If you set `AGENTS_HOME` somewhere else, trust it once in Tau, or pass `-- --approve` to trust it for one run.

## Two agents' commits got mixed up

Agents share the home repository, so each one commits only its own folder (`git commit -- .`) and retries if git is busy. If you see `index.lock` errors, wait a moment and retry; if one stays behind after a crash, delete `~/.custom-agents/.git/index.lock`.

## Tau says `--session-id is only supported in print mode`

You're on a version from before this was fixed. Update with `git -C ~/repos/alejandro-ao/agents pull`; the editable install picks up the change right away.
