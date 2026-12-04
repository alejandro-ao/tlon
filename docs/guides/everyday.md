# Everyday use

Short recipes for common tasks. Replace `content-bot` with your agent's name.

## Talk to an agent

```bash
agents chat content-bot
```

Start with a first message already typed and sent:

```bash
agents chat content-bot -- "what's in the Buffer queue this week?"
```

!!! tip "Shell shortcut"
    Add a function to `~/.zshrc` so the agent's name becomes a command:

    ```zsh
    content-bot() { agents chat content-bot -- "$@"; }
    ```

    Then `content-bot "hi"` opens a chat that starts with "hi".

## Ask for something without opening the harness

```bash
agents run content-bot -p "suggest 3 posts to resurface this week"
```

For long instructions, pipe them in with `-p -`:

```bash
agents run content-bot -p - < brief.md
```

## Continue a conversation

```bash
agents runs content-bot          # find the run
agents resume 7d0e4b11           # reopen it interactively
agents resume last -p "shorter"  # or follow up headless
```

`last` means the newest run. Add `--agent` to get the newest run of one agent:

```bash
agents resume last --agent content-bot
```

A run id prefix is enough, as long as it matches only one run.

## See what a headless run did

When a headless run starts, the CLI prints where its log is:

```console
content-bot: run 7d0e4b11 started; log: ~/.local/state/agents/logs/content-bot/7d0e4b11-….jsonl
```

That file is the harness's full event stream: every message, tool call and result. The quickest way to read it like a conversation is to resume it: `agents resume 7d0e4b11`.

## Use an agent from a script

`--json` prints one result object, which is easy to parse:

```bash
agents run content-bot -p "one-line summary of the queue" --json | jq -r .text
```

```json
{"run_id": "…", "agent": "content-bot", "harness": "tau", "session_id": "…", "text": "…", "exit_code": 0}
```

The command exits with the harness's exit code, so `&&` and `set -e` work as expected.

## Pass options to the harness

Everything after `--` goes to the harness unchanged:

```bash
agents chat content-bot -- -t high              # Tau thinking level
agents run content-bot -p "…" -- -m other-model  # a different model for one run
```

## Check what would be launched

```bash
agents chat content-bot --dry-run
agents run content-bot -p "test" --dry-run
```

This prints the exact harness command and runs nothing.

## Keep track of your agents

```bash
agents ls      # every agent, its harness, its last commit
agents jobs    # every scheduled job, next run, last result
agents runs    # the 20 most recent runs (-n 50 for more, --json for scripts)
```
