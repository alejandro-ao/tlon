# Command reference

```text
agents <command> [options] [-- harness arguments]
```

Every command accepts `--help`. On `chat`, `run` and `resume`, anything after `--` is passed to the harness unchanged. Errors print one line starting with `agents:`, and the command exits with `1`. `run` and `resume` exit with the harness's own exit code.

## Agents

### `agents add <folder>`

Register the agent in `<folder>`. The folder must contain a valid `agent.toml`, and its `name` must not already be registered to a different folder. Registering the same folder again is harmless.

### `agents remove <name>`

Unregister an agent. Its folder and files are untouched. Run `agents schedule` afterwards to remove its jobs.

### `agents ls`

List registered agents with their harness, last git commit and folder. An agent whose manifest has a problem is shown as `invalid`, with the reason.

## Conversations

### `agents chat <name>`

Open the harness's interactive interface for the agent, in its folder and with its context files loaded. When you quit, the CLI records the session and prints the command to continue it.

| Option | |
| --- | --- |
| `--harness {tau,pi,claude}` | Use a different harness than the manifest's. |
| `--dry-run` | Print the harness command and stop. |

### `agents run <name> -p <task>`

Run one task headless, then print the agent's final answer. The run is recorded and its full transcript is saved as a log.

| Option | |
| --- | --- |
| `-p, --prompt <task>` | The task. Use `-` to read it from stdin. Required. |
| `--json` | Print `{"run_id", "agent", "harness", "session_id", "text", "exit_code"}` instead of the text. |
| `--job <name>` | Record the run under a job name. This is what scheduled jobs use. |
| `--harness {tau,pi,claude}` | Use a different harness than the manifest's. |
| `--dry-run` | Print the harness command and stop. |

### `agents resume <run>`

Continue an earlier run's conversation, using the harness that started it. `<run>` is a run id, a unique prefix of one, or `last`.

| Option | |
| --- | --- |
| `--agent <name>` | With `last`: the newest run of this agent. |
| `-p, --prompt <message>` | Send a follow-up headless instead of opening the interface. `-` reads stdin. |
| `--json` | With `-p`: print the result as JSON. |
| `--dry-run` | Print the harness command and stop. |

### `agents runs [name]`

List recent runs, oldest first: id, agent, kind (`chat`, `run`, `resume` or the job name), harness, start time and exit code (`running` if it hasn't finished).

| Option | |
| --- | --- |
| `-n, --limit <n>` | How many runs to show. Default 20. |
| `--json` | One JSON object per run, with every recorded field, including the log path. |

## Jobs

### `agents jobs`

List every registered agent's jobs: schedule, next run, last run and its exit code, and state (`scheduled`, `not scheduled` or `out of date`). Only jobs defined in agent manifests are listed.

### `agents schedule`

Make launchd match the manifests: add new jobs, update changed ones, and remove jobs that no longer exist. Each change is printed, and nothing is printed for jobs that are already up to date. macOS only.

| Option | |
| --- | --- |
| `--dry-run` | Print the changes without making them. |
