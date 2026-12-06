# Roadmap

The CLI grows one small, tested step at a time, each driven by a real agent that needs it.

## Done

- **Step 1: conversations.** `add`, `remove`, `ls`, `chat`, `run`, `runs` and `resume` with the Tau adapter. content-bot launches through it.
- **Step 2: scheduled jobs.** `jobs` and `schedule`, using launchd. content-bot dreams daily at 07:00.
- **Step 3: the tlon home and `tlon new`.** One git repository at `~/.tlon` for all agents, a shared `USER.md` and dreaming skill, templates that interview you when no mission is given, and a staggered daily dream for every new agent. content-bot moved in with its full history (`git subtree add`).
- **Step 4: more harnesses.** Adapters for pi and Claude Code: chat, headless run, resume and skills, checked with real runs.
- **Step 5: `tlon status`.** Health, runs, cost, jobs, git and context per agent, as text or JSON.
- **Step 6: `tlon ui`.** A read-only dashboard on localhost: status, run history, transcripts, context files.

## Next

- **Dashboard actions**: run a job now, resume a run, pause a job, from `tlon ui`.

## Later

These have issues with the details:

- [**Ephemeral agents** (#1)](https://github.com/alejandro-ao/tlon/issues/1): runs that can read an agent's identity but not change it, for experiments and evals.
- [**Evals** (#2)](https://github.com/alejandro-ao/tlon/issues/2): detect when an agent gets worse, and roll back a dream that made it worse.
- [**Slack gateway** (#3)](https://github.com/alejandro-ao/tlon/issues/3): talk to agents in Slack threads, where they can also see each other's messages.

## Not planned

- **Memory databases.** Memory stays as files in git.
- **A framework or SDK.** The CLI builds command lines for existing harnesses; it doesn't wrap them.
- **Direct agent-to-agent calls.** Agents hand work over through shared data, or through the Slack gateway.
