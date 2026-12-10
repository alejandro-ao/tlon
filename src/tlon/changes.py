"""Files a conversation changed: each file as a turn, or the whole chat, left it.

The session keeps every `write` and `edit` call the agent made. tlon works out a file's states
around those calls from two directions:

- **Backwards** from the file on disk: each edit undone (its new text back to its old text,
  found exactly once; else the harness's saved patch, by line number). What came before a
  write can't be worked out backwards.
- **Forwards** from an anchor: a write's content; the file's absence when the conversation
  created it (the harness says so, or git shows it wasn't in the last commit before the
  turn); or, for a file the conversation first edited, git's copy at the last commit before
  that turn. Each edit is applied as Tau applies it.

A change is `exact` only when its two ends are confirmed: the state before it is an anchor
(a creation, a write) or agrees with one from the other direction, and the chain from there
to its end isn't broken. Else the diff comes from the best states tlon has (`basis`), or from
the agent's own saved diffs. What's left: two directions can agree by coincidence (an outside
change that an edit, applied forwards, happens to fit), and git's copy is only as recent as
the last commit.

Tau reads files with universal newlines, so any Tau edit leaves LF line endings: an edit of a
file with CR line endings is never `exact`. See docs/reference/api.md for the JSON.
"""

import difflib
import hashlib
import json
import math
import os
import posixpath
import re
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import attachments, context, threads

MAX_READ = context.MAX_TEXT  # bytes of a file tlon reads to reconstruct it
DIFF_LINES = context.DIFF_LINES
COMMIT_GRACE = timedelta(minutes=2)  # a turn's commit may land just after its last step
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
BOM = "﻿"
CACHE_SIZE = 256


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
    if os.path.isabs(path):
        return os.path.normpath(path)
    return posixpath.normpath(path.replace(os.sep, "/"))


def odd(path) -> bool:
    """A path tlon won't look at: not a string, empty, or with a NUL byte."""
    return not isinstance(path, str) or not path.strip() or "\x00" in path


def public(key: str) -> str:
    """A key as answers show it: relative to the agent's folder, else `~/…` (or just its
    name); never a bare absolute path."""
    return context.tilde(key) if os.path.isabs(key) else key


def display(key: str, context_files) -> str:
    """The short name a person knows the file by: its path in the agent's folder, else a
    context file's name (USER.md) or the file's name."""
    if not os.path.isabs(key):
        return key
    listed = context_files.loaded_file(key) if context_files is not None else None
    return os.path.basename(listed or key)


def shown(key: str) -> str:
    """A path as an error message may name it."""
    return repr(public(key))


def kind_of(path: str) -> str:
    return "image" if posixpath.splitext(path)[1].lower() in threads.IMAGE_TYPES else "text"


