"""Files a conversation changed: each file as a turn, or the whole chat, left it.

The session keeps every `write` and `edit` call the agent made. To get a file's states, tlon
starts from the file on disk and walks those calls backwards, undoing each edit (its new text
back to its old text, found exactly once; else the harness's saved patch, by line number).
A write's content is the state after it; the state before it is known only from an earlier
write and the edits after that one, applied forwards. Where the two directions meet and
disagree, the file changed outside the chat (`exact: false`): a change across that point is
shown as the agent's own saved diffs instead. See docs/reference/api.md for the JSON.
"""

import difflib
import os
import posixpath
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import attachments, context, threads

MAX_READ = context.MAX_TEXT  # bytes of a file tlon reads to reconstruct it
DIFF_LINES = context.DIFF_LINES
COMMIT_GRACE = timedelta(minutes=2)  # a turn's commit may land just after its last step
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BOM = "﻿"


class Unknown:
    """A state tlon can't know (before a rewrite, or past a change made outside the chat)."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = Unknown()
# A state is a file's text, None when the file doesn't exist, or UNKNOWN.


class Refused(Exception):
    """An answer other than 200: `code`, and `reason` for the error JSON."""

    def __init__(self, code: int, reason: str, message: str):
        super().__init__(message)
        self.code, self.reason = code, reason


# Paths


def norm(path: str) -> str:
    """A tool's path as one key: `./a/../b.md` is `b.md`."""
    if not path:
        return path
    if os.path.isabs(path):
        return os.path.normpath(path)
    return posixpath.normpath(path.replace(os.sep, "/"))


def shown(path: str) -> str:
    """A path as an error message may name it: never an absolute one."""
    return "that file" if os.path.isabs(path) else repr(path)


def kind_of(path: str) -> str:
    return "image" if posixpath.splitext(path)[1].lower() in threads.IMAGE_TYPES else "text"


# Calls


@dataclass
class Call:
    """One successful write or edit, with its whole arguments and its result's details."""

    call_id: str
    name: str
    kind: str  # write | edit
    turn: int
    args: dict
    details: dict

    @property
    def content(self) -> str | None:
        value = self.args.get("content")
        return value if isinstance(value, str) else None

    @property
    def pairs(self) -> list[tuple[str, str]]:
        return threads._edits(self.name, self.args)


@dataclass
class File:
    """One file the conversation wrote or edited: its calls, and its states around them."""

    path: str
    calls: list[Call] = field(default_factory=list)
    read_before: bool = False  # read successfully before its first write or edit
    kind: str = "text"  # text | image | binary
    disk: object = UNKNOWN  # its text now; None if it's gone; UNKNOWN if not read
    too_large: bool = False
    pre: list = field(default_factory=list)  # state before each call
    post: list = field(default_factory=list)  # state after each call
    broken: list = field(default_factory=list)  # changed outside between call i and the next
    created: bool = False  # the first call made it

    def turn_calls(self, turn: int) -> list[int]:
        return [i for i, c in enumerate(self.calls) if c.turn == turn]


def collect(turns: list[dict], messages: list[dict]) -> dict[str, File]:
    """The files the conversation wrote or edited, by normalized path, with their successful
    write and edit calls in order (whole arguments from `messages`, not the cut ones in
    `turns`)."""
    args, details = {}, {}
    for m in messages:
        if m["role"] == "assistant":
            for part in m["parts"]:
                if part["type"] == "tool" and part.get("call_id"):
                    args[part["call_id"]] = (part.get("name"), part.get("args") or {})
        elif m["role"] == "result" and m.get("call_id"):
            details[m["call_id"]] = m.get("details") or {}
    files: dict[str, File] = {}
    read: set[str] = set()
    for turn in turns:
        for item in turn["work"]:
            if item["type"] != "tool" or not item.get("path") or item["status"] != "ok":
                continue
            path = norm(item["path"])
            if item["kind"] == "read":
                read.add(path)
            if item["kind"] not in ("write", "edit") or item.get("call_id") not in args:
                continue
            name, full = args[item["call_id"]]
            file = files.get(path)
            if file is None:
                file = files[path] = File(path, read_before=path in read)
            file.calls.append(Call(item["call_id"], name or item["kind"], item["kind"],
                                   turn["index"], full, details.get(item["call_id"], {})))
    return files


