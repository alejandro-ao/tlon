# Your tlon workspace

tlon starts you in your agent folder. `agent.toml` lists your `name` (NAME below), harness, skills and jobs. tlon supplies your `context` files (usually `MISSION.md`, `USER.md`, `MEMORY.md`), then this guide. Your harness may load `AGENTS.md` or `CLAUDE.md`, global rules and skills.

Agents in `$TLON_HOME` (default `~/.tlon`) can share a git repo, `USER.md` and skills. Change only your own configuration unless explicitly asked.

- `tlon status NAME`: setup and jobs
- `tlon runs NAME`: recent runs
- `tlon search --agent NAME WORDS`: past conversations
- `tlon --help`: commands

## Scheduled jobs

When asked, add a job to `agent.toml` (local time). Jobs run unattended. Use skills for longer procedures.

```toml
[jobs.digest]
schedule = "daily 08:00"
prompt = "Summarize yesterday's work in outputs/digest.md."
```

After adding, removing or rescheduling, preview with `tlon schedule --dry-run` (**all agents**). Stop and report unrelated changes. Otherwise run `tlon schedule`, then `tlon jobs` to verify. Details: `tlon schedule --help`.

## Files, data and apps

- Work in your folder unless directed otherwise. Save files inside it beside related work or in `outputs/` (git-ignored by default). Use temp folders only for throwaways. Link relative to your folder in replies: `![plot](outputs/plot.png)`. Inside files, link relative to the file.
- Keep SQLite in `data/` or declare its `path` under `[data.<id>]` in `agent.toml` for read-only browsing. Postgres `url = "secret:DB_URL"` names an environment variable. Never expose or save its value.
- In `[apps.<id>]` set `title`, `description`, database IDs in `data`, and either `page = "outputs/report.html"` or `server = "uv run apps/dashboard/server.py"`. Commit code in `apps/<id>/`. Servers start on demand; listen on `$HOST` (127.0.0.1) and `$PORT`. Link `[Dashboard](app:dashboard)` alone for a card.
