# Apps

An **app** is something your agent makes for you to look at: a report, a dashboard, a small tool. It lives in the agent's folder, and you open it from tlon-app.

The quickest way to get one is to ask:

```bash
tlon chat reading-buddy -- "Make me a small dashboard of my reading list, as an app"
```

tlon tells every agent how apps work (in its [note on where files go](context.md#what-an-agent-reads-at-start)), so it knows where to put the code and how to declare it. The rest of this page is what it does, so you can do it yourself or fix it.

## Page or server?

| | Page | Server |
| --- | --- | --- |
| What it is | One HTML file | A command that starts a web server |
| Good for | A report you read | Something that reads live data or answers clicks |
| In `agent.toml` | `page = "outputs/reports/2026-11.html"` | `server = "uv run apps/dashboard/server.py"` |
| Runs | Nothing runs; the file is shown | Only while you use it |

Start with a page. Make a server when the page would go stale.

## Make a page

Put an HTML file in the agent's folder, then declare it in `agent.toml`:

```toml
[apps.report]
title = "November report"
page = "outputs/reports/2026-11.html"
```

`report` is the app's id: lowercase letters, digits and hyphens. The file may not exist yet.

## Make a server

This one lists the books in the agent's `data/books.db` (see [Databases](databases.md)). Keep an app's code in `apps/<id>/`, so it's committed with the rest of the agent. Here, `apps/dashboard/server.py`:

```python
import http.server
import os
import sqlite3


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        db = sqlite3.connect("file:data/books.db?mode=ro", uri=True)
        rows = db.execute("SELECT title, pages FROM books ORDER BY pages").fetchall()
        db.close()
        items = "".join(f"<li>{title}: {pages} pages</li>" for title, pages in rows)
        body = f"<h1>Reading list</h1><ul>{items}</ul>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)


address = (os.environ["HOST"], int(os.environ["PORT"]))
http.server.ThreadingHTTPServer(address, Page).serve_forever()
```

Any language works. There are two rules: listen on `$HOST` and `$PORT`, which tlon sets, and keep running. The command starts in the agent's folder, which is why `data/books.db` is found.

Then declare it:

```toml
[apps.dashboard]
title = "Reading dashboard"
description = "Books by length"
server = "uv run apps/dashboard/server.py"
data = ["books"]
```

`data` names the databases the app uses. It's a label for you and for apps; it doesn't give or limit access.

Try it on its own before opening it from an app:

```bash
cd ~/.tlon/agents/reading-buddy
```

```bash
HOST=127.0.0.1 PORT=8000 uv run apps/dashboard/server.py
```

Open <http://127.0.0.1:8000>, and stop it with Ctrl-C.

## When a server starts and stops

`tlon serve` runs server apps, and nothing else does.

| | When |
| --- | --- |
| **Starts** | When you open it. Never by itself, and never on a schedule. |
| **Is ready** | When it accepts connections on its port. It has 30 seconds, or it counts as failed. |
| **Stops** | When you stop it, 10 minutes after you last used it, or when `tlon serve` exits. |

An open tab in tlon-app counts as using it. Each start may use a different port.

## Open one without tlon-app

The app is just a client of tlon's [local API](../reference/api.md#apps), so `curl` works too. Start the API in one terminal:

```bash
tlon serve
```

In another, start the app:

```bash
TOKEN=$(jq -r .token ~/.tlon/.cache/serve.json)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}' \
  http://127.0.0.1:7777/api/v1/agents/reading-buddy/apps/dashboard/start
```

```console
{"id": "dashboard", "title": "Reading dashboard", …, "status": "running", "port": 57499, …}
```

Open `http://127.0.0.1:57499/`, with the port you got.

## When it doesn't work

- **It fails to start.** What it printed is in `~/.tlon/logs/<agent>/apps/<id>.log`, from its latest start. Lines that start with `tlon:` are tlon's own.
- **`tlon ls` shows the agent as `invalid`.** Something in `agent.toml` is wrong, and the message says what: for example ``apps.dashboard: set either `page` … or `server` …, not both``. The agent can't run until it's fixed.
- **It works by hand but not from tlon.** The command runs without a shell, so pipes, `&&` and `$VARS` don't work in `server`. Put them in a script and run that.

Every key and rule is in the [`agent.toml` reference](../reference/agent-toml.md#appsid).
