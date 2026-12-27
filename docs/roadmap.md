# Roadmap

The CLI grows one small, tested step at a time, each driven by a real agent that needs it.

## Done

- **Step 1: conversations.** `add`, `remove`, `ls`, `chat`, `run`, `runs` and `resume` with the Tau adapter. content-bot launches through it.
- **Step 2: scheduled jobs.** `jobs` and `schedule`, using launchd (Linux came in step 9). content-bot dreams daily at 07:00.
- **Step 3: the tlon home and `tlon new`.** One git repository at `~/.tlon` for all agents, a shared `USER.md` and dreaming skill, templates that interview you when no mission is given, and a staggered daily dream for every new agent. content-bot moved in with its full history (`git subtree add`).
- **Step 4: more harnesses.** Adapters for pi and Claude Code: chat, headless run, resume and skills, checked with real runs.
- **Step 5: `tlon status`.** Health, runs, cost, jobs, git and context per agent, as text or JSON.
- **Step 6: `tlon serve`.** A local JSON API with a token: status, runs, context files and threads, the full conversations read from each harness's session files. It replaced a first built-in dashboard page (`tlon ui`).
- **Step 7: chat over RPC.** `tlon serve` keeps Tau running in its RPC mode for apps: streamed replies, steering while the agent works, stop, and continuing past conversations. Claude Code agents chat too, through its stream-json mode, with its models and effort levels; chats report their capabilities so apps don't check the harness.
- **Step 8: search.** `tlon search` and a search route over every conversation tlon started (an SQLite FTS5 index that updates itself), and renaming conversations from apps.
- **Step 9: servers.** tlon runs on Linux: jobs as systemd timers, `tlon service` keeps `tlon serve` running for apps that connect over SSH, and the API says which machine it is and sends files as downloads. Agents get a `title` apps can rename.
- **Step 10: tlon-app.** A desktop app that talks only to the API: a dashboard, conversations and chat, creating agents, actions (run a job now, retry, resume, pause, edit jobs), settings, context files with their history and undo, and search. It isn't public yet.
- **Step 11: agents' own apps and databases.** An agent can declare [apps](guides/apps.md) (a page or a small web server) and keep SQLite [databases](guides/databases.md), which apps browse read-only.
- **Step 12: Postgres.** An agent can use a [Postgres database](guides/databases.md#postgres) on a server. Its address stays in the Keychain, and apps browse it read-only.

## Next

- **Chat for pi**: its RPC mode is Tau's, so it needs the `PiRpc` driver checked against a real pi.

## Later

These have issues with the details:

- [**Ephemeral agents** (#1)](https://github.com/alejandro-ao/tlon/issues/1): runs that can read an agent's identity but not change it, for experiments and evals.
- [**Evals** (#2)](https://github.com/alejandro-ao/tlon/issues/2): detect when an agent gets worse, and roll back a dream that made it worse.
- [**Slack gateway** (#3)](https://github.com/alejandro-ao/tlon/issues/3): talk to agents in Slack threads, where they can also see each other's messages.

## Not planned

- **Memory databases.** Memory stays as files in git.
- **A framework or SDK.** The CLI builds command lines for existing harnesses; it doesn't wrap them.
- **Direct agent-to-agent calls.** Agents hand work over through shared data, or through the Slack gateway.