# Reading the file now


def readable(root: Path, context_files):
    """Which paths tlon reads: files in the agent's folder (not through a link out of it, not
    in .git), and its context files wherever they really are (the shared USER.md)."""
    real_root = root.resolve()

    def allowed(path: str) -> bool:
        if context_files is not None and path in context_files:
            return True
        if os.path.isabs(path) or path == ".." or path.startswith("../"):
            return False
        return attachments.within(real_root, (root / path).resolve())

    return allowed


def read_disk(file: File, root: Path | None, allowed) -> None:
    """Read the file as it is now, unless it's outside what `allowed` lets tlon read."""
    file.kind = kind_of(file.path)
    if file.kind == "image" or root is None or not allowed(file.path):
        return
    target = Path(file.path) if os.path.isabs(file.path) else root / file.path
    try:
        size = target.stat().st_size
        if not target.is_file():
            file.disk = None
            return
        if size > MAX_READ:
            file.too_large = True
            return
        data = target.read_bytes()
    except FileNotFoundError:
        file.disk = None
        return
    except OSError:
        return
    if b"\0" in data[:8000]:
        file.kind = "binary"
        return
    try:
        file.disk = data.decode("utf-8")
    except UnicodeDecodeError:
        file.kind = "binary"


# Edits, forwards and backwards (as Tau applies them: LF, BOM kept, all at once)


def _split(text: str) -> tuple[str, str, str]:
    bom = BOM if text.startswith(BOM) else ""
    body = text[len(bom):]
    crlf, lf = body.find("\r\n"), body.find("\n")
    ending = "\r\n" if crlf != -1 and lf != -1 and crlf < lf else "\n"
    return bom, ending, body.replace("\r\n", "\n").replace("\r", "\n")


def _join(bom: str, ending: str, text: str) -> str:
    return bom + (text.replace("\n", "\r\n") if ending == "\r\n" else text)


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _swap(text: str, pairs: list[tuple[str, str]]) -> str | None:
    """Each `find` replaced by its `put`, all at once; None unless every `find` is non-empty,
    occurs exactly once, and none overlap."""
    spans = []
    for find, put in pairs:
        if not find:
            return None
        start = text.find(find)
        if start == -1 or text.find(find, start + len(find)) != -1:
            return None
        spans.append((start, start + len(find), put))
    spans.sort()
    if any(a[1] > b[0] for a, b in zip(spans, spans[1:], strict=False)):
        return None
    for start, end, put in reversed(spans):
        text = text[:start] + put + text[end:]
    return text


def _saved_hunks(details: dict) -> list[tuple[int, int, list[str]]] | None:
    """The hunks of the diff the harness saved with an edit: (new start, new count, lines)."""
    patch = details.get("patch")
    lines: list[str] = []
    if isinstance(patch, str) and patch.strip():
        lines = threads._hunks(patch.splitlines())
    elif isinstance(details.get("structuredPatch"), list):
        lines = threads.saved_diff(details)[0].splitlines() if threads.saved_diff(details) else []
    hunks, current = [], None
    for line in lines:
        match = HUNK.match(line)
        if match:
            start = int(match.group(3))
            count = int(match.group(4)) if match.group(4) is not None else 1
            current = (start, count, [])
            hunks.append(current)
        elif current is not None and line[:1] in (" ", "-", "+"):
            current[2].append(line)
    return hunks or None


def _unpatch(text: str, details: dict) -> str | None:
    """The text before an edit, from the hunks the harness saved, checked line by line."""
    hunks = _saved_hunks(details)
    if not hunks:
        return None
    lines = text.split("\n")
    for start, count, body in reversed(hunks):
        new = [line[1:] for line in body if line[0] in " +"]
        old = [line[1:] for line in body if line[0] in " -"]
        if len(new) != count:
            return None
        at = start - 1 if count else start
        if lines[at:at + count] != new:
            return None
        lines[at:at + count] = old
    return "\n".join(lines)


