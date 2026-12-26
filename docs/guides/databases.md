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

## Postgres

Use a Postgres database when the data already lives in one, or when something besides the agent needs it too. Any works: Neon, Supabase, or your own server.

In tlon-app, open the agent's **Data** tab and choose **Connect a database**. You paste two addresses:

| Address | Who uses it |
| --- | --- |
| The one your provider gives you | The agent and its apps, to read and write |
| A read-only one (recommended) | The Data tab, so it can't change anything |

If you have no read-only one, tlon offers to make it: it shows the SQL, and runs it when you say so.

tlon tries both before saving. Then `agent.toml` gets the database's name, but not its address:

```toml
[data.subscribers]
title = "Subscribers"
url = "secret:SUBSCRIBERS_DATABASE_URL"
read_url = "secret:SUBSCRIBERS_DATABASE_READ_URL"
```

### If tlon can't verify the server

A server proves who it is with a certificate. If tlon can't verify it, it sends nothing and asks you first. The usual reasons:

- **Your provider signs its own certificates.** Supabase does.
- **It's your own server**, with a certificate you made.
- **It isn't your server.** Someone on the network is in between, and would get what you send.

On a network you trust, with an address you copied from your provider, you can accept it. The connection is still encrypted. tlon remembers it in `agent.toml`, for this server only:

```toml
certificate = "unchecked"
```

Delete that line to have the certificate checked again.

This is about what tlon does: the Data tab and testing. The agent's own programs follow the address. With `sslmode=require`, which most providers put in it, they connect without verifying the server, whatever you chose here. To have them verify it too, ask the agent to connect with `sslmode="verify-full"` and your provider's certificate (`sslrootcert`).

### Where the addresses are

The addresses have passwords, so they're kept out of git: in the macOS Keychain, or on Linux in `~/.local/share/tlon/secrets.json`, which only you can read. On another machine, enter them again.

### How the agent uses it

The address is in an environment variable with the secret's name, for that agent and its apps only. In a script the agent writes:

```python
# /// script
# dependencies = ["psycopg[binary]"]
# ///
import os
import psycopg

with psycopg.connect(os.environ["SUBSCRIBERS_DATABASE_URL"]) as db:
    print(db.execute("SELECT count(*) FROM subscribers").fetchone())
```

A chat that was open when you connected needs `/reload` to see it, and an app that was running needs a restart.

### Good to know

- You connect, change and disconnect databases on the computer itself. From a [paired phone](remote.md) you can only browse them.
- One agent owns each connection. To use a database from two agents, connect it in both.
- An agent can run any program, so it can read its own address. Give it a login that can do no more than it needs.
- Without a read-only address, the Data tab still runs only reading queries, inside a read-only transaction. But a login that can write may call functions with effects of their own.
- `tlon backup` doesn't copy Postgres databases. Use your provider's backups.
- tlon doesn't keep asking a database whether it's there, so one that sleeps when idle stays asleep.

## Show it in an app

An agent can build a dashboard on its database. See [Apps](apps.md#make-a-server) for one that does.

The rules on ids and paths are in the [`agent.toml` reference](../reference/agent-toml.md#data).
