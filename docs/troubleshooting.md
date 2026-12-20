# Troubleshooting

Errors from the CLI start with `tlon:` and say what to do. Here are the common ones.

## `tlon: command not found`

uv installs tools into `~/.local/bin`. Run `uv tool update-shell`, open a new terminal, and check with `which tlon`.

## `unknown agent 'x' (…); create one with tlon new or register a folder with tlon add`

No agent has that name. `tlon ls` shows what exists. Create one with `tlon new x`, or register an existing folder with `tlon add <folder>`. The name comes from `name` in that folder's `agent.toml`.

## `…/agent.toml is named 'x', but its folder is 'y'; make them match`

For agents in `~/.tlon/agents/`, the folder name is the agent's name, so it must match `name` in `agent.toml`. Rename one of them.

## `no agent.toml in /path`

The folder you passed to `tlon add` has no manifest. See the [`agent.toml` reference](reference/agent-toml.md).

## `…agent.toml: context files not found: …`

A file listed in `context` doesn't exist. Relative paths are relative to the agent's folder; `~` works too. Fix the path or create the file.

## `…agent.toml: jobs.dream: invalid schedule '…'`

Use a [supported schedule](guides/jobs.md#schedule-format), such as `daily 07:00` or `mon,thu 18:00`.

## `tau not found on PATH`

The harness isn't installed, or isn't on the `PATH` the command ran with. Check `which tau`. For scheduled jobs, run `tlon schedule` again from a normal terminal so the job gets your current `PATH`.

## `run 1f3c9a2b has no recorded session to resume`

The CLI couldn't tell which harness session that chat created, so it can't reopen it. This happens with chats from before a fix, or if the harness failed before creating a session. Start a new chat instead.

## `'1f' matches 3 runs; use more characters`

A run id prefix must match exactly one run. Copy more of the id from `tlon runs`.

## `Warning: No project session found with id '…'; creating a new session with that id.`

pi prints this when a run starts a new session under the id tlon picked. It's expected; nothing is wrong.

## Limiting what a Claude Code agent can do

Claude agents run with full permissions (`--permission-mode bypassPermissions`): nothing asks for approval. To restrict one run, pass Claude's own flags after `--`, for example `tlon run my-agent -p "…" -- --disallowedTools "Bash(git push:*)"`.

## A scheduled job didn't run

1. `tlon jobs`: is the state `scheduled`? If it says `not scheduled` or `out of date`, run `tlon schedule`. Jobs installed by tlon versions before pausing, or catching up, existed show `out of date` once: run `tlon schedule` to update them. Does `NEXT` say `paused`? Then `tlon unpause <agent>`.
2. Read the job's error log: `~/.tlon/logs/<agent>/<job>.err.log`.
3. Ask launchd: `launchctl print gui/$(id -u)/com.alejandro.tlon.<agent>.<job>` shows the last exit code and the number of runs. On Linux, ask systemd: `systemctl --user status tlon.<agent>.<job>.service`; and if jobs stop when you log out, turn on lingering (`sudo loginctl enable-linger $USER`).
4. Was the machine off? A job runs once when it's back, for the latest time it missed, unless it already ran since then or its next time is less than an hour away (see [When the machine was off](guides/jobs.md#when-the-machine-was-off)). The last line of `<job>.err.log` says why a start was skipped. On a Mac, jobs installed by an older tlon catch up only after `tlon schedule`.

## A job ran but failed

`tlon jobs` shows the run id and a non-zero `EXIT`. Open the conversation with `tlon resume <run id>` to see what happened, or read the log file listed in `tlon runs --json`.

## The agent ignores its skills or `AGENTS.md`

Tau only loads a folder's project files (`AGENTS.md`, `.agents/skills`) if you trust that folder; look for `project-trust: … untrusted` in the output. Anything under your home folder is usually trusted already. If you set `TLON_HOME` somewhere else, trust it once in Tau, or pass `-- --approve` to trust it for one run.

## Two agents' commits got mixed up

Agents share the home repository, so each one commits only its own folder (`git commit -- .`) and retries if git is busy. If you see `index.lock` errors, wait a moment and retry; if one stays behind after a crash, delete `~/.tlon/.git/index.lock`.

## Tau says `--session-id is only supported in print mode`

You're on a version from before this was fixed. Update with `git -C ~/repos/alejandro-ao/tlon pull`; the editable install picks up the change right away.
