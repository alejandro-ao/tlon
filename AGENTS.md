# agents CLI contributor instructions

- Users start at `README.md`; the full documentation is in `docs/` (built with Zensical from `mkdocs.yml`, published to GitHub Pages by `.github/workflows/docs.yml`). When behavior or a command changes, update the matching page: `docs/reference/cli.md` for commands and options, `docs/reference/agent-toml.md` for manifest keys, `docs/reference/files.md` for paths, `src/agents_cli/templates/` for what `agents new` writes, plus any guide that shows it.
- Write docs for beginners: plain words, a working example before the details, and output that matches what the CLI really prints.
- Stdlib only at runtime; Python 3.12+; run everything with `uv`.
- Checks after any change: `uv run ruff check .` and `uv run pytest`. After a docs change: `uv run --group docs zensical build --strict --clean`.
- Tests never call a real harness or launchctl: they put a fake `tau` on `PATH`, stub `launchd._launchctl`, and point `AGENTS_HOME`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `AGENTS_LAUNCH_AGENTS_DIR` at a temp dir (the autouse fixture in `tests/conftest.py`). Never run code that touches the real `~/.custom-agents` from a test.
- A new harness is one class in `src/agents_cli/harnesses.py`, plus its notes in `docs/concepts.md` and the reference pages. Verify its flags against `<harness> --help` and one real headless run before relying on them.
