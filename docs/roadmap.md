# Roadmap

The CLI grows one small, tested step at a time, each driven by a real agent that needs it.

## Done

- **Step 1: conversations.** `add`, `remove`, `ls`, `chat`, `run`, `runs` and `resume` with the Tau adapter. content-bot launches through it.
- **Step 2: scheduled jobs.** `jobs` and `schedule`, using launchd. content-bot dreams daily at 07:00.

## Next

- **Step 3: `agents new <name>`.** Create an agent from a template: identity files, the dreaming skill, `.gitignore` and `agent.toml`, with a shared `USER.md`. The first agent built this way will be impact-bot.
- **Step 4: more harnesses.** Adapters for pi and Claude Code, each checked with one headless dream.

## Later

These have issues with the details:

- [**Ephemeral agents** (#1)](https://github.com/alejandro-ao/agents/issues/1): runs that can read an agent's identity but not change it, for experiments and evals.
- [**Evals** (#2)](https://github.com/alejandro-ao/agents/issues/2): detect when an agent gets worse, and roll back a dream that made it worse.
- [**Slack gateway** (#3)](https://github.com/alejandro-ao/agents/issues/3): talk to agents in Slack threads, where they can also see each other's messages.

## Not planned

- **Memory databases.** Memory stays as files in git.
- **A framework or SDK.** The CLI builds command lines for existing harnesses; it doesn't wrap them.
- **Direct agent-to-agent calls.** Agents hand work over through shared data, or through the Slack gateway.