def undo_edit(text: str, call: Call) -> str | None:
    """The file before an edit, from the file after it; None if tlon can't tell."""
    bom, ending, body = _split(text)
    found = None
    if not call.args.get("replace_all"):
        found = _swap(body, [(_lf(new), _lf(old)) for old, new in call.pairs])
    if found is None:
        found = _unpatch(body, call.details)
    return None if found is None else _join(bom, ending, found)


def redo_edit(text: str, call: Call) -> str | None:
    """The file after an edit, from the file before it; None if it doesn't apply."""
    bom, ending, body = _split(text)
    pairs = [(_lf(old), _lf(new)) for old, new in call.pairs]
    if call.args.get("replace_all"):
        if len(pairs) != 1 or not pairs[0][0] or pairs[0][0] not in body:
            return None
        found = body.replace(*pairs[0])
    else:
        found = _swap(body, pairs)
    return None if found is None else _join(bom, ending, found)


# Reconstruction


def reconstruct(file: File) -> None:
    """Fill in `pre`, `post` and `broken`: backwards from the file now, then forwards from
    each write."""
    n = len(file.calls)
    pre, post, broken = [UNKNOWN] * n, [UNKNOWN] * n, [False] * n
    after = file.disk if file.kind == "text" else UNKNOWN
    for i in reversed(range(n)):
        call = file.calls[i]
        if call.kind == "write":
            post[i] = UNKNOWN if call.content is None else call.content
            if after is not UNKNOWN and after != post[i]:
                broken[i] = True
            pre[i] = UNKNOWN
        elif after is UNKNOWN or after is None:
            broken[i] = after is None
            pre[i] = UNKNOWN
        else:
            before = undo_edit(after, call)
            if before is None:
                broken[i] = True
            else:
                post[i] = after
            pre[i] = UNKNOWN if before is None else before
        after = pre[i]
    first = file.calls[0] if file.calls else None
    file.created = bool(first and first.kind == "write" and (
        first.details.get("type") == "create" or (
            first.details.get("type") != "update" and not file.read_before)))
    state = None if file.created else UNKNOWN
    for i, call in enumerate(file.calls):
        if i and broken[i - 1]:
            state = UNKNOWN
        if pre[i] is UNKNOWN:
            pre[i] = state
        elif state is not UNKNOWN and state != pre[i] and i:
            broken[i - 1] = True
        if post[i] is UNKNOWN and call.kind == "edit" and isinstance(pre[i], str):
            done = redo_edit(pre[i], call)
            post[i] = UNKNOWN if done is None else done
        state = post[i]
    file.pre, file.post, file.broken = pre, post, broken


def files_of(turns: list[dict], messages: list[dict], root: Path | None, allowed) -> dict:
    """Every file the conversation changed, reconstructed (each read once)."""
    files = collect(turns, messages)
    for file in files.values():
        read_disk(file, root, allowed)
        reconstruct(file)
    return files


# A scope: one turn, or the whole chat


def _lines(text: str | None) -> list[str]:
    return context._lines(text or "")


def unified(before: str | None, after: str | None) -> list[str]:
    return context._diff_lines(difflib.unified_diff(_lines(before), _lines(after), lineterm=""))


def counts(lines: list[str]) -> tuple[int, int]:
    body = [line for line in lines if not line.startswith("@@")]
    return sum(line.startswith("+") for line in body), sum(line.startswith("-") for line in body)


def _saved(call: Call, created: bool) -> tuple[list[str], int, int]:
    """One call's change as the harness saved it (or as its arguments say)."""
    if call.kind == "write":
        text = call.content or ""
        n = len(_lines(text))
        return ([f"@@ -0,0 +1,{n} @@", *("+" + line.rstrip("\n") for line in _lines(text))]
                if created else [], n, 0)
    saved = threads.saved_diff(call.details) or threads.diff(call.name, call.args)
    lines = saved[0].splitlines() if saved[0] else []
    added, removed = counts(lines)
    return lines, added, removed


