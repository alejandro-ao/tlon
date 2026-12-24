# Databases

When an agent collects data that keeps growing, such as transactions, books or results, a Markdown file gets slow to read and easy to break. Let it use an SQLite database: a single file that needs no server.

Ask for it:

```bash
tlon chat reading-buddy -- "Keep my books in a database, with pages and finish dates"
```

The agent makes a file such as `data/books.db` in its folder, and there's nothing to set up. tlon finds it, and tlon-app shows it in the agent's Data tab.

## Where to keep it

| Where | What to do |
| --- | --- |
| Directly in the agent's `data/` folder | Nothing. Any SQLite file there is found, whatever its extension. |
| Anywhere else in the agent's folder, or in a subfolder of `data/` | Declare it in `agent.toml`. |
| Outside the agent's folder | Not possible: tlon doesn't read it. |

To declare one:

```toml
[data.finance]
path = "outputs/finance/finance.sqlite3"
title = "Finance"
description = "Every transaction since 2024"
```

Declaring one that's in `data/` works too, to give it a title.

## Who can change it

- **The agent** reads and writes it like any other file.
- **Apps never write to it.** tlon opens it read-only: you can browse tables and run `SELECT` queries, and anything that would change the data is refused.

To change something, ask the agent.

## It isn't in git

`tlon new` gives each agent a `.gitignore` with `data/` in it. Databases change often and may be private, so they stay on this machine. That means **git doesn't back them up**, and neither does pushing your tlon home. [`tlon backup`](backups.md) does: set it up once and it copies them every day.

An agent made before tlon did this may not have that line. Add `data/` to the `.gitignore` in its folder.

## Look inside from a terminal

With SQLite's own command:

```bash
sqlite3 -readonly ~/.tlon/agents/reading-buddy/data/books.db "SELECT title FROM books WHERE finished IS NULL"
```

Or through tlon's [local API](../reference/api.md#databases), as apps do, while `tlon serve` runs:

```bash
TOKEN=$(jq -r .token ~/.tlon/.cache/serve.json)
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7777/api/v1/agents/reading-buddy/data
```

```console
{"databases": [{"id": "books", "title": "books", …, "path": "data/books.db", "origin": "found", "exists": true, …, "tables": 1, "error": null}]}
```

## Show it in an app

An agent can build a dashboard on its database. See [Apps](apps.md#make-a-server) for one that does.

The rules on ids and paths are in the [`agent.toml` reference](../reference/agent-toml.md#data).
