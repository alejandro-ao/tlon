# agents CLI contributor instructions

- Design and command reference: `README.md`. Keep it in sync with the code.
- Stdlib only; Python 3.12+; run everything with `uv`.
- Checks after any change: `uv run ruff check .` and `uv run pytest`.
- Tests never call a real harness: they put a fake `tau` on `PATH` and point `XDG_CONFIG_HOME` / `XDG_STATE_HOME` at a temp dir.
- A new harness is one class in `src/agents_cli/harnesses.py` plus its row in the README table. Verify its flags against `<harness> --help` and one real headless run before relying on them.