def scope(file: File, turn: int | None) -> dict | None:
    """The file's change in one turn (`turn`), or in the whole chat (None): before, after,
    and the diff. None if that turn didn't write or edit it."""
    picked = file.turn_calls(turn) if turn is not None else list(range(len(file.calls)))
    if not picked:
        return None
    first, last = picked[0], picked[-1]
    before = file.pre[first]
    if turn is None:
        after, gaps = file.disk, range(first, len(file.calls))
        if file.kind != "text" or file.too_large:
            after = UNKNOWN
    else:
        after, gaps = file.post[last], range(first, last)
    broken = any(file.broken[g] for g in gaps)
    found = {"kind": file.kind, "edits": len(picked), "before": before, "after": after,
             "created": before is None, "rewritten": False, "exact": True,
             "diff": [], "added": 0, "removed": 0}
    if file.kind != "text":
        found.update(created=first == 0 and file.created, after=UNKNOWN)
        return found
    if after is UNKNOWN or broken or (before is UNKNOWN and not _rewrite_before(file, first)):
        lines, added, removed, rewritten = [], 0, 0, False
        for i in picked:
            made = i == 0 and file.created
            more, a, r = _saved(file.calls[i], made)
            lines += more
            added += a
            removed += r
            rewritten = rewritten or (file.calls[i].kind == "write" and not made)
        found.update(exact=False, diff=lines, added=added, removed=removed,
                     rewritten=rewritten, created=first == 0 and file.created)
        return found
    if before is UNKNOWN:
        found.update(rewritten=True, added=len(_lines(after)), removed=0)
        return found
    lines = unified(before, after)
    added, removed = counts(lines)
    found.update(diff=lines, added=added, removed=removed)
    return found


def _rewrite_before(file: File, first: int) -> bool:
    """The state before call `first` is unknown because a write's own before is: no change
    outside the chat is involved."""
    for i in range(first, -1, -1):
        if i < first and file.broken[i]:
            return False
        if file.calls[i].kind == "write":
            return True
    return False


# Turn files (the thread route)


def annotate(turns: list[dict], files: dict[str, File], context_files) -> None:
    """Add `context`, `added`, `removed` and `rewritten` to each turn's files."""
    for turn in turns:
        for entry in turn["files"]:
            file = files.get(norm(entry["path"]))
            found = scope(file, turn["index"]) if file else None
            entry["context"] = bool(context_files is not None and entry["path"] in context_files)
            if found is None or found["kind"] != "text":
                entry.update(added=None, removed=None, rewritten=False)
            else:
                entry.update(added=found["added"], removed=found["removed"],
                             rewritten=found["rewritten"])


# Commits made during a turn


