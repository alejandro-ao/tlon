# Everyday use

Short recipes for common tasks. Replace `content-bot` with your agent's name.

## Talk to an agent

```bash
tlon chat content-bot
```

Start with a first message already typed and sent:

```bash
tlon chat content-bot -- "what's in the Buffer queue this week?"
```

!!! tip "Shell shortcut"
    Add a function to `~/.zshrc` so the agent's name becomes a command:

    ```zsh
    content-bot() { tlon chat content-bot -- "$@"; }
    ```

    Then `content-bot "hi"` opens a chat that starts with "hi".

## Ask for something without opening the harness

```bash
tlon run content-bot -p "suggest 3 posts to resurface this week"
```

For long instructions, pipe them in with `-p -`:

```bash
tlon run content-bot -p - < brief.md
```

## Let an agent suggest what to ask

An agent's page in the apps shows up to three ideas for what to ask it next, such as "Plan next week's posts", each with the reason behind it. Picking one only puts it in the message box, so you can change it or leave it: nothing is sent until you send it.

The agent writes them itself, at the end of each of its [jobs](jobs.md). For new ones now, ask in the terminal, or with "New ideas" in the app:

```bash
tlon run content-bot --ideas
```

```console
- Plan next week's posts (Nothing is scheduled after Thursday.)
```

Ideas go away after a week, or once you use them. While an agent has none, you see ready-made ones, such as finding out why a job failed.

To turn them off for one agent, add this near the top of its `agent.toml`, before the first `[table]`:

```toml
ideas = false
```

## Continue a conversation

```bash
tlon runs content-bot          # find the run
tlon resume 7d0e4b11           # reopen it interactively
tlon resume last -p "shorter"  # or follow up headless
```

`last` means the newest run. Add `--agent` to get the newest run of one agent:

```bash
tlon resume last --agent content-bot
```

A run id prefix is enough, as long as it matches only one run.

## See what a headless run did

When a headless run starts, the CLI prints where its log is:

```console
content-bot: run 7d0e4b11 started; log: ~/.tlon/logs/content-bot/7d0e4b11-….jsonl
```

That file is the harness's full event stream: every message, tool call and result. The quickest way to read it like a conversation is to resume it: `tlon resume 7d0e4b11`.

## Use an agent from a script

`--json` prints one result object, which is easy to parse:

```bash
tlon run content-bot -p "one-line summary of the queue" --json | jq -r .text
```

```json
{"run_id": "…", "agent": "content-bot", "harness": "tau", "session_id": "…", "text": "…", "exit_code": 0}
```

The command exits with the harness's exit code, so `&&` and `set -e` work as expected.

## Pass options to the harness

Everything after `--` goes to the harness unchanged:

```bash
tlon chat content-bot -- -t high              # Tau thinking level
tlon run content-bot -p "…" -- -m other-model  # a different model for one run
```

## Check what would be launched

```bash
tlon chat content-bot --dry-run
tlon run content-bot -p "test" --dry-run
```

This prints the exact harness command and runs nothing.

## Keep track of your agents

```bash
tlon status          # every agent: health, last run, next job, problems
tlon status content-bot   # one agent in detail: runs, cost, git, context, skills
tlon serve           # the local API that tlon-app reads
tlon ls      # every agent, its harness, its last commit
tlon jobs    # every scheduled job, next run, last result
tlon runs    # the 20 most recent runs (-n 50 for more, --json for scripts)
```
