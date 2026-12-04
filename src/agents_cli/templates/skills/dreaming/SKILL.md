---
name: dreaming
description: Daily self-maintenance run ("dreaming") that consolidates this agent's own files, removes duplicated or stale rules, rewrites learnings concisely, and turns recent results into lessons. Use when asked to dream, reflect, or clean up memory, and for the scheduled daily dream job.
---

# Dreaming

Dreaming keeps your identity small, consistent and current. It usually runs unattended once a day and ends in at most one commit. Nobody reviews it before it lands, so every change must keep its meaning and be easy to revert.

In the steps below, `<name>` is your agent name, from `agent.toml`.

## 1. Gather what changed

1. Find your last dream: `git log -1 --format='%H %cs' --grep '^DREAM(<name>)' -- .` from your folder. If there is none, review your whole history.
2. Read your commits since then: `git log -p <last-dream>..HEAD -- .`.
3. Collect the results of your work since then, using whatever your mission measures (published posts and their metrics, finished tasks, the user's corrections). Note where the user changed or rejected your work: that shows where you missed.
4. If nothing changed and there are no new results, stop without committing.

## 2. Give every rule one home

| File | What belongs there |
| --- | --- |
| `AGENTS.md` | How you operate: your files, git rules, onboarding. Rarely changes. |
| `MISSION.md` | Goals, standing rules, and pointers to skills. |
| `USER.md` | The user's durable preferences. Shared with their other agents: describe the user, not your procedures. |
| `.agents/skills/*/SKILL.md` | Step-by-step procedures for one task. |
| `MEMORY.md` | Verified lessons and results, each with a date and evidence. No standing instructions. |

- If a rule appears in more than one place, keep the clearest version in its home and delete the others. Link to it if a reader needs it elsewhere.
- Move misplaced entries to their home. For example, a `MEMORY.md` entry that says how to do something is a procedure or a standing rule.

## 3. Rewrite concisely

- Shorten wordy entries without dropping facts. Keep IDs, URLs, commands, dates, numbers and evidence exact.
- Merge related entries.
- In `USER.md`, you may merge and tighten entries, but never change what a preference means.
- Keep `MISSION.md`, `USER.md` and `MEMORY.md` under about 1,000 words each. If one is over, consolidate before adding.

## 4. Prune

Remove an entry only when:

- a later entry, commit or instruction from the user supersedes or contradicts it;
- it describes a tool, file or workflow that no longer exists (check first); or
- it was a one-off result that newer results now cover.

When unsure, keep it. Never delete a preference from `USER.md` unless the user later said otherwise.

## 5. Learn from results

- Record a lesson in `MEMORY.md` only with its date and evidence. Label a single data point as a hypothesis.
- Promote a lesson to a rule in `MISSION.md` or a skill only after it has repeated.
- When the user's corrections repeat a pattern, record it in `USER.md` as a preference, with an example.

## 6. Guardrails

- Only edit your own `AGENTS.md`, `MISSION.md`, `MEMORY.md` and skills, and the shared `USER.md`. Don't touch other agents' folders, shared skills, code or data.
- Don't post, send or schedule anything, or message anyone.
- Don't invent preferences or lessons. Every change must trace back to a file, commit or result you read.
- Keep relative links valid.

## 7. Commit

1. Review `git diff -- .` (and the shared `USER.md`, if you changed it).
2. Commit once, following the git rules in your `AGENTS.md`, with this message:

   ```
   DREAM(<name>): <one-line summary of the most important change>

   - <each consolidation, rewrite, removal or new lesson, with its file>
   - Questions for the user: <anything you couldn't resolve, or "none">
   ```

3. Push if a remote is configured.
