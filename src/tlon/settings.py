"""An agent's settings as tlon-app edits them: `GET/PUT /agents/<name>/settings`.

Only these keys of agent.toml: `title`, `description`, `private`, `ideas` and `[look]` (any agent),
and for Tau agents `[models] tau`, `thinking`, `context`, `workspace_prompt`, and `[subagents]`
`enabled` and `max_depth`. A save rewrites just those lines (comments, jobs and order stay as
written, as `jobs.rewrite` does for a job), checks that the result loads, and commits only
agent.toml the way context-file saves are committed (`context.save`). Nothing else is written:
never a context file, never CLAUDE.md. See docs/reference/api.md for the JSON.
"""

import copy
import difflib
import os
import threading
import tomllib
from collections import OrderedDict
from pathlib import Path

from tlon import AgentError, harnesses, jobs, look, manifest, paths, subagents
from tlon.context import (
    TRAILER,
    WRITING,
    Conflict,
    Deadline,
    Invalid,
    _behind_symlink,
    _blob,
    _by,
    _commit_tree,
    _dirty,
    _hash,
    _land,
    _log,
    _out,
    _push,
    _push_flag,
    _ready,
    _run,
    _toplevel,
    _uncommitted,
    _write,
)

FIELDS = ("title", "description", "model", "thinking", "context", "workspace_prompt", "subagents",
          "subagents_depth", "look", "private", "ideas")  # in `changes` order
# Fields kept in a table of agent.toml: field -> (table, key).
TABLED = {"model": ("models", "tau"), "subagents": ("subagents", "enabled"),
          "subagents_depth": ("subagents", "max_depth")}
BODY = {"base", "dry_run", "push", *FIELDS}
TABLES = {"look", *(table for table, _ in TABLED.values())}  # gone from agent.toml once empty
# Saved for agents not on Tau too
ANY_HARNESS = {"title", "description", "look", "private", "ideas"}
SEEN_LIMIT = 64  # agent.toml texts kept by hash, to tell what changed since a `base`

_SEEN: OrderedDict[str, str] = OrderedDict()
_SEEN_LOCK = threading.Lock()


def _remember(text: str) -> str:
    """Keep a text this API showed (or wrote), by its hash; returns the hash."""
    digest = _hash(text.encode("utf-8"))
    with _SEEN_LOCK:
        _SEEN[digest] = text
        _SEEN.move_to_end(digest)
        while len(_SEEN) > SEEN_LIMIT:
            _SEEN.popitem(last=False)
    return digest


# Reading


def _values(data: dict) -> dict:
    """The editable fields as agent.toml (parsed) says, with their defaults."""
    models = data.get("models")
    subagents = data.get("subagents")
    subagents = subagents if isinstance(subagents, dict) else {}
    return {"title": data.get("title"),
            "description": data.get("description", ""),
            "model": models.get("tau") if isinstance(models, dict) else None,
            "thinking": data.get("thinking"),
            "context": data.get("context", []),
            "workspace_prompt": data.get("workspace_prompt", True),
            "subagents": subagents.get("enabled"),
            "subagents_depth": subagents.get("max_depth"),
            "look": data.get("look") or None,
            "private": data.get("private", False),
            "ideas": data.get("ideas", True)}


def _shown(folder: Path) -> str:
    home = str(Path.home())
    text = str(folder)
    if text == home or text.startswith(home.rstrip("/") + "/"):
        return "~" + text[len(home.rstrip("/")):]
    return text