def _when(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def turn_commits(root: Path, paths: list[str], turn: dict) -> list[dict]:
    """Commits authored during the turn (from its start to 2 minutes after its end) that
    touched any of these files, oldest first."""
    start = _when(turn.get("started_at"))
    if start is None or not paths:
        return []
    end = (_when(turn.get("ended_at")) or datetime.now(UTC)) + COMMIT_GRACE
    by_repo: dict[Path, list[str]] = {}
    for path in paths:
        real = (Path(path) if os.path.isabs(path) else root / path).resolve()
        repo = context._toplevel(real.parent)
        if repo is not None and real.is_relative_to(repo):
            by_repo.setdefault(repo, []).append(real.relative_to(repo).as_posix())
    found = []
    for repo, specs in by_repo.items():
        try:
            log = context._log(repo, f"--since={start.isoformat()}", specs=specs, stats=False)
        except context.Refused:
            continue
        for commit in log:
            when = context._parse(commit["authored"])
            if when is not None and start <= when <= end:
                found.append((when, commit))
    found.sort(key=lambda pair: pair[0])
    seen, out = set(), []
    for _, commit in found:
        if commit["sha"] not in seen:
            seen.add(commit["sha"])
            out.append({"sha": commit["sha"], "short": commit["short"],
                        "subject": commit["subject"]})
    return out


# The routes' answers


def _cap(lines: list[str]) -> dict:
    return {"diff": lines[:DIFF_LINES], "diff_truncated": len(lines) > DIFF_LINES}


def check_path(path, root: Path, context_files) -> str:
    """A `path` argument as a key of `files_of`; Refused if it's missing or outside the
    agent's folder (context files may be outside: the shared USER.md)."""
    if not isinstance(path, str) or not path.strip():
        raise Refused(400, "bad_args", "pass the file's `path`")
    key = norm(threads.relative(path.strip(), root))
    if context_files is not None and key in context_files:
        return key
    if os.path.isabs(key) or key == ".." or key.startswith("../") \
            or not attachments.within(root.resolve(), (root / key).resolve()):
        raise Refused(403, "outside", f"{shown(key)} isn't in the agent's folder")
    return key


def _exists(file: File, root: Path) -> bool:
    if file.disk is not UNKNOWN:
        return file.disk is not None
    return (Path(file.path) if os.path.isabs(file.path) else root / file.path).is_file()


def file_change(files: dict, root: Path, context_files, path, scope_name, turn) -> dict:
    """GET /threads/<id>/files: one file's change in a turn (`scope_name` "turn") or in the
    whole chat ("chat")."""
    key = check_path(path, root, context_files)
    file = files.get(key)
    if file is None:
        raise Refused(404, "missing", f"this conversation didn't write or edit {shown(key)}")
    if not _exists(file, root):
        raise Refused(404, "missing", f"{shown(key)} doesn't exist anymore")
    found = scope(file, turn if scope_name == "turn" else None)
    if found is None:
        raise Refused(404, "missing", f"turn {turn} didn't write or edit {shown(key)}")
    after = found["after"]
    text = after if isinstance(after, str) and len(after.encode()) <= MAX_READ else None
    return {"path": key, "scope": scope_name, "turn": turn,
            "context": context_files is not None and key in context_files,
            "kind": found["kind"], "created": found["created"],
            "rewritten": found["rewritten"], "exact": found["exact"], "edits": found["edits"],
            "added": found["added"], "removed": found["removed"], **_cap(found["diff"]),
            "after_text": text}


def learned(files: dict, root: Path, context_files, turn: dict) -> dict:
    """GET /threads/<id>/turns/<n>/learned: the turn's changes to the agent's context files
    and skills, and the commit it made of them."""
    out = []
    for entry in turn["files"]:
        key = norm(entry["path"])
        if context_files is None or key not in context_files or key not in files:
            continue
        found = scope(files[key], turn["index"])
        if found is None:
            continue
        out.append({"path": key, "skill": context_files.skill(key),
                    "added": found["added"], "removed": found["removed"], **_cap(found["diff"]),
                    "exact": found["exact"], "created": found["created"],
                    "rewritten": found["rewritten"]})
    commits = turn_commits(root, [f["path"] for f in out], turn)
    return {"turn": turn["index"],
            "summary": context.title(commits[0]["subject"]) if commits else None,
            "files": out, "commits": commits}


def undo(agent, files: dict, root: Path, context_files, turn: dict, path, push) -> dict:
    """POST /threads/<id>/files/undo: take one turn's change out of one context file, in a
    new commit."""
    if not isinstance(push, bool):
        raise Refused(400, "bad_args", "`push` must be true or false")
    if not isinstance(path, str) or not path.strip():
        raise Refused(400, "bad_args", "pass the file's `path`")
    key = norm(threads.relative(path.strip(), root))
    if context_files is None or key not in context_files:
        raise Refused(403, "not_context",
                      f"{shown(key)} isn't one of the agent's context files or skills; only "
                      "those can be undone here")
    file = files.get(key)
    found = scope(file, turn["index"]) if file else None
    if found is None:
        raise Refused(404, "missing", f"turn {turn['index']} didn't write or edit {shown(key)}")
    if found["kind"] != "text":
        raise Refused(400, "bad_args", f"{shown(key)} isn't text")
    if not found["exact"]:
        raise Refused(409, "changed_outside",
                      f"{key} also changed outside this chat; undo it from Context and skills")
    if found["rewritten"] or not isinstance(found["after"], str):
        raise Refused(409, "rewritten", f"tlon doesn't know what {key} held before it was "
                                        "rewritten; undo it from Context and skills")
    label = key if not os.path.isabs(key) else os.path.basename(key)
    commits = turn_commits(root, [key], turn)
    if commits:
        label = context.title(commits[0]["subject"])
    message = f"{agent.name}: undo “{label}” from chat"
    target = Path(key) if os.path.isabs(key) else root / key
    named = os.path.basename(key) if os.path.isabs(key) else key  # errors never say where
    done = context.undo_change(agent, target, named, found["before"], found["after"], message,
                               push)
    return {**done, "path": key}
