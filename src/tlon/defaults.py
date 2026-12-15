"""tlon's defaults in config.toml's `[defaults]` table, as the app edits them: one key at a
time, that line only, committed the way app edits are."""

import re
import tomllib

from tlon import paths


def write(key: str, value, literal: str, message: str):
    """Set `key` to `value` (written as `literal`) in config.toml's `[defaults]` table (only
    that line; the rest stays as written, line endings too) and commit only that file, the way
    app edits are committed: in a temporary index, without pulling. Returns `value`. Refuses
    (context.Refused) when config.toml doesn't parse, would change in any other way, or has
    uncommitted changes."""
    from tlon import context, jobs

    file = paths.config_file()
    deadline = context.Deadline()
    with context.WRITING, jobs._locked("config"):
        before = file.read_bytes() if file.exists() else b""
        try:
            text = before.decode("utf-8")
            old = tomllib.loads(text)
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise context.Invalid("config.toml doesn't parse; fix it by hand",
                                  reason="invalid") from None
        new = with_default(text, key, literal)
        defaults = old.get("defaults", {})
        try:
            same = isinstance(defaults, dict) and tomllib.loads(new) == {
                **old, "defaults": {**defaults, key: value}}
        except tomllib.TOMLDecodeError:
            same = False
        if not same:
            raise context.Invalid("couldn't set the default in config.toml; edit it by hand",
                                  reason="invalid")
        if new == text:
            return value
        data = new.encode("utf-8")
        file.parent.mkdir(parents=True, exist_ok=True)
        repo = context._toplevel(file.parent)
        rel = file.relative_to(repo).as_posix() if repo and file.is_relative_to(repo) \
            else None
        if rel is None or not before \
                or context._run(repo, "ls-files", "--error-unmatch", "--", rel).returncode:
            context._write(file, data)  # not in git yet: nothing to commit
            return value
        head = context._ready(repo)
        if context._dirty(repo, rel):
            raise context._uncommitted("config.toml")
        mode = (context._blob(repo, head, rel) or (b"", "100644"))[1]
        writes = {rel: (data, mode)}
        commit = context._commit_tree(repo, head, writes, [message, context.TRAILER])
        if commit is not None:
            def still() -> None:
                if file.read_bytes() != before or context._dirty(repo, rel):
                    raise context._uncommitted("config.toml")

            context._land(repo, head, commit, writes, deadline, still)
    if commit is not None:
        context._push(repo)  # best effort, as other app edits
    return value


def with_default(text: str, key: str, literal: str) -> str:
    """config.toml with `key = literal` in its `[defaults]` table (added first if missing)."""
    from tlon import jobs

    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    line = f"{key} = {literal}"
    start = next((i for i, text in enumerate(lines) if jobs._header(text) == "defaults"), None)
    if start is None:
        # First, unless top-level keys come first: then after them, before the first table.
        first = next((i for i, text in enumerate(lines) if text.lstrip().startswith("[")),
                     len(lines))
        lines[first:first] = ["[defaults]", line] + ([""] if first < len(lines) else [])
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].lstrip().startswith("[")), len(lines))
        found = next((i for i in range(start + 1, end)
                      if re.match(rf"\s*{key}\s*=", lines[i])), None)
        if found is not None:
            lines[found] = line
        else:
            last = max((i for i in range(start, end)
                        if lines[i].strip() and not lines[i].lstrip().startswith("#")),
                       default=start)
            lines.insert(last + 1, line)
    return newline.join(lines) + newline
