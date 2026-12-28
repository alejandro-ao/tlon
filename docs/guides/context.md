# Skills and context

An agent starts every conversation from nothing but what it reads. That's its **context**: files about its job, and **skills**, which are step-by-step procedures. This page shows what an agent reads, and how to change it.

To see an agent's own context files and skills:

```bash
tlon status reading-buddy
```

```console
Context
  AGENTS.md   2.9 KB  edited 1m ago
  MISSION.md  0.2 KB  edited 1m ago
  USER.md     0.3 KB  edited 1m ago
  MEMORY.md   0.1 KB  edited 1m ago

Skills
  dreaming -> ../../../../shared/skills/dreaming
```

## What an agent reads at start

| What | Where it comes from |
| --- | --- |
| `AGENTS.md` | The agent's folder. Always read, so you don't list it. |
| Context files | The `context` list in `agent.toml`: `MISSION.md`, `USER.md` and `MEMORY.md` for a new agent. |
| Skills | The `skills` folder in `agent.toml`: `.agents/skills`. Only each `SKILL.md` counts at start; the skill's other files are read when the agent uses it. |
| tlon's workspace guide | Added by tlon after the context files: how to find the agent's settings, jobs and conversations, schedule work, and use files, apps and databases. Jobs get one more note, to leave [ideas](everyday.md#let-an-agent-suggest-what-to-ask) for what to ask next. |
| Your global files | Added by the harness. See below. |

### Added automatically

You won't find the last two rows in the agent's `context` list.

**The workspace guide** (`workspace.md`) comes with tlon. For example, ask an agent “How would you schedule a weekday report? Don't change anything.” It has a job example and knows how to preview changes. It can look up its own settings in `agent.toml` and check `tlon status` with its name. You don't need to copy these instructions into `AGENTS.md`.

To leave out the whole guide and stop tlon from creating `outputs/`, set this at the top of `agent.toml`:

```toml
workspace_prompt = false
```

The note about ideas is left out with `ideas = false`.

**Your global files** depend on the harness:

| Harness | Also reads |
| --- | --- |
| Tau | `AGENTS.md` and `skills/` in `~/.agents` and `~/.tau`, Tau's own `SYSTEM.md` and `APPEND_SYSTEM.md`, and any `AGENTS.md` in the folders above the agent's, up to its project's root (usually `~/.tlon` for agents in the home) |
| Claude Code | Your own Claude setup: `~/.claude/CLAUDE.md`, plugins and hooks |
| pi | Its own global setup; see [pi's site](https://pi.dev) |

So a rule in `~/.agents/AGENTS.md` reaches every Tau agent. Use it for rules that are really about you, and keep the rest in one agent. In a chat with a Tau agent, tlon-app lists these files beside the conversation. For the other harnesses it lists only the workspace guide.

## Change what it reads

You can edit any of these files yourself, but the agent can also do it. Tell it once, and it writes the rule down and commits it:

```text
Remember: never suggest a book over 500 pages.
```

| To change | Edit |
| --- | --- |
| What it's for, and standing rules | `MISSION.md` |
| What it knows about you | `USER.md`. In the tlon home it's one shared file, so every agent sees the change. |
| What it has learned | `MEMORY.md` |
| How it does one task | A skill |

To load one more file at every start, add it to `context`:

```toml
context = ["MISSION.md", "USER.md", "MEMORY.md", "STYLE.md"]
```

The file must exist, or the agent won't start. Everything here is read every time, so keep it short: long instructions for one task belong in a skill.

## Add a skill

A skill is a folder with a `SKILL.md`. Make `.agents/skills/summarize/SKILL.md` in the agent's folder:

```markdown
---
name: summarize
description: Summarize a book or article. Use when asked for a summary.
---

# Summarize

1. Read the whole text first.
2. Write three sentences: what it says, why it matters, who should read it.
3. Save it in `summaries/`, and link to it in your reply.
```

The `description` is how the agent decides when to use the skill, so say when, not only what. Nothing goes in `agent.toml`.

### Share a skill between agents

Keep it in `~/.tlon/shared/skills/`, and link to it from each agent's folder:

```bash
cd ~/.tlon/agents/reading-buddy
```

```bash
ln -s ../../../../shared/skills/house-style .agents/skills/house-style
```

A change to it now reaches every agent that links to it. That's how the `dreaming` skill works. Commit the new files as you would any other in `~/.tlon`.

## When a change takes effect

At the next start: the next `tlon run`, `tlon chat` or scheduled job. A conversation that's already open keeps what it read. In tlon-app, send `/reload` in a chat with a Tau agent to read everything again.

A Claude Code conversation is different: it keeps its first instructions even when you resume it later. Start a new one to use the change.

## When it seems to ignore a file

- **Is it loaded?** `tlon chat reading-buddy --dry-run` prints the command tlon would run. Tau and pi get one `--append-system-prompt` for each context file, then the workspace guide by default. `AGENTS.md` isn't there, since they read it themselves.
- **Does Tau trust the folder?** If not, it skips the folder's `AGENTS.md` and skills. See [Troubleshooting](../troubleshooting.md#the-agent-ignores-its-skills-or-agentsmd).
- **Is there a `CLAUDE.md`?** Then Claude Code reads that, and tlon doesn't add `AGENTS.md`.
- **Do two files disagree?** Check the global ones too. The daily [dream](../concepts.md#dreaming) tidies the agent's own files, never yours.

How each harness gets these files is in [Concepts](../concepts.md#harness).