def _under(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _file(root: Path, entry: str) -> str:
    """A context entry as an absolute, normalized path (not following links)."""
    file = Path(entry).expanduser()
    return os.path.normpath(file if file.is_absolute() else root / file)


def _linked(root: Path, lexical: str) -> bool:
    """Some part of the path is a symlink: below the agent's folder when it's in it, else
    the file itself."""
    if not _under(str(root), lexical):
        return os.path.islink(lexical)
    part = root
    for name in Path(os.path.relpath(lexical, root)).parts:
        part = part / name
        if part.is_symlink():
            return True
    return False


def _context_file(root: Path, entry) -> dict:
    """`link`: some part of the path is a symlink. `shared`: the real file is outside the
    agent's real folder."""
    if not isinstance(entry, str):
        return {"path": str(entry), "link": False, "shared": False}
    lexical = _file(root, entry)
    shared = not _under(os.path.realpath(root), os.path.realpath(lexical))
    return {"path": entry, "link": _linked(root, lexical), "shared": shared}


def _skills(root: Path, value) -> dict | None:
    if not isinstance(value, str):
        return None
    folder = Path(value).expanduser()
    folder = folder if folder.is_absolute() else root / folder
    try:
        count = sum(1 for f in folder.iterdir() if (f / "SKILL.md").is_file())
    except OSError:
        count = 0
    return {"path": value, "count": count}


def read(name: str, folder: Path) -> dict:
    """GET /agents/<name>/settings."""
    root = folder.expanduser().resolve()
    try:
        data_bytes: bytes | None = (root / "agent.toml").read_bytes()
    except OSError:
        data_bytes = None
    text = "" if data_bytes is None else data_bytes.decode("utf-8", "replace")
    error = None
    if data_bytes is None:
        data, error = {}, f"no agent.toml in {root}"
    else:
        _remember(text)
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            data, error = {}, f"agent.toml: {exc}"
    if error is None:
        try:
            manifest.load(root)
        except AgentError as exc:
            error = str(exc)
    if error is None and (root / "agent.toml").is_symlink():
        error = "agent.toml is a symlink; edit the file it points to by hand"
    harness = data.get("harness", "tau")
    values = _values(data)
    context = values["context"] if isinstance(values["context"], list) else []
    prompt = harnesses.WORKSPACE_PROMPT
    result = {
        "hash": None if data_bytes is None else _hash(data_bytes), "name": name,
        "harness": harness if isinstance(harness, str) else str(harness),
        "editable": error is None and harness == "tau",
        "title": _title(values["title"], name),
        "description": values["description"] if isinstance(values["description"], str)
        else "",
        "model": values["model"] if isinstance(values["model"], str) else None,
        "thinking": values["thinking"] if isinstance(values["thinking"], str) else None,
        "context": context,
        "context_files": [_context_file(root, c) for c in context],
        "skills": _skills(root, data.get("skills")),
        "workspace_prompt": values["workspace_prompt"] is not False,
        "subagents": values["subagents"] if isinstance(values["subagents"], bool) else None,
        "subagents_depth": values["subagents_depth"]
        if isinstance(values["subagents_depth"], int) else None,
        "subagents_default": subagents.default_enabled(),
        "look": _look(values["look"]),
        "private": values["private"] is True,
        "ideas": values["ideas"] is not False,
        "workspace_prompt_text": prompt.read_text(encoding="utf-8") if prompt.is_file()
        else None,
        "folder": _shown(root), "in_home": paths.in_home(root),
        "git": _toplevel(root) is not None, "toml": text,
    }
    if error is not None:
        result["error"] = error
    return result


def _title(value, name: str) -> str:
    """The title apps show: agent.toml's, else the name."""
    return value.strip() if isinstance(value, str) and value.strip() else name


def _look(value) -> dict | None:
    """The saved look (the parts agent.toml has); None if there's none, or it isn't one."""
    try:
        return look.check(value) if value else None
    except AgentError:
        return None


def _with_shape(sent: dict | None, saved) -> dict | None:
    """The look to save: as sent, but one without a `shape` (from an older app, which doesn't
    know it) keeps the saved one."""
    shape = (_look(saved) or {}).get("shape")
    return {**sent, "shape": shape} if sent and shape and "shape" not in sent else sent


# Rewriting agent.toml


def _region(lines: list[str], start: int) -> tuple[dict[str, tuple[int, int]], int, int]:
    """The key/value pairs of the table whose header is `lines[start]` (or of the top level,
    for start -1): `{key: (first line, last line)}`, the last pair's last line (or the
    header) and the line the next table starts at."""
    found: dict[str, tuple[int, int]] = {}
    last = start
    i = start + 1
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if stripped.startswith("["):
            break
        end = jobs._value_end(lines, i)
        key = stripped.split("=", 1)[0].strip().strip("\"'")
        found[key] = (i, end)
        last = end
        i = end + 1
    return found, last, i


def _literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(jobs.toml_string(v) for v in value) + "]"
    return jobs.toml_string(value)


FIELD_OF_KEY = {"title": "title", "description": "description", "context": "context",
                "tau": "model",
                "thinking": "thinking",
                "workspace_prompt": "workspace_prompt", "enabled": "subagents",
                "max_depth": "subagents_depth", "private": "private",
                "ideas": "ideas",
                **dict.fromkeys(look.KEYS, "look")}


class Unsafe(AgentError):
    """agent.toml is written in a way tlon can't edit without losing something."""

    def __init__(self, field: str | None, message: str):
        super().__init__(message)
        self.field = field


def _comments(text: str) -> list[int]:
    """Where comments start in TOML text (outside strings)."""
    found, i, quote = [], 0, None
    while i < len(text):
        if quote:
            if quote[0] == '"' and text[i] == "\\":
                i += 2
                continue
            if text.startswith(quote, i):
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        for mark in ('"""', "'''", '"', "'"):
            if text.startswith(mark, i):
                quote = mark
                i += len(mark)
                break
        else:
            if text[i] == "#":
                found.append(i)
                end = text.find("\n", i)
                i = len(text) if end < 0 else end
            else:
                i += 1
    return found


def _replace(lines: list[str], first: int, end: int, key: str, line: str) -> None:
    """Put `line` in place of the pair on lines first..end, keeping a comment at its end
    (on its last line). A comment inside a value that spans lines can't be kept: Unsafe."""
    text = "\n".join(lines[first:end + 1])
    last_start = len(text) - len(lines[end])
    comments = _comments(text)
    if any(at < last_start for at in comments):
        raise Unsafe(FIELD_OF_KEY.get(key), f"`{key}` in agent.toml has comments inside it, "
                     "which saving would drop; edit agent.toml by hand")
    if comments:
        at = comments[0] - last_start
        tail = lines[end]
        line += tail[len(tail[:at].rstrip()):]
    lines[first:end + 1] = [line]


def _set_top(lines: list[str], key: str, value, after: tuple[str, ...]) -> None:
    """Set a top-level key; a new one goes after the first of `after` that's there, else
    after the last top-level pair."""
    found, last, _ = _region(lines, -1)
    line = f"{key} = {_literal(value)}"
    if key in found:
        _replace(lines, *found[key], key, line)
        return
    anchor = next((found[k][1] for k in after if k in found), last)
    lines.insert(anchor + 1, line)


def _drop_top(lines: list[str], key: str) -> None:
    found, _, _ = _region(lines, -1)
    if key in found:
        first, end = found[key]
        del lines[first:end + 1]


def _table_header(lines: list[str], table: str) -> int | None:
    return next((i for i, line in enumerate(lines) if jobs._header(line) == table), None)


def _set_look(lines: list[str], parts: dict[str, str] | None) -> None:
    """Make `[look]` hold just these parts; the ones it keeps first, so the table and its
    comments stay where they are."""
    parts = parts or {}
    for part in sorted(look.KEYS, key=lambda part: part not in parts):
        _set_tabled(lines, "look", "look", part, parts.get(part))


def _set_tabled(lines: list[str], field: str, table: str, key: str, value) -> None:
    """Set (or, with None, drop) a key of a table such as `[models]`; an emptied table
    goes, unless it keeps comments."""
    header = _table_header(lines, table)
    if header is None:
        top, last, nxt = _region(lines, -1)
        if any(k == table or k.startswith(f"{table}.") for k in top):
            raise Unsafe(field, f"agent.toml sets `{table}` on one line; edit agent.toml by "
                                "hand")
        if value is None:
            return
        if nxt < len(lines):  # before the first table, and the comments just above it
            at = nxt
            while at > 0 and lines[at - 1].strip().startswith("#"):
                at -= 1
            block = [f"[{table}]", f"{key} = {_literal(value)}", ""]
            if at > 0 and lines[at - 1].strip():
                block.insert(0, "")
            lines[at:at] = block
        else:
            lines[last + 1:last + 1] = ["", f"[{table}]", f"{key} = {_literal(value)}"]
        return
    found, last, nxt = _region(lines, header)
    if value is not None:
        line = f"{key} = {_literal(value)}"
        if key in found:
            _replace(lines, *found[key], key, line)
        else:
            lines.insert(last + 1, line)
        return
    if key not in found:
        return
    first, end = found[key]
    del lines[first:end + 1]
    found, _, nxt = _region(lines, header)
    end = nxt  # comments just above the next table belong to it
    while end > header + 1 and lines[end - 1].strip().startswith("#"):
        end -= 1
    if found or any(lines[i].strip() for i in range(header + 1, end)):
        return  # other models, or comments: keep the table
    del lines[header:end]  # the header and the blank lines after it
    if 0 < header < len(lines) and not lines[header - 1].strip() and not lines[header].strip():
        del lines[header]  # one blank line between what was around it
    elif header == len(lines) and header > 0 and not lines[header - 1].strip():
        del lines[header - 1]
        lines.append("")


def rewrite(text: str, changes: dict) -> str:
    """agent.toml with these fields changed, all else as written. Checked by parsing the
    result: if anything else would change, it raises rather than write a surprise."""
    lines, eol = jobs.split_lines(text)
    if "title" in changes:  # none: the name
        if changes["title"]:
            _set_top(lines, "title", changes["title"], ("name",))
        else:
            _drop_top(lines, "title")
    if "description" in changes:
        _set_top(lines, "description", changes["description"], ("name",))
    if "context" in changes:
        _set_top(lines, "context", changes["context"], ("harness", "description", "name"))
    if "thinking" in changes:  # none: Tau's remembered default
        if changes["thinking"]:
            _set_top(lines, "thinking", changes["thinking"],
                     ("context", "harness", "description", "name"))
        else:
            _drop_top(lines, "thinking")
    for key in ("workspace_prompt", "ideas"):  # on unless it says false
        if key in changes:
            if changes[key]:
                _drop_top(lines, key)
            else:
                _set_top(lines, key, False, ())
    if "private" in changes:
        if changes["private"]:
            _set_top(lines, "private", True, ("description", "title", "name"))
        else:
            _drop_top(lines, "private")
    for field in TABLED:
        if field in changes:
            _set_tabled(lines, field, *TABLED[field], changes[field])
    if "look" in changes:
        _set_look(lines, changes["look"])
    new = eol.join(lines)
    expected = copy.deepcopy(tomllib.loads(text))
    if "title" in changes:
        if changes["title"]:
            expected["title"] = changes["title"]
        else:
            expected.pop("title", None)
    for key in ("description", "context"):
        if key in changes:
            expected[key] = changes[key]
    if "thinking" in changes:
        if changes["thinking"]:
            expected["thinking"] = changes["thinking"]
        else:
            expected.pop("thinking", None)
    for key in ("workspace_prompt", "ideas"):
        if key in changes:
            if changes[key]:
                expected.pop(key, None)
            else:
                expected[key] = False
    if "private" in changes:
        if changes["private"]:
            expected["private"] = True
        else:
            expected.pop("private", None)
    for field, (table, key) in TABLED.items():
        if field in changes:
            found = expected.setdefault(table, {})
            if changes[field] is None:
                found.pop(key, None)
            else:
                found[key] = changes[field]
    if "look" in changes:
        expected["look"] = changes["look"] or {}
    try:
        after = tomllib.loads(new)
    except tomllib.TOMLDecodeError:
        after = None
    for data in (expected, after or {}):
        for table in TABLES:
            if data.get(table) == {}:
                del data[table]
    if after != expected:
        raise AgentError("couldn't edit agent.toml safely; edit it by hand")
    return new


# Saving


def _bad(message: str) -> Invalid:
    return Invalid(message, reason="bad_args")


def _invalid(field: str | None, message: str, path: str | None = None) -> Invalid:
    """400 `invalid`; `path` names the context entry it's about, as agent.toml lists it."""
    return Invalid(message, reason="invalid", field=field, **({"path": path} if path else {}))


def _body(body: dict) -> tuple[str, dict, bool, bool]:
    """`base`, the fields sent (type-checked), `dry_run` and `push`."""
    unknown = sorted(set(body) - BODY)
    if unknown:
        raise _bad(f"unknown field `{unknown[0]}`; send base, title, description, model, "
                   "thinking, context, workspace_prompt, subagents, subagents_depth, "
                   "look, private, ideas, dry_run or push")
    base = body.get("base")
    if not isinstance(base, str) or not base:
        raise _bad("`base` must be the `hash` the settings were read with")
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise _bad("`dry_run` must be true or false")
    try:
        push = _push_flag(body)
    except Invalid as exc:
        raise _bad(str(exc)) from None
    sent = {k: body[k] for k in FIELDS if k in body}
    if "title" in sent and sent["title"] is not None and not isinstance(sent["title"], str):
        raise _bad("`title` must be a string, or null for the name")
    if "description" in sent and not isinstance(sent["description"], str):
        raise _bad("`description` must be a string")
    if "model" in sent and sent["model"] is not None and not isinstance(sent["model"], str):
        raise _bad("`model` must be a string, or null for Tau's default")
    if "thinking" in sent and sent["thinking"] is not None \
            and sent["thinking"] not in manifest.THINKING_LEVELS:
        raise _bad(f"`thinking` must be one of {', '.join(manifest.THINKING_LEVELS)}, or null "
                   "for Tau's default")
    if "context" in sent and (not isinstance(sent["context"], list)
                              or not all(isinstance(c, str) for c in sent["context"])):
        raise _bad("`context` must be a list of paths")
    if "workspace_prompt" in sent and not isinstance(sent["workspace_prompt"], bool):
        raise _bad("`workspace_prompt` must be true or false")
    if "ideas" in sent and not isinstance(sent["ideas"], bool):
        raise _bad("`ideas` must be true or false")
    if "private" in sent and not isinstance(sent["private"], bool):
        raise _bad("`private` must be true or false")
    if "subagents" in sent and sent["subagents"] is not None \
            and not isinstance(sent["subagents"], bool):
        raise _bad("`subagents` must be true, false, or null for the default")
    if sent.get("look") is not None and not isinstance(sent["look"], dict):
        raise _bad("`look` must be a table of parts, or null for the generated one")
    depth = sent.get("subagents_depth")
    if depth is not None and (isinstance(depth, bool) or not isinstance(depth, int)
                              or not subagents.MIN_DEPTH <= depth <= subagents.MAX_DEPTH):
        raise _bad(f"`subagents_depth` must be {subagents.MIN_DEPTH} to "
                   f"{subagents.MAX_DEPTH}, or null for the default")
    return base, sent, dry_run, push


def _check(root: Path, sent: dict, current: dict) -> None:
    """The checks agent.toml's loading doesn't make, or makes with a less useful message."""
    if sent.get("title"):
        try:
            manifest.check_title(sent["title"])
        except AgentError as exc:
            raise _invalid("title", str(exc)) from None
    if sent.get("look"):
        try:
            look.check(sent["look"])
        except AgentError as exc:
            raise _invalid("look", str(exc)) from None
    model = sent.get("model")
    if "model" in sent and model is not None:
        if not model.strip():
            raise _invalid("model", "the model can't be empty; pick one, or Tau's default")
        if model != model.strip() or any(c.isspace() for c in model):
            raise _invalid("model", "a model is `provider/id`, without spaces")
    if "context" in sent:
        listed = current["context"] if isinstance(current["context"], list) else []
        seen = set()
        real_root = os.path.realpath(root)
        for entry in sent["context"]:
            if not entry.strip() or "\x00" in entry:
                raise _invalid("context", "a context file can't be an empty path", entry or None)
            lexical = _file(root, entry)
            if lexical in seen:
                raise _invalid("context", f"{entry} is listed twice", entry)
            seen.add(lexical)
            # In the folder for real, or a link in it (the shared USER.md), or already listed.
            inside = _under(real_root, os.path.realpath(lexical))
            link = os.path.islink(lexical) \
                and _under(real_root, os.path.realpath(os.path.dirname(lexical)))
            if not (inside or link or entry in listed):
                raise _invalid("context", f"{entry} is outside the agent's folder; link it "
                                          "into the folder instead", entry)
            if not os.path.isfile(lexical):
                raise _invalid("context", f"{entry} doesn't exist", entry)


def _field_of(message: str, changed: list[str]) -> str | None:
    """Which field a loading error is about, if one of those that changed."""
    for field, marks in (("title", ("`title`",)), ("context", ("`context`", "context files")),
                         ("model", ("`models`",)), ("description", ("`description`",)),
                         ("thinking", ("`thinking`",)),
                         ("workspace_prompt", ("`workspace_prompt`",)),
                         ("subagents", ("`subagents.enabled`", "`subagents`")),
                         ("subagents_depth", ("`subagents.max_depth`",)),
                         ("look", ("`look`", "`look.")), ("private", ("`private`",)),
                         ("ideas", ("`ideas`",))):
        if any(mark in message for mark in marks):
            return field if field in changed else None
    return None


def _blob_mode(repo: Path, rel: str) -> str | None:
    """The file's mode in HEAD (120000 for a symlink), if it's there."""
    head = _out(repo, "rev-parse", "--verify", "-q", "HEAD")
    found = _blob(repo, head.strip(), rel) if head else None
    return found[1] if found else None


def _base_values(root: Path, base: str) -> dict | None:
    """The fields as they were in the agent.toml with this hash: from the texts this API
    showed, else from git's recent versions of the file. None if it's not known."""
    with _SEEN_LOCK:
        text = _SEEN.get(base)
    if text is None:
        repo = _toplevel(root)
        if repo is not None:
            rel = (root / "agent.toml").relative_to(repo).as_posix()
            shas = (_out(repo, "log", "-n", "50", "--format=%H", "--", rel) or "").split()
            for sha in shas:
                blob = _blob(repo, sha, rel)
                if blob and _hash(blob[0]) == base:
                    text = blob[0].decode("utf-8", "replace")
                    break
    if text is None:
        return None
    try:
        return _values(tomllib.loads(text))
    except tomllib.TOMLDecodeError:
        return None


def _theirs(root: Path, current: bytes) -> dict | None:
    """The commit that made agent.toml what it is now; None if that change isn't committed
    (or there's no git)."""
    repo = _toplevel(root)
    if repo is None:
        return None
    rel = (root / "agent.toml").relative_to(repo).as_posix()
    head = _out(repo, "rev-parse", "--verify", "-q", "HEAD")
    blob = _blob(repo, head.strip(), rel) if head else None
    if blob is None or blob[0] != current:
        return None
    found = _log(repo, "-n1", specs=[rel], stats=False)
    if not found:
        return None
    commit = found[0]
    return {"short": commit["short"], "subject": commit["subject"], "by": _by(commit),
            "when": commit["date"]}


def save(name: str, folder: Path, body: dict) -> dict:
    """PUT /agents/<name>/settings: a dry run (`{toml, diff, changes}`) or a save
    (`{hash, sha, short, committed, changes, pushed, push_error}`)."""
    root = folder.expanduser().resolve()
    file = root / "agent.toml"
    base, sent, dry_run, push = _body(body)
    deadline = Deadline()
    with WRITING, jobs._locked("edit"):
        try:
            data_bytes = file.read_bytes()
        except FileNotFoundError:
            raise _invalid(None, f"there's no agent.toml in {root}") from None
        now = _hash(data_bytes)
        try:
            text = data_bytes.decode("utf-8")
            data = tomllib.loads(text)
        except UnicodeDecodeError:
            raise _invalid(None, "agent.toml isn't UTF-8 text; fix it by hand") from None
        except tomllib.TOMLDecodeError as exc:
            raise _invalid(None, f"agent.toml doesn't parse ({exc}); fix it by hand") from None
        _remember(text)
        if data.get("harness", "tau") != "tau" and set(sent) - ANY_HARNESS:
            raise Invalid(f"{name} runs on {data.get('harness')}; settings here other than "
                          "title, description, look and private are for Tau agents. Edit "
                          "agent.toml",
                          reason="not_tau")
        current = _values(data)
        if "title" in sent:  # blank, or the name itself: no title line (the default)
            wanted = (sent["title"] or "").strip()
            sent = {**sent, "title": None if wanted in ("", data.get("name")) else wanted}
        if "look" in sent:  # {}: no look of its own, as null
            sent = {**sent, "look": _with_shape(sent["look"], current["look"]) or None}
        if now != base:
            was = _base_values(root, base)
            overlap = was is None or any(was[k] != current[k] for k in sent)
            raise Conflict(f"{name}'s agent.toml changed since you opened it",
                           reason="changed", hash=now, theirs=_theirs(root, data_bytes),
                           overlap=overlap)
        changes = {k: v for k, v in sent.items() if v != current[k]}
        changed = [k for k in FIELDS if k in changes]
        repo = _toplevel(root)
        rel = file.relative_to(repo).as_posix() if repo and file.is_relative_to(repo) \
            else None
        if file.is_symlink() or (rel and (_blob_mode(repo, rel) == "120000")):
            raise Conflict("agent.toml is a symlink; edit the file it points to by hand",
                           reason="symlink", files=["agent.toml"])
        _check(root, changes, current)
        try:
            new = rewrite(text, changes) if changes else text
        except Unsafe as exc:
            raise _invalid(exc.field, str(exc)) from None
        except AgentError as exc:
            raise _invalid(changed[0] if changed else None, str(exc)) from None
        try:
            manifest.load(root, text=new)
        except AgentError as exc:
            raise _invalid(_field_of(str(exc), changed), str(exc)) from None
        if dry_run:
            diff = "".join(difflib.unified_diff(text.splitlines(True), new.splitlines(True),
                                                "a/agent.toml", "b/agent.toml"))
            return {"toml": new, "diff": diff, "changes": changed}
        data = new.encode("utf-8")
        done = {"hash": _remember(new), "sha": None, "short": None, "committed": False,
                "changes": changed, "pushed": False, "push_error": None}
        if not changed:
            return done
        if rel is None or _run(repo, "check-ignore", "-q", "--", rel).returncode == 0 \
                or _run(repo, "ls-files", "--error-unmatch", "--", rel).returncode != 0:
            _write(file, data)  # not in git (or git doesn't track it): nothing to commit
            return done
        landed = _landed(repo, rel, file, data_bytes, data,
                         f"{name}: settings: {', '.join(changed)}", deadline)
        if landed is None:
            return done
        commit, short = landed
    pushed, error = _push(repo) if push else (False, None)
    return {**done, "sha": commit, "short": short, "committed": True, "pushed": pushed,
            "push_error": error}


def _landed(repo: Path, rel: str, file: Path, before: bytes, after: bytes, message: str,
            deadline: Deadline) -> tuple[str, str] | None:
    """Commit agent.toml as `after`, and only it; its commit and short name (None if git had
    it so already). Hold `WRITING` and the "edit" lock."""
    head = _ready(repo)
    if _dirty(repo, rel):
        raise _uncommitted("agent.toml")
    if _behind_symlink(repo, rel):
        raise Conflict("agent.toml is behind a symlink; can't save it here",
                       reason="symlink", files=["agent.toml"])
    mode = (_blob(repo, head, rel) or (b"", "100644"))[1]
    writes = {rel: (after, mode)}
    commit = _commit_tree(repo, head, writes, [message, TRAILER])
    if commit is None:
        return None

    def still() -> None:
        if file.read_bytes() != before or _dirty(repo, rel):
            raise _uncommitted("agent.toml")

    _land(repo, head, commit, writes, deadline, still)
    return commit, (_out(repo, "rev-parse", "--short", commit) or commit[:7]).strip()


def edit(name: str, folder: Path, change, message: str, push: bool = False) -> dict:
    """Rewrite agent.toml as `change(text)` gives it and commit only that, under the rules a
    settings save follows: `{committed, sha, short, pushed, push_error}`. For edits that are
    about their own lines, so what else changed meanwhile doesn't matter."""
    root = folder.expanduser().resolve()
    file = root / "agent.toml"
    done = {"committed": False, "sha": None, "short": None, "pushed": False, "push_error": None}
    deadline = Deadline()
    with WRITING, jobs._locked("edit"):
        before = file.read_bytes()
        repo = _toplevel(root)
        rel = file.relative_to(repo).as_posix() if repo and file.is_relative_to(repo) else None
        if file.is_symlink() or (rel and _blob_mode(repo, rel) == "120000"):
            raise Conflict("agent.toml is a symlink; edit the file it points to by hand",
                           reason="symlink", files=["agent.toml"])
        try:
            new = change(before.decode("utf-8"))
            manifest.load(root, text=new)
        except (AgentError, ValueError) as exc:
            raise _invalid(None, str(exc)) from None
        after = new.encode("utf-8")
        _remember(new)
        if rel is None or _run(repo, "check-ignore", "-q", "--", rel).returncode == 0 \
                or _run(repo, "ls-files", "--error-unmatch", "--", rel).returncode != 0:
            _write(file, after)  # not in git (or git doesn't track it): nothing to commit
            return done
        landed = _landed(repo, rel, file, before, after, message, deadline)
        if landed is None:
            return done
    pushed, error = _push(repo) if push else (False, None)
    return {"committed": True, "sha": landed[0], "short": landed[1], "pushed": pushed,
            "push_error": error}
