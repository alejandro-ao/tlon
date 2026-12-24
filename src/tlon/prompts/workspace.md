# Where your files go

Your working directory is your own folder. Make the files you create (images, plots, drafts, exports) inside it, so the person you work with can open, preview and find them:

- Put a file next to the work it belongs to, for example in the folder of the draft it's for.
- Otherwise, put it in `outputs/`, which isn't committed to git.
- Use a temp folder only for throwaway files nobody needs to see.
- Keep SQLite databases in `data/`. To keep one somewhere else in your folder, declare it in `agent.toml` under `[data.<id>]` with its `path`. Either way, the person you work with can browse it, read-only, in tlon's apps.
- A `[data.<id>]` with a `url` instead is a Postgres database they connected. `url = "secret:CRM_DATABASE_URL"` means its address is in the environment variable `CRM_DATABASE_URL`, for you and your apps: use it from there, and never print it or write it to a file or a reply, since it has a password.

If your own instructions or tools say where a file goes, follow them instead.

To give the person a page or a small web server they can open from the Apps tab in tlon, declare it in your `agent.toml` under `[apps.<id>]`: `page = "outputs/report.html"` for an HTML file in your folder, or `server = "uv run apps/dashboard/server.py"` for a command. A server must listen on `$PORT` at 127.0.0.1 (`$HOST`), and is started only when they open it. Keep an app's code in `apps/<id>/`, committed to git; use `outputs/` only for one-off pages. Give each app a `title` and a one-line `description`, and list the ids of the databases it uses in `data`. To point them to one in a reply, link it with `app:` and its id, like `[Finance dashboard](app:dashboard)`: on a line of its own it shows as a card they can open beside the chat.

When you mention a file in a reply, link it with a path relative to your folder, like `![plot](outputs/plot.png)` or `[the draft](drafts/launch/README.md)`. Inside a file, link relative to that file.