def key_of(path, root: Path, context_files) -> str | None:
    """One key per file, for a path a tool call or a request names (None if it's odd)."""
    if odd(path):
        return None
    path = path.strip()
    if context_files is not None:
        return context_files.key(path)
    if path == "~" or path.startswith("~/"):
        path = str(Path.home()) + path[1:]
    return norm(threads.relative(path, root))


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
    """One file the conversation wrote or edited: its calls, and its states around them,
    worked out lazily and kept (see `files_of`)."""

    path: str  # its key
    calls: list[Call] = field(default_factory=list)
    kind: str = "text"  # text | image | binary
    disk: object = UNKNOWN  # its text now; None if it's gone; UNKNOWN if not read
    too_large: bool = False
    exists: bool | None = None  # on disk now; None when tlon may not look
    baseline: object = None  # turn -> its state at the last commit before that turn (git)
    committed: object = None  # turn -> its state in the last commit the turn made (git)
    starts: dict = field(default_factory=dict)  # turn -> when it started
    ends: dict = field(default_factory=dict)  # turn -> when it ended
    known: list = field(default_factory=list)  # backwards: the state before call i is known
    broken: list = field(default_factory=list)  # backwards: call i's result changed after
    low: int = 0  # backwards states are worked out from this call on
    _back: dict = field(default_factory=dict)  # i -> the state before call i (some of them)
    _forward: dict = field(default_factory=dict)  # i -> (state before call i, its anchor)
    _git: dict = field(default_factory=dict)
    _commits: dict = field(default_factory=dict)
    counted: dict = field(default_factory=dict)  # turn -> its net (added, removed), quick
    lock: threading.RLock = field(default_factory=threading.RLock)

    def turn_calls(self, turn: int) -> list[int]:
        return [i for i, c in enumerate(self.calls) if c.turn == turn]

    def git(self, turn: int):
        """The file at the last commit before `turn` began: text, None (not in that commit),
        or UNKNOWN (no git, ignored, not text)."""
        with self.lock:
            if turn not in self._git:
                self._git[turn] = self.baseline(turn) if self.baseline else UNKNOWN
            return self._git[turn]

    def commit(self, turn: int):
        """The file as the turn's own last commit of it has it (UNKNOWN when it made none)."""
        with self.lock:
            if turn not in self._commits:
                self._commits[turn] = self.committed(turn) if self.committed else UNKNOWN
            return self._commits[turn]

    @property
    def created(self) -> bool:
        """The first call made the file: the harness says so, or git shows it wasn't there.
        (A write over a file Tau never read isn't a creation: Tau's write says neither.)"""
        first = self.calls[0] if self.calls else None
        return bool(first and first.kind == "write" and (
            first.details.get("type") == "create"
            or (first.details.get("type") != "update" and self.git(first.turn) is None)))

    @property
    def every(self) -> int:
        """States are kept every this many calls (fewer for big files), the rest worked out
        again from the nearest kept one: about 8 KB per call at most."""
        size = len(self.disk) if isinstance(self.disk, str) else 0
        return max(4, min(64, size // 8192))

    # Backwards, from the file now

    def back(self, low: int) -> None:
        """Work out the states backwards from the file now down to call `low` (it stops at a
        write, or at an edit it can't undo)."""
        with self.lock:
            n = len(self.calls)
            if len(self.known) != n:
                self.known, self.broken, self._back, self.low = [False] * n, [False] * n, {}, n
            if low >= self.low:
                return
            after = self.pre(self.low) if self.low < n else self.now()
            frontier = self.low
            for i in range(self.low - 1, low - 1, -1):
                if after is UNKNOWN and i < n - 1:
                    break  # nothing earlier can be worked out backwards
                call = self.calls[i]
                before = UNKNOWN
                if call.kind == "write":
                    self.broken[i] = after is not UNKNOWN and after != call.content
                elif not isinstance(after, str):
                    self.broken[i] = after is None
                else:
                    found = undo_edit(after, call)
                    self.broken[i] = found is None
                    before = UNKNOWN if found is None else found
                if before is not UNKNOWN:
                    self.known[i] = True
                    if i % self.every == 0:
                        self._back[i] = before
                after = before
            if after is not UNKNOWN:  # keep where it stopped, to go on from there
                self._back[low] = after
            if frontier < n and frontier % self.every and frontier != low:
                self._back.pop(frontier, None)
            self.low = low

    def now(self):
        return self.disk if self.kind == "text" and not self.too_large else UNKNOWN

    def pre(self, i: int):
        """Backwards: the state before call `i` (UNKNOWN if it isn't known), worked out from
        the nearest state kept after it."""
        with self.lock:
            if i >= len(self.calls):
                return self.now()
            if not self.known or not self.known[i]:
                return UNKNOWN
            k = next((k for k in range(i, len(self.calls)) if k in self._back), None)
            state = self._back[k] if k is not None else self.now()
            for j in range((len(self.calls) if k is None else k) - 1, i - 1, -1):
                state = undo_edit(state, self.calls[j])  # all edits, undone before
            return state

    def post(self, i: int):
        """Backwards: the state after call `i` (UNKNOWN if it isn't known)."""
        call = self.calls[i]
        if call.kind == "write":
            return UNKNOWN if call.content is None else call.content
        if not self.known[i]:
            return UNKNOWN
        return self.pre(i + 1)

    # Forwards, from an anchor

    def forward(self, i: int) -> tuple[object, str | None]:
        """The state before call `i` worked out forwards, and its anchor: "write", "created"
        or "git" (None when there's none)."""
        with self.lock:
            if i in self._forward:
                return self._forward[i]
            start = next((j for j in range(i - 1, -1, -1) if self.calls[j].kind == "write"),
                         None)
            if start is not None:
                state, anchor, j = self.calls[start].content, "write", start + 1
                if state is None:
                    state, anchor = UNKNOWN, None
            elif self.calls[0].kind == "write" and self.created:  # i == 0
                state, anchor, j = None, "created", 0
            else:
                git = self.git(self.calls[0].turn)
                state, anchor, j = (git, "git", 0) if isinstance(git, str) else (UNKNOWN, None, 0)
            for k in range(i - 1, j, -1):  # go on from a state kept since the anchor
                if k in self._forward:
                    state, j = self._forward[k][0], k
                    break
            while j < i and state is not UNKNOWN:
                if j % self.every == 0:
                    self._forward[j] = (state, anchor)
                state = self.after(j, state)
                j += 1
            found = (state, anchor if state is not UNKNOWN else None)
            if state is UNKNOWN or i % self.every == 0:
                self._forward[i] = found
            return found

    def turn_counts(self, turns: set[int]) -> dict:
        """The net (added, removed) of each of these turns whose states are known backwards
        from the file now, in one walk back that keeps at most two states at a time."""
        with self.lock:
            spans = {t: self.turn_calls(t) for t in turns}
            spans = {t: c for t, c in spans.items() if c}
            if not spans:
                return {}
            low = min(c[0] for c in spans.values())
            self.back(low)
            firsts = {c[0]: t for t, c in spans.items() if self.known[c[0]]}
            ends = {c[-1] + 1: t for t, c in spans.items() if self.known[c[0]]}
            n, found, held = len(self.calls), {}, {}
            state = self.now()
            for j in range(n, low - 1, -1):
                if j < n:
                    if not self.known[j]:
                        break
                    state = undo_edit(state, self.calls[j])
                    if state is None:
                        break
                if j in ends:
                    held[ends[j]] = state
                if j in firsts and firsts[j] in held:
                    found[firsts[j]] = counts(unified(state, held.pop(firsts[j])))
                if not held and j <= min(firsts, default=n):
                    break
            return found

    def after(self, j: int, state):
        """The state after call `j`, from the state before it."""
        call = self.calls[j]
        if call.kind == "write":
            return UNKNOWN if call.content is None else call.content
        if not isinstance(state, str):
            return UNKNOWN
        done = redo_edit(state, call)
        return UNKNOWN if done is None else done


def collect(turns: list[dict], messages: list[dict], root: Path, context_files,
            only: set[str] | None = None) -> dict[str, File]:
    """The files the conversation wrote or edited, by key, with their successful write and
    edit calls in order (whole arguments from `messages`, not the cut ones in `turns`). With
    `only`, just those keys."""
    args, details = {}, {}
    for m in messages:
        if m["role"] == "assistant":
            for part in m["parts"]:
                if part["type"] == "tool" and part.get("call_id"):
                    args[part["call_id"]] = (part.get("name"), part.get("args") or {})
        elif m["role"] == "result" and m.get("call_id"):
            details[m["call_id"]] = m.get("details") or {}
    files: dict[str, File] = {}
    for turn in turns:
        for item in turn["work"]:
            if item["type"] != "tool" or item["status"] != "ok" \
                    or item["kind"] not in ("write", "edit") or item.get("call_id") not in args:
                continue
            key = key_of(item.get("path"), root, context_files)
            if key is None or (only is not None and key not in only):
                continue
            name, full = args[item["call_id"]]
            file = files.setdefault(key, File(key))
            file.calls.append(Call(item["call_id"], name or item["kind"], item["kind"],
                                   turn["index"], full, details.get(item["call_id"], {})))
            file.starts.setdefault(turn["index"], turn.get("started_at"))
            file.ends[turn["index"]] = turn.get("ended_at")
    return files


# Reading the file now


def _read_fd(fd: int) -> tuple[bytes | None, bool]:
    """The bytes of an open file (None if over MAX_READ), and whether it's a regular file."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return None, False
    chunks, size = [], 0
    while size <= MAX_READ:
        chunk = os.read(fd, 1 << 16)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return (None if size > MAX_READ else b"".join(chunks)), True


def read_disk(file: File, root: Path, context_files) -> None:
    """Read the file as it is now. A context file at its real path (checked; a link at the
    end isn't followed); anything else only through `attachments.open_inside`, so it must
    really be in the agent's folder (not reached through a link out of it, not a hard link)."""
    file.kind = kind_of(file.path)
    real = context_files.real(file.path) if context_files is not None else None
    try:
        if real:
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        elif os.path.isabs(file.path):
            return
        else:
            fd, _, _ = attachments.open_inside(root, file.path)
            if os.fstat(fd).st_nlink != 1:
                os.close(fd)
                return
    except FileNotFoundError:
        file.disk, file.exists = None, False
        return
    except (OSError, ValueError, RuntimeError):  # outside the folder, a loop, a NUL byte
        return
    try:
        data, regular = _read_fd(fd)
    except OSError:
        return
    finally:
        os.close(fd)
    file.exists = regular
    if not regular:
        file.disk = None
    elif file.kind == "image":
        pass
    elif data is None:
        file.too_large = True
    elif b"\0" in data[:8000]:
        file.kind = "binary"
    else:
        try:
            file.disk = data.decode("utf-8")
        except UnicodeDecodeError:
            file.kind = "binary"


class GitView:
    """What git says about the files of one request, asked as few times as possible: each
    folder's repository once, which files git ignores in one call per repository, each
    turn's last commit once, and each folder's listing at a commit once. What it learned
    about past commits stays true, so files kept between requests keep it."""

    def __init__(self):
        self.lock = threading.RLock()
        self.targets: set[str] = set()
        self._top: dict = {}
        self._ignored: dict = {}
        self._rev: dict = {}
        self._tree: dict = {}
        self._blob: dict = {}

    def locate(self, target: str) -> tuple[Path, str] | None:
        """The repository and path in it of a real file git doesn't ignore (None if none)."""
        with self.lock:
            folder = os.path.dirname(target)
            if folder not in self._top:
                self._top[folder] = context._toplevel(Path(folder)) \
                    if os.path.isdir(folder) else None
            repo = self._top[folder]
            path = Path(target)
            if repo is None or not path.is_relative_to(repo):
                return None
            rel = path.relative_to(repo).as_posix()
            if (repo, rel) not in self._ignored:
                self._check_ignored(repo, rel)
            return None if self._ignored[(repo, rel)] else (repo, rel)

    def _check_ignored(self, repo: Path, rel: str) -> None:
        """Ask git about every file of this request in the repository at once."""
        rels = {rel}
        for target in self.targets:
            path = Path(target)
            if path.is_relative_to(repo):
                rels.add(path.relative_to(repo).as_posix())
        rels = sorted(r for r in rels if (repo, r) not in self._ignored)
        found = context._run(repo, "check-ignore", "-z", "--stdin",
                             data="\0".join(rels).encode() + b"\0")
        ignored = set(found.stdout.decode("utf-8", "replace").split("\0")) \
            if found.returncode == 0 else set()
        for r in rels:
            self._ignored[(repo, r)] = r in ignored

    def rev(self, repo: Path, when: int) -> str | None:
        """The last commit at or before `when`, in whole seconds ("" if none; None if git
        can't say)."""
        with self.lock:
            if (repo, when) not in self._rev:
                out = context._out(repo, "rev-list", "-1", f"--before={when}", "HEAD")
                self._rev[(repo, when)] = None if out is None else out.strip()
            return self._rev[(repo, when)]

    def blob(self, repo: Path, rev: str, rel: str):
        """The file at a commit: text, None (not there) or UNKNOWN (not text)."""
        with self.lock:
            folder = posixpath.dirname(rel)
            key = (repo, rev, folder)
            if key not in self._tree:
                listing = context._run(repo, "ls-tree", "-z", rev, "--",
                                       f"{folder}/" if folder else ".")
                entries = {}
                for line in listing.stdout.decode("utf-8", "replace").split("\0"):
                    meta, _, name = line.partition("\t")
                    parts = meta.split()
                    if len(parts) == 3 and parts[1] == "blob":
                        entries[name] = parts[2]
                self._tree[key] = entries
            oid = self._tree[key].get(rel)
            if oid is None:
                return None
            if oid not in self._blob:
                got = context._run(repo, "cat-file", "blob", oid)
                try:
                    self._blob[oid] = UNKNOWN if got.returncode else got.stdout.decode("utf-8")
                except UnicodeDecodeError:
                    self._blob[oid] = UNKNOWN
            return self._blob[oid]


def _target(file: File, root: Path, context_files) -> str | None:
    target = context_files.real(file.path) if context_files is not None else None
    if target is None and not os.path.isabs(file.path):
        try:
            target = os.path.realpath(root / file.path)
        except (OSError, ValueError):
            return None
    return target


def attach_git(file: File, root: Path, context_files, agent_name: str,
               view: GitView | None = None) -> None:
    """Give the file what git knows of it: `baseline` (turn -> the file at the last commit
    before the turn began) and `committed` (turn -> the file in the last commit the agent made
    during the turn). Either is UNKNOWN when the file isn't in a git repository (or git
    ignores it). Git runs only when one is asked for."""
    view = view or GitView()
    target = _target(file, root, context_files)
    if target:
        view.targets.add(target)

    def where():
        return view.locate(target) if target else None

    def baseline(turn: int):
        found, when = where(), _when(file.starts.get(turn))
        if found is None or when is None:
            return UNKNOWN
        # Strictly before the turn's second: git keeps whole seconds, so a commit in the
        # second the turn started may be the turn's own.
        rev = view.rev(found[0], math.floor(when.timestamp()) - 1)
        if rev is None:
            return UNKNOWN
        return view.blob(found[0], rev, found[1]) if rev else None  # no commit: no file

    def committed(turn: int):
        found = where()
        if found is None:
            return UNKNOWN
        made = turn_commits(agent_name, [found[0] / found[1]],
                            {"started_at": file.starts.get(turn), "ended_at": file.ends.get(turn)})
        return view.blob(found[0], made[-1]["sha"], found[1]) if made else UNKNOWN

    file.baseline, file.committed = baseline, committed


# Edits, forwards and backwards, as Tau does them: it reads the file with universal newlines
# (so CR line endings become LF), keeps a BOM, and makes all of a call's replacements at once.


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _bom(text: str) -> tuple[str, str]:
    return (BOM, text[1:]) if text.startswith(BOM) else ("", text)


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
        saved = threads.saved_diff(details)
        lines = saved[0].splitlines() if saved else []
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
    """The file before an edit, from the file after it (with LF line endings: whether it had
    CRLF before can't be known backwards); None if tlon can't tell. A Tau edit leaves no CR,
    so a file with one was changed since."""
    if "\r" in text:
        return None
    bom, body = _bom(text)
    found = None
    if not call.args.get("replace_all"):
        found = _swap(body, [(_lf(new), _lf(old)) for old, new in call.pairs])
    if found is None:
        found = _unpatch(body, call.details)
    return None if found is None else bom + found


def redo_edit(text: str, call: Call) -> str | None:
    """The file after an edit (LF line endings), from the file before it; None if it
    doesn't apply."""
    bom, body = _bom(_lf(text))
    pairs = [(_lf(old), _lf(new)) for old, new in call.pairs]
    if call.args.get("replace_all"):
        if len(pairs) != 1 or not pairs[0][0] or pairs[0][0] not in body:
            return None
        found = body.replace(*pairs[0])
    else:
        found = _swap(body, pairs)
    return None if found is None else bom + found


# Every file, kept between requests


_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _signature(file: File, root: Path, context_files):
    """The file now, cheaply: its (mtime, size), or None."""
    target = context_files.real(file.path) if context_files is not None else None
    if target is None and not os.path.isabs(file.path):
        target = os.path.join(root, file.path)
    try:
        info = os.stat(target, follow_symlinks=False) if target else None
    except (OSError, ValueError):
        return None
    return (info.st_mtime_ns, info.st_size) if info else None


def files_of(turns: list[dict], messages: list[dict], root: Path | None, context_files,
             session: tuple | None = None, only: set[str] | None = None,
             agent_name: str = "") -> dict:
    """Files the conversation changed (`only` these keys, if given), ready to be read. Each is
    kept while the session file (`session`: its path, mtime and size) and the file (mtime and
    size) stay the same, so states worked out once aren't worked out again."""
    if root is None:
        return {}
    files = collect(turns, messages, root, context_files, only)
    view = GitView()
    for key, file in list(files.items()):
        try:
            signature = _signature(file, root, context_files)
            cache_key = (session, str(root), agent_name, key, len(file.calls)) \
                if session else None
            with _CACHE_LOCK:
                kept = _CACHE.get(cache_key) if cache_key else None
                if kept and kept[0] == signature:
                    _CACHE.move_to_end(cache_key)
                    files[key] = kept[1]
                    continue
            read_disk(file, root, context_files)
            attach_git(file, root, context_files, agent_name, view)
            if cache_key:
                with _CACHE_LOCK:
                    _CACHE[cache_key] = (signature, file)
                    while len(_CACHE) > CACHE_SIZE:
                        _CACHE.popitem(last=False)
        except Exception:  # an odd file must never break the thread: show nothing for it
            files[key] = File(key, kind="binary")
    return files


# A scope: one turn, or the whole chat


def _lines(text: str | None) -> list[str]:
    return context._lines(text or "")


def unified(before: str | None, after: str | None, context_lines: int = 3) -> list[str]:
    """The unified diff (from its first `@@`). Only the lines between what the two share at
    the start and at the end are compared, so a small edit of a big file stays cheap."""
    a, b = _lines(before), _lines(after)
    if a == b:
        return []
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    middle = difflib.SequenceMatcher(None, a[head:len(a) - tail], b[head:len(b) - tail],
                                     autojunk=False)
    codes = [("equal", 0, head, 0, head)] if head else []
    codes += [(tag, i1 + head, i2 + head, j1 + head, j2 + head)
              for tag, i1, i2, j1, j2 in middle.get_opcodes()]
    if tail:
        codes.append(("equal", len(a) - tail, len(a), len(b) - tail, len(b)))
    matcher = difflib.SequenceMatcher(None, [], [])
    matcher.opcodes = codes  # get_grouped_opcodes reads them from here
    out = []
    for group in matcher.get_grouped_opcodes(context_lines):
        first, last = group[0], group[-1]
        out.append(f"@@ -{_range(first[1], last[2])} +{_range(first[3], last[4])} @@")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                out += [" " + line.rstrip("\r\n") for line in a[i1:i2]]
                continue
            out += ["-" + line.rstrip("\r\n") for line in a[i1:i2]]
            out += ["+" + line.rstrip("\r\n") for line in b[j1:j2]]
    return out


def _range(start: int, stop: int) -> str:
    """A hunk's range as unified diffs write it."""
    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start if not length else start + 1},{length}"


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


def token(before, after, key: str, turn) -> str:
    """What an undo must match: the whole states a client was shown (not the cut diff)."""
    def state(value):
        return "?" if value is UNKNOWN else value

    data = json.dumps([state(before), state(after), key, turn], ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8", "surrogatepass")).hexdigest()


def scope(file: File, turn: int | None, confirm: bool = True) -> dict | None:
    """The file's change in one turn (`turn`), or in the whole chat (None): its before and
    after, the diff, and how sure tlon is (`exact`, `basis`). None if that turn didn't write
    or edit it. Without `confirm` (the thread's quick counts) nothing is confirmed, so `exact`
    stays false and git is asked only what the turn's first write needs."""
    picked = file.turn_calls(turn) if turn is not None else list(range(len(file.calls)))
    if not picked:
        return None
    first = picked[0]
    found = {"kind": file.kind, "edits": len(picked), "before": UNKNOWN, "after": UNKNOWN,
             "created": False, "rewritten": False, "exact": False, "basis": "saved",
             "diff": [], "added": 0, "removed": 0}
    if file.kind != "text":
        found.update(created=first == 0 and file.created)
        return found
    with file.lock:
        file.back(first)
        settled = _settle(file, picked, turn is None) if confirm else None
        if settled is not None:
            before, after, source = settled
        else:
            before, source = _before(file, first)
            after = _after_state(file, picked, before, turn is None)
    found.update(before=before, after=after)
    if before is UNKNOWN and after is not UNKNOWN and file.calls[first].kind == "write":
        # A write replaced content tlon can't know (and git can't say).
        found.update(rewritten=True, basis="none", added=len(_lines(after)))
        return found
    if before is UNKNOWN or after is UNKNOWN:
        lines, added, removed = [], 0, 0
        for i in picked:
            made = i == 0 and file.created
            more, a, r = _saved(file.calls[i], made)
            lines, added, removed = lines + more, added + a, removed + r
            if file.calls[i].kind == "write" and not made:
                found["rewritten"] = True
        found.update(diff=lines, added=added, removed=removed,
                     created=first == 0 and file.created)
        return found
    lines = unified(before, after)
    added, removed = counts(lines)
    eol = isinstance(before, str) and "\r" in before \
        and any(file.calls[i].kind == "edit" for i in picked)
    found.update(diff=lines, added=added, removed=removed, created=before is None,
                 basis="git" if source == "git" else "states",
                 exact=settled is not None and not eol)
    return found


def _before(file: File, first: int):
    """The best guess at the state before call `first`, unconfirmed, and where it comes
    from: "created", "back" (backwards from the file now), "anchored" (forwards from a write)
    or "git" (forwards from git's copy, or git's copy before a write)."""
    if first == 0 and file.created:
        return None, "created"
    back = file.pre(first)
    if back is not UNKNOWN:
        return back, "back"
    state, anchor = file.forward(first)
    if state is not UNKNOWN:
        return state, "git" if anchor == "git" else "anchored"
    return UNKNOWN, None


def _after_state(file: File, picked: list[int], before, whole: bool):
    if whole:
        return file.disk if not file.too_large else UNKNOWN
    after = file.post(picked[-1])
    if after is not UNKNOWN:
        return after
    return _forwards(file, picked, before)


def _forwards(file: File, picked: list[int], before):
    """The state after the calls `picked` (consecutive for the file), from `before`."""
    state = before
    for i in picked:
        state = file.after(i, state)
    return state


def _settle(file: File, picked: list[int], whole: bool):
    """The change's (before, after, source) when both ends are confirmed, else None.

    The state before it is confirmed when it's the file's absence before the conversation
    created it, or when two ways of working it out agree: backwards from the file now,
    forwards from an anchor (a write, or git's copy before the file's first turn), git's copy
    at the last commit before this turn, or (for a turn that only edits) the turn's own commit
    of the file matching the edits applied to it. The state after is then the turn's calls
    applied to it; for the whole chat, that must be the file now."""
    first = picked[0]
    turn = file.calls[first].turn
    back = file.pre(first)
    ahead, anchor = file.forward(first)
    git = file.git(turn) if not (first == 0 and file.created) else UNKNOWN
    own_anchor = anchor == "git" and file.calls[0].turn == turn  # git's copy is the anchor

    def known(state) -> bool:
        return state is not UNKNOWN

    candidates = []
    if first == 0 and file.created:
        candidates.append((None, "created"))
    if known(back) and ((known(ahead) and back == ahead) or (known(git) and back == git)):
        candidates.append((back, "back"))
    if known(ahead) and known(git) and ahead == git and not own_anchor:
        candidates.append((ahead, "anchored"))
    edits_only = all(file.calls[i].kind == "edit" for i in picked)
    if known(ahead) and edits_only and not whole:
        done = _forwards(file, picked, ahead)
        if known(done) and file.commit(turn) == done:
            candidates.append((ahead, "anchored"))
    if known(ahead) and whole and _forwards(file, picked, ahead) == file.disk \
            and file.disk is not UNKNOWN and not file.too_large:
        candidates.append((ahead, "anchored"))
    for before, source in candidates:
        after = file.disk if whole else _forwards(file, picked, before)
        if after is UNKNOWN or (whole and (file.too_large
                                           or _forwards(file, picked, before) != after)):
            continue
        return before, after, source
    return None


# Turn files (the thread route)


def annotate(turns: list[dict], files: dict[str, File], root: Path | None,
             context_files) -> None:
    """Give each turn's files a path answers can show, `display`, `context`, and the turn's
    net `added`, `removed` and `rewritten`; one entry per file."""
    quick: dict[str, dict] = {}
    wanted: dict[str, set] = {}
    for turn in turns:
        for entry in turn["files"]:
            key = key_of(entry["path"], root, context_files) if root else None
            if key in files:
                wanted.setdefault(key, set()).add(turn["index"])
    for key, indices in wanted.items():
        file = files[key]
        try:
            with file.lock:
                missing = indices - set(file.counted)
                if missing and file.kind == "text":
                    file.counted.update(file.turn_counts(missing))
                quick[key] = file.counted
        except Exception:  # never break the thread over one file
            quick[key] = {}
    for turn in turns:
        seen, kept = set(), []
        for entry in turn["files"]:
            if root is None:  # the agent is gone: nothing to read
                entry.update(display=entry["path"], context=False, added=None, removed=None,
                             rewritten=False)
                kept.append(entry)
                continue
            key = key_of(entry["path"], root, context_files)
            if key is None or key in seen:
                continue
            seen.add(key)
            file = files.get(key)
            known = quick.get(key, {}).get(turn["index"])
            try:
                if known is not None:
                    found = {"kind": "text", "added": known[0], "removed": known[1],
                             "rewritten": False, "created": False}
                else:
                    found = scope(file, turn["index"], confirm=False) if file else None
            except Exception:  # never break the thread over one file
                found = None
            entry.update(path=public(key), display=display(key, context_files),
                         context=context_files is not None and key in context_files)
            if found and found["kind"] == "text":
                entry.update(added=found["added"], removed=found["removed"],
                             rewritten=found["rewritten"])
                if file.calls[file.turn_calls(turn["index"])[0]].kind == "write":
                    entry["change"] = "new" if found["created"] else "edited"
            else:
                entry.update(added=None, removed=None, rewritten=False)
            kept.append(entry)
        turn["files"] = kept


# Commits made during a turn


def _when(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def turn_commits(agent_name: str, targets: list[Path], turn: dict) -> list[dict]:
    """The agent's own commits (`<name>: …`; not a dream's, not another agent's) that changed
    any of these files and were authored during the turn: from its start (in whole seconds,
    as git keeps them) to 2 minutes after its end. Oldest first."""
    start = _when(turn.get("started_at"))
    if start is None or not targets:
        return []
    start = start.replace(microsecond=0)
    end = (_when(turn.get("ended_at")) or datetime.now(UTC)) + COMMIT_GRACE
    by_repo: dict[Path, list[str]] = {}
    for real in targets:
        repo = context._toplevel(real.parent) if real.parent.is_dir() else None
        if repo is not None and real.is_relative_to(repo):
            by_repo.setdefault(repo, []).append(real.relative_to(repo).as_posix())
    found = []
    for repo, specs in by_repo.items():
        try:
            log = context._log(repo, f"--since={int(start.timestamp())}", specs=specs,
                               stats=False)
        except context.Refused:
            continue
        for commit in log:
            when = context._parse(commit["authored"])
            if when is not None and start <= when <= end \
                    and commit["subject"].startswith(f"{agent_name}: "):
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
    """A `path` argument as a key; Refused if it's missing or outside the agent's folder
    (context files may be outside it: the shared USER.md)."""
    key = key_of(path, root, context_files)
    if key is None:
        raise Refused(400, "bad_args", "pass the file's `path`")
    if context_files is not None and key in context_files:
        return key
    if os.path.isabs(key) or key == ".." or key.startswith("../"):
        raise Refused(403, "outside", f"{shown(key)} isn't in the agent's folder")
    try:
        attachments.inside(root, root / attachments.relative(root, key))
    except attachments.Outside:
        raise Refused(403, "outside", f"{shown(key)} isn't in the agent's folder") from None
    except (OSError, RuntimeError, ValueError):
        pass
    return key


def _shape(found: dict, key: str, turn, context_files) -> dict:
    return {"path": public(key), "display": display(key, context_files),
            "context": context_files is not None and key in context_files,
            "kind": found["kind"], "created": found["created"],
            "rewritten": found["rewritten"], "exact": found["exact"], "basis": found["basis"],
            "edits": found["edits"], "added": found["added"], "removed": found["removed"],
            **_cap(found["diff"]), "token": token(found["before"], found["after"], key, turn)}


def file_change(files: dict, root: Path, context_files, path, scope_name, turn) -> dict:
    """GET /threads/<id>/files: one file's change in a turn (`scope_name` "turn") or in the
    whole chat ("chat")."""
    key = check_path(path, root, context_files)
    file = files.get(key)
    if file is None:
        raise Refused(404, "missing", f"this conversation didn't write or edit {shown(key)}")
    if file.exists is None:  # tlon didn't read it: a link out of the folder, a hard link
        raise Refused(403, "outside", f"{shown(key)} isn't in the agent's folder")
    if file.exists is False:
        raise Refused(404, "missing", f"{shown(key)} doesn't exist anymore")
    found = scope(file, turn if scope_name == "turn" else None)
    if found is None:
        raise Refused(404, "missing", f"turn {turn} didn't write or edit {shown(key)}")
    after = found["after"]
    text = after if isinstance(after, str) and len(after.encode()) <= MAX_READ else None
    return {**_shape(found, key, turn if scope_name == "turn" else None, context_files),
            "scope": scope_name, "turn": turn, "after_text": text}


def learned(agent_name: str, files: dict, root: Path, context_files, turn: dict) -> dict:
    """GET /threads/<id>/turns/<n>/learned: the turn's changes to the agent's context files
    and skills, and the commits it made of them."""
    out, targets, seen = [], [], set()
    for entry in turn["files"]:
        key = key_of(entry["path"], root, context_files)
        if key is None or key in seen or context_files is None or key not in context_files \
                or key not in files:
            continue
        seen.add(key)
        found = scope(files[key], turn["index"])
        if found is None:
            continue
        real = Path(context_files.real(key))
        targets.append(real)
        out.append({**_shape(found, key, turn["index"], context_files),
                    "skill": context_files.skill(key), "tracked": context.tracked(real)})
    commits = turn_commits(agent_name, targets, turn)
    return {"turn": turn["index"],
            "summary": context.title(commits[0]["subject"], agent_name) if commits else None,
            "files": out, "commits": commits}


def undo(agent, session_id: str, files: dict, root: Path, context_files, turn: dict,
         body: dict) -> dict:
    """POST /threads/<id>/files/undo: take one turn's change out of one context file, in a
    new commit, if it's still the change the client was shown (`token`)."""
    path, given, push = body.get("path"), body.get("token"), body.get("push", False)
    if not isinstance(push, bool):
        raise Refused(400, "bad_args", "`push` must be true or false")
    if odd(path):
        raise Refused(400, "bad_args", "pass the file's `path`")
    if not isinstance(given, str) or not given:
        raise Refused(400, "bad_args", "pass the `token` that /files or /learned gave for "
                                       "this change")
    key = key_of(path, root, context_files)
    if key is None or context_files is None or key not in context_files:
        raise Refused(403, "not_context",
                      f"{shown(key or path)} isn't one of the agent's context files or "
                      "skills; only those can be undone here")
    real = context_files.real(key)
    root_real = os.path.realpath(agent.path)
    if not real or not (real.startswith(root_real.rstrip("/") + "/")
                        or context_files.loaded_file(key) or context_files.skill(key)):
        raise Refused(403, "outside", f"{shown(key)} isn't in the agent's folder")
    if turn["status"] == "running":
        raise Refused(409, "running", "that turn is still running; undo it once it's done")
    undo_of = f"{session_id}/{turn['index']}/{public(key)}"
    if context.undone(Path(real), undo_of):
        raise Refused(409, "already_undone", f"that change to {public(key)} is already "
                                             "undone; redo it from Context and skills first")
    file = files.get(key)
    found = scope(file, turn["index"]) if file else None
    if found is None:
        raise Refused(404, "missing", f"turn {turn['index']} didn't write or edit {shown(key)}")
    if found["kind"] != "text":
        raise Refused(400, "bad_args", f"{shown(key)} isn't text")
    if token(found["before"], found["after"], key, turn["index"]) != given:
        raise Refused(409, "changed", f"{public(key)} isn't as you saw it anymore; look at the "
                                      "change again")
    if found["rewritten"] or found["basis"] == "git":
        raise Refused(409, "rewritten", f"tlon can't be sure what {public(key)} held before "
                                        "this turn rewrote it; undo it from Context and skills")
    if not found["exact"]:
        raise Refused(409, "changed_outside", f"{public(key)} also changed outside this "
                                              "chat; undo it from Context and skills")
    if found["before"] is None and context_files.protected(key):
        raise Refused(409, "would_delete", f"undoing this would delete {public(key)}, which "
                                           "the agent needs; edit it instead")
    label = public(key)
    commits = turn_commits(agent.name, [Path(real)], turn)
    if commits:
        label = context.title(commits[0]["subject"], agent.name)
    message = f"{agent.name}: undo “{label}” from chat"
    done = context.undo_change(agent, Path(real), public(key), found["before"],
                               found["after"], message, undo_of, push)
    return {**done, "path": public(key)}
