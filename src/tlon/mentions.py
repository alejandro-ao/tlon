"""Files to mention in a message: the app's `@` completion (`GET /agents/<name>/paths`).

Like Tau's own `@` completion in its terminal UI: paths relative to the agent's folder, folders
with a trailing `/`, the same folders skipped (`.git`, `node_modules`, caches…). The message
carries `@path` as written; the agent opens the file itself. Hidden files and gitignored ones
(`outputs/`, `attachments/`) are listed: they're often what you mean. Symlinks are listed,
never followed, so nothing outside the folder shows.
"""

import os
from pathlib import Path

# Tau's IGNORED_FILE_COMPLETION_DIRS.
SKIP = frozenset({".git", ".hg", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tau", ".tlon",
                  ".tox", ".venv", "__pycache__", "build", "dist", "node_modules"})
SCAN_LIMIT = 20_000  # entries looked at, at most: an agent folder is small
DEFAULT_LIMIT, MAX_LIMIT = 50, 200


def _walk(root: Path) -> tuple[list[tuple[str, bool]], bool]:
    """Every `(relative path, is a folder)` under `root`, shallow first; and whether the scan
    stopped at SCAN_LIMIT."""
    found: list[tuple[str, bool]] = []
    queue = [""]
    while queue:
        rel = queue.pop(0)
        try:
            with os.scandir(root / rel if rel else root) as entries:
                children = sorted(entries, key=lambda e: e.name.lower())
        except OSError:
            continue
        for entry in children:
            if entry.name in SKIP:
                continue
            path = f"{rel}/{entry.name}" if rel else entry.name
            try:
                folder = entry.is_dir(follow_symlinks=False)
            except OSError:
                folder = False
            found.append((path, folder))
            if len(found) >= SCAN_LIMIT:
                return found, True
            if folder:
                queue.append(path)
    return found, False


def _rank(path: str, last: str) -> tuple:
    """Best first: the name (not just a folder above it) has `last`, the word being typed, at
    its start; then shallower, shorter paths."""
    name = path.rsplit("/", 1)[-1].lower()
    return (not name.startswith(last), last not in name, path.count("/"), len(path), path)


def search(root: Path, query: str = "", limit: int = DEFAULT_LIMIT) -> dict:
    """`{paths: [{path, kind}], truncated, partial}`: the files and folders whose relative path
    has every word of `query` (any case; `/` counts as a word break too). `truncated`: more
    matched than `limit`; `partial`: the folder has more than SCAN_LIMIT entries and only the
    first were searched. A query ending in `/` (a folder picked) lists what's in it, not the
    folder itself."""
    words = [w for w in query.lower().replace("/", " ").split() if w]
    inside = query.lower().strip() if query.endswith("/") else None
    found, partial = _walk(root)
    matches = [(p, d) for p, d in found
               if all(w in p.lower() for w in words) and (p.lower() + "/") != inside]
    last = "" if inside or not words else words[-1]
    matches.sort(key=lambda m: _rank(m[0], last))
    return {"paths": [{"path": p + "/" if d else p, "kind": "dir" if d else "file"}
                      for p, d in matches[:limit]],
            "truncated": len(matches) > limit, "partial": partial}
