"""Context files' history, diffs, edits and undo, read from git, for `tlon serve`.

An agent's context files and skills usually live in one git repository shared by many agents
(the tlon home): its USER.md is a symlink to the shared root file, and a skill can be a symlink
to another repository. Reads follow symlinks to the real files. Edits and undos commit only the
files they change, with an `Edited-in: tlon-app` trailer, so other agents' work in the same
repository (staged or not) is never touched. See docs/reference/api.md for the JSON.
"""

import difflib
import hashlib
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import runs
from tlon.manifest import Agent
from tlon.threads import _hunks

TRAILER = "Edited-in: tlon-app"
LOCK_TIMEOUT = 10.0  # seconds to wait for another git process's index.lock
LOCK_POLL = 0.1
PUSH_TIMEOUT = 60
DIFF_LINES = 4000  # diff lines a commit's file shows before `diff_truncated`
MAX_TEXT = 1024 * 1024
RUN_LIMIT = timedelta(hours=12)  # how long a run with no recorded end can own commits
SHA = re.compile(r"^[0-9a-fA-F]{4,40}$")
YOU = re.compile(rf"(?m)^{re.escape(TRAILER)}\s*$")
# One commit: \x1e, then fields split by \x1f, then (with --numstat -z) its file stats.
LOG = "%x1e%H%x1f%h%x1f%cI%x1f%aI%x1f%P%x1f%s%x1f%b%x1f"
# Held by every route that writes to git, so two saves or undos can't interleave.
WRITING = threading.Lock()


class Refused(Exception):
    """An answer other than 200, with extra JSON keys for the error body."""

    code = 400

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


class NotFound(Refused):
    code = 404


class Invalid(Refused):
    code = 400


class Conflict(Refused):
    code = 409


class Busy(Refused):
    code = 503


class Failed(Refused):
    code = 500


# Git


def _run(cwd: Path, *args: str, data: bytes | None = None,
         timeout: float | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(["git", "--literal-pathspecs", *args], cwd=cwd, input=data,
                              capture_output=True, env=env, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, b"", b"git isn't installed")


def _out(cwd: Path, *args: str) -> str | None:
    result = _run(cwd, *args)
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None


def _err(result: subprocess.CompletedProcess) -> str:
    return result.stderr.decode("utf-8", "replace").strip()


def _toplevel(directory: Path) -> Path | None:
    top = _out(directory, "rev-parse", "--show-toplevel") if directory.is_dir() else None
    return Path(top.strip()).resolve() if top and top.strip() else None


@dataclass
class Change:
    old: str
    new: str
    added: int = 0
    removed: int = 0
    binary: bool = False
    status: str = "modified"

    @property
    def path(self) -> str:
        return self.old if self.status == "deleted" else self.new


def _numstat(text: str) -> list[Change]:
    """`--numstat -z` output: `added\\tremoved\\tpath\\0`, or for a rename
    `added\\tremoved\\t\\0old\\0new\\0`; binary files count `-`."""
    tokens = text.split("\0")
    changes, i = [], 0
    while i < len(tokens):
        token = tokens[i].lstrip("\n")
        i += 1
        if not token or token.count("\t") < 2:
            continue
        added, removed, path = token.split("\t", 2)
        if path:
            old = new = path
        else:
            old, new = tokens[i], tokens[i + 1]
            i += 2
        binary = added == "-"
        changes.append(Change(old, new, 0 if binary else int(added),
                              0 if binary else int(removed), binary))
    return changes


def _log(repo: Path, *args: str, specs: list[str] | tuple[str, ...] = (), merges: bool = False,
         stats: bool = True) -> list[dict]:
    """Commits from `git log`, newest first, each with its files' line counts (only the files
    `specs` match)."""
    flags = ["-z", "-M", f"--format={LOG}"]
    if stats:
        flags.append("--numstat")
    if not merges:
        flags.append("--no-merges")
    result = _run(repo, "log", *flags, *args, "--", *specs)
    if result.returncode:
        return []
    commits = []
    for chunk in result.stdout.decode("utf-8", "replace").split("\x1e")[1:]:
        head, _, rest = chunk.rpartition("\x1f")
        sha, short, date, authored, parents, subject, body = head.split("\x1f", 6)
        commits.append({"sha": sha, "short": short, "date": date, "authored": authored,
                        "parents": parents.split(), "subject": subject, "body": body,
                        "files": _numstat(rest) if stats else []})
    return commits


def _by(commit: dict) -> str:
    if commit["subject"].startswith("DREAM("):
        return "dream"
    return "you" if YOU.search(commit["body"]) else "agent"


def _commit(commit: dict, files: list[Change] | None = None) -> dict:
    """The Commit object: its line counts are those of `files` (by default the ones the log
    reported for its pathspecs)."""
    files = commit["files"] if files is None else files
    return {"sha": commit["sha"], "short": commit["short"], "date": commit["date"],
            "subject": commit["subject"], "by": _by(commit),
            "added": sum(f.added for f in files), "removed": sum(f.removed for f in files)}


def _brief(commit: dict) -> dict:
    return {k: v for k, v in _commit(commit, []).items() if k not in ("added", "removed")}


def _wait_unlocked(repo: Path) -> None:
    """Wait for another git process to release the index, up to LOCK_TIMEOUT; never delete
    its lock."""
    found = _out(repo, "rev-parse", "--git-path", "index.lock")
    lock = repo / found.strip() if found else repo / ".git" / "index.lock"
    deadline = time.monotonic() + LOCK_TIMEOUT
    while lock.exists():
        if time.monotonic() >= deadline:
            raise _busy(repo)
        time.sleep(LOCK_POLL)


def _busy(repo: Path) -> Busy:
    return Busy(f"another git process is using {repo} (index.lock); try again in a moment")


def _git_write(repo: Path, *args: str) -> None:
    """A git command that takes the index lock: retried while another process holds it."""
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        result = _run(repo, *args)
        if result.returncode == 0:
            return
        if "index.lock" not in _err(result):
            raise Failed(f"git {args[0]} failed in {repo}: {_err(result) or 'unknown error'}")
        if time.monotonic() >= deadline:
            raise _busy(repo)
        time.sleep(LOCK_POLL)


def _commit_files(repo: Path, paragraphs: list[str], files: list[str]) -> str:
    """Commit only `files` (their working tree contents; other staged or unstaged changes stay
    as they are) and return the new commit's sha."""
    args = ["commit", "-q"]
    for paragraph in paragraphs:
        args += ["-m", paragraph]
    _git_write(repo, *args, "--", *files)
    return (_out(repo, "rev-parse", "HEAD") or "").strip()


def _push(repo: Path) -> tuple[bool, str | None]:
    """`git push`, without pulling first; the error is the end of git's stderr."""
    try:
        result = _run(repo, "push", "-q", timeout=PUSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"git push timed out after {PUSH_TIMEOUT}s"
    if result.returncode == 0:
        return True, None
    lines = _err(result).splitlines()
    return False, ("\n".join(lines[-5:])[-500:] or "git push failed")


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lines(text: str) -> list[str]:
    lines = text.split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def _diff_lines(lines) -> list[str]:
    """Unified-diff lines from the first `@@` on, without `\\ No newline` notes."""
    return [line for line in _hunks(lines) if not line.startswith("\\")]


def _write(file: Path, data: bytes) -> None:
    """Replace a file's bytes atomically, keeping its mode."""
    mode = file.stat().st_mode & 0o7777 if file.exists() else 0o644
    tmp = file.with_name(f".{file.name}.tlon-tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, file)


# What an agent's context is


@dataclass
class Entry:
    """One context file or skill (its SKILL.md), as `?path=` names it."""

    path: str
    kind: str  # context | skill
    name: str
    file: Path  # as listed: may go through a symlink
    real: Path
    unit: Path  # what belongs to the agent: the file, or the skill's whole folder (resolved)
    repo: Path | None  # the repository the real file is in
    link: str | None  # set when that is another repository than the agent's
    shared: bool

    @property
    def editable(self) -> bool:
        return self.link is None and self.real.is_file()

    def rel(self, path: Path | None = None) -> str | None:
        if self.repo is None:
            return None
        return (path or self.real).relative_to(self.repo).as_posix()


@dataclass
class Place:
    """A repository commits can come from, and which of its files are the agent's."""

    repo: Path
    specs: list[str]
    show: Callable[[str], str]  # a repo path as the API names it
    linked: bool


class Scope:
    """An agent's context files and skills, and where git keeps them."""

    def __init__(self, agent: Agent):
        self.agent = agent
        self._tops: dict[Path, Path | None] = {}
        self.repo = self._top(agent.path)
        prefix = agent.path.relative_to(self.repo).as_posix() if self.repo else ""
        self.prefix = "" if prefix == "." else prefix
        self.entries: dict[str, Entry] = {}
        for file in agent.context:
            key = file.relative_to(agent.path).as_posix() if file.is_relative_to(agent.path) \
                else str(file)
            self.entries[key] = self._entry(key, "context", file.name, file, file)
        if agent.skills and agent.skills.is_dir():
            for folder in sorted(agent.skills.iterdir()):
                if (folder / "SKILL.md").is_file():
                    key = f"skills/{folder.name}/SKILL.md"
                    self.entries[key] = self._entry(key, "skill", folder.name,
                                                    folder / "SKILL.md", folder)

    def _top(self, directory: Path) -> Path | None:
        if directory not in self._tops:
            self._tops[directory] = _toplevel(directory)
        return self._tops[directory]

    def _entry(self, key: str, kind: str, name: str, file: Path, unit: Path) -> Entry:
        real, target = file.resolve(), unit.resolve()
        repo = self._top(real.parent)
        linked = repo != self.repo
        return Entry(key, kind, name, file, real, target, repo, str(target) if linked else None,
                     not linked and not real.is_relative_to(self.agent.path))

    def entry(self, path: str) -> Entry:
        if path not in self.entries:
            raise NotFound(f"{path!r} isn't one of {self.agent.name}'s context files or skills")
        return self.entries[path]

    def _mine(self, path: str) -> bool:
        return not self.prefix or path == self.prefix or path.startswith(self.prefix + "/")

    def own(self) -> Place | None:
        """The agent's repository: its folder, plus the real files of its context and skills
        that live elsewhere in the same repository (the shared USER.md)."""
        if self.repo is None:
            return None
        inside = [e for e in self.entries.values() if e.link is None and e.repo == self.repo]
        specs = [self.prefix or "."]
        specs += sorted({e.rel(e.unit) for e in inside} - {"."}
                        - {u for u in (e.rel(e.unit) for e in inside) if self._mine(u)})
        names = {e.rel(): e.path for e in inside}

        def show(path: str) -> str:
            if path in names:
                return names[path]
            if self._mine(path):
                return path[len(self.prefix) + 1:] if self.prefix else path
            return path

        return Place(self.repo, specs, show, False)

    def linked(self) -> list[Place]:
        """Repositories that linked skills (or context files) come from."""
        places = []
        for e in self.entries.values():
            if e.link is None or e.repo is None:
                continue
            unit, file, path, kind, name = e.rel(e.unit), e.rel(), e.path, e.kind, e.name

            def show(p, unit=unit, file=file, path=path, kind=kind, name=name) -> str:
                if p == file:
                    return path
                if kind == "skill" and unit != "." and p.startswith(unit + "/"):
                    return f"skills/{name}/{p[len(unit) + 1:]}"
                return p

            places.append(Place(e.repo, [unit], show, True))
        return places

    def find(self, sha: str) -> tuple[Place, dict, str | None, list[Change]]:
        """A commit that changes the agent's files: where it is, it, its parent, and its
        changes to those files."""
        if SHA.match(sha):
            own = self.own()
            for place in ([own] if own else []) + self.linked():
                full = _out(place.repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
                if not full:
                    continue
                commit = _log(place.repo, "-n1", full.strip(), merges=True, stats=False)[0]
                parent = commit["parents"][0] if commit["parents"] else None
                changes = _changes(place.repo, commit["sha"], parent, place.specs)
                if changes:
                    return place, commit, parent, changes
        raise NotFound(f"{sha!r} isn't a commit that changed {self.agent.name}'s files")

    def commits(self, limit: int, by: str | None = None) -> list[dict]:
        place = self.own()
        if place is None:
            return []
        hint = {"dream": ["--grep=^DREAM("], "you": [f"--grep=^{TRAILER}"]}.get(by or "", [])
        found: list[dict] = []
        batch, skip = (limit if by is None else max(limit * 2, 100)), 0
        while len(found) < limit:
            page = _log(place.repo, f"-n{batch}", f"--skip={skip}", *hint, specs=place.specs)
            for commit in page:
                if by is None or _by(commit) == by:
                    files = [{"path": place.show(f.path), "added": f.added, "removed": f.removed}
                             for f in commit["files"]]
                    found.append({**_commit(commit), "files": files})
            if len(page) < batch:
                break
            skip += batch
        return found[:limit]


def _changes(repo: Path, sha: str, parent: str | None, specs: list[str]) -> list[Change]:
    """What a commit changed in `specs`, compared with its first parent."""
    trees = [parent, sha] if parent else ["--root", sha]
    common = ["diff-tree", "-r", "-z", "-M", "--no-commit-id"]
    names = _out(repo, *common, "--name-status", *trees, "--", *specs) or ""
    counts = {c.new: c for c in _numstat(_out(repo, *common, "--numstat", *trees, "--", *specs)
                                         or "")}
    tokens, changes, i = names.split("\0"), [], 0
    while i < len(tokens):
        status = tokens[i].strip()
        i += 1
        if not status:
            continue
        if status[0] in "RC":
            old, new = tokens[i], tokens[i + 1]
            i += 2
        else:
            old = new = tokens[i]
            i += 1
        kind = {"A": "added", "D": "deleted", "R": "renamed", "C": "added"}.get(status[0],
                                                                                 "modified")
        count = counts.get(new) or Change(old, new)
        changes.append(Change(old, new, count.added, count.removed, count.binary, kind))
    return changes


def _patch(repo: Path, sha: str, parent: str | None, change: Change) -> list[str]:
    trees = [parent, sha] if parent else ["--root", sha]
    paths = sorted({change.old, change.new})
    text = _out(repo, "diff-tree", "-p", "-M", "--no-commit-id", *trees, "--", *paths) or ""
    return _diff_lines(text.splitlines())


def _history(entry: Entry, limit: int) -> list[dict]:
    if entry.repo is None:
        return []
    return [_commit(c) for c in _log(entry.repo, f"-n{limit}", "--follow", specs=[entry.rel()])]


def _last(entry: Entry) -> dict | None:
    found = _history(entry, 1)
    return found[0] if found else None


def _since(repo: Path, sha: str, path: str) -> list[dict]:
    return [_brief(c) for c in _log(repo, f"{sha}..HEAD", specs=[path], stats=False)]


def _parse(stamp: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _run_id(agent: str, commit: dict) -> str | None:
    """The agent's run whose start..end contains the commit's date (best effort)."""
    when = _parse(commit["authored"]) or _parse(commit["date"])
    if when is None:
        return None
    found = None
    for run in runs.history():
        if run.get("agent") != agent:
            continue
        start = _parse(run.get("started_at"))
        if start is None:
            continue
        end = _parse(run.get("ended_at")) if run.get("ended_at") else start + RUN_LIMIT
        if end and start <= when <= end:
            found = run["run_id"]  # the latest-starting one wins
    return found


def _description(entry: Entry, text: str) -> str:
    lines = text.splitlines()
    front: list[str] = []
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None:
            front, lines = lines[1:end], lines[end + 1:]
    if entry.kind == "skill":
        return _front_value(front, "description")
    for line in lines:
        if line.strip():
            return line.strip().lstrip("#").strip()[:200]
    return ""


def _front_value(front: list[str], key: str) -> str:
    """A simple YAML front-matter value: inline, quoted, or a folded/literal block."""
    for i, line in enumerate(front):
        if not line.startswith(f"{key}:"):
            continue
        value = line[len(key) + 1:].strip()
        if value in (">", "|", ">-", "|-", ">+", "|+"):
            block = []
            for more in front[i + 1:]:
                if more and not more[0].isspace():
                    break
                block.append(more.strip())
            return " ".join(b for b in block if b)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return ""


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


# Reads


def read(agent: Agent, path: str) -> dict:
    """GET /files: one context file or SKILL.md, with its hash and whether it can be edited."""
    entry = Scope(agent).entry(path)
    data = entry.real.read_bytes()
    return {"path": path, "file": str(entry.file), "text": data.decode("utf-8", "replace"),
            "hash": _hash(data), "editable": entry.editable, "shared": entry.shared,
            "link": entry.link}


def overview(agent: Agent) -> dict:
    """GET /context: every context file and skill with its last change, and the last dream."""
    scope = Scope(agent)
    files = []
    for entry in scope.entries.values():
        stat = entry.real.stat()
        text = entry.real.read_bytes().decode("utf-8", "replace")
        files.append({"path": entry.path, "kind": entry.kind, "name": entry.name,
                      "description": _description(entry, text), "bytes": stat.st_size,
                      "modified": _iso(stat.st_mtime), "editable": entry.editable,
                      "shared": entry.shared, "link": entry.link,
                      "repo": str(entry.repo) if entry.repo else None, "last": _last(entry)})
    dream = scope.commits(1, "dream")
    return {"files": files, "last_dream": dream[0] if dream else None,
            "git": scope.repo is not None}


def history(agent: Agent, path: str, limit: int) -> dict:
    """GET /history: the commits that changed one file, newest first, across renames."""
    entry = Scope(agent).entry(path)
    return {"path": path, "commits": _history(entry, limit)}


def commits(agent: Agent, limit: int, by: str | None = None) -> dict:
    """GET /commits: commits that touch the agent's files, newest first."""
    if by not in (None, "dream", "you", "agent"):
        raise Invalid("`by` must be dream, you or agent")
    return {"commits": Scope(agent).commits(limit, by)}


def commit(agent: Agent, sha: str) -> dict:
    """GET /commits/<sha>: one commit's changes to the agent's files, with diffs."""
    scope = Scope(agent)
    place, found, parent, changes = scope.find(sha)
    files = []
    for change in changes:
        shown = place.show(change.path)
        diff = [] if change.binary else _patch(place.repo, found["sha"], parent, change)
        files.append({"path": shown, "context": shown in scope.entries, "change": change.status,
                      "added": change.added, "removed": change.removed, "binary": change.binary,
                      "diff": diff[:DIFF_LINES], "diff_truncated": len(diff) > DIFF_LINES,
                      "changed_since": _since(place.repo, found["sha"], change.path)})
    return {**_commit(found, changes), "body": found["body"].strip(),
            "run_id": _run_id(agent.name, found), "parent": parent, "files": files}


# Edits


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str):
        raise Invalid(f"`{key}` must be a string")
    return value


def _push_flag(body: dict) -> bool:
    push = body.get("push", False)
    if not isinstance(push, bool):
        raise Invalid("`push` must be true or false")
    return push


def preview(agent: Agent, path: str, body: dict) -> dict:
    """POST /files/diff: what saving `text` would change; writes nothing."""
    entry = Scope(agent).entry(path)
    text = _text(body, "text")
    data = entry.real.read_bytes()
    lines = _diff_lines(difflib.unified_diff(_lines(data.decode("utf-8", "replace")),
                                             _lines(text), lineterm=""))
    changed = [line for line in lines if not line.startswith("@@")]
    return {"diff": lines, "added": sum(line.startswith("+") for line in changed),
            "removed": sum(line.startswith("-") for line in changed), "hash": _hash(data)}


def merge(agent: Agent, path: str, body: dict) -> dict:
    """POST /files/merge: the user's edits (from `base` to `text`) merged onto the file as it
    is now, with `git merge-file`; conflicts stay as standard markers."""
    entry = Scope(agent).entry(path)
    base, text = _text(body, "base"), _text(body, "text")
    current = entry.real.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name, data in (("yours", text.encode()), ("base", base.encode()),
                           ("saved", current)):
            (folder / name).write_bytes(data)
        result = _run(folder, "merge-file", "-p", "-L", "yours", "-L", "base", "-L", "saved",
                      "yours", "base", "saved")
    if not 0 <= result.returncode <= 127:
        raise Invalid(f"can't merge {path}: {_err(result) or 'git merge-file failed'}")
    return {"text": result.stdout.decode("utf-8", "replace"), "conflicts": result.returncode,
            "hash": _hash(current)}


def save(agent: Agent, path: str, body: dict) -> dict:
    """PUT /files: write the file and commit only it, if it hasn't changed since `base`."""
    entry = Scope(agent).entry(path)
    if not entry.editable:
        raise Invalid(f"{path} is linked from {entry.link}; edit it there" if entry.link
                      else f"{path} can't be edited")
    text = _text(body, "text")
    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        raise Invalid("`message` must be a non-empty string")
    base = _text(body, "base")
    push = _push_flag(body)
    data = text.encode("utf-8")
    if len(data) > MAX_TEXT:
        raise Invalid(f"`text` is over the {MAX_TEXT // (1024 * 1024)} MB limit")
    message = message.strip()
    if not message.startswith(f"{agent.name}: "):
        message = f"{agent.name}: {message}"
    with WRITING:
        current = entry.real.read_bytes()
        now = _hash(current)
        if now != base:
            raise Conflict(f"{path} changed since you opened it", hash=now,
                           changed_by=_last(entry))
        done = {"path": path, "hash": _hash(data), "commit": None, "pushed": False,
                "push_error": None}
        if data == current:
            return done
        if entry.repo is None:
            _write(entry.real, data)
            return done
        repo, rel = entry.repo, entry.rel()
        _wait_unlocked(repo)
        tracked = _run(repo, "ls-files", "--error-unmatch", "--", rel).returncode == 0
        _write(entry.real, data)
        try:
            if not tracked:
                _git_write(repo, "add", "--", rel)
            sha = _commit_files(repo, [message, TRAILER], [rel])
        except Refused:
            _write(entry.real, current)
            if not tracked:
                _run(repo, "reset", "-q", "--", rel)
            raise
        made = _log(repo, "-n1", sha, specs=[rel], merges=True)
        pushed, error = _push(repo) if push else (False, None)
        return {**done, "commit": _commit(made[0]) if made else None, "pushed": pushed,
                "push_error": error}


def _blob(repo: Path, rev: str | None, path: str) -> tuple[bytes, str] | None:
    """A file's bytes and mode at a commit, or None if it isn't there."""
    if rev is None:
        return None
    tree = _out(repo, "ls-tree", "-z", rev, "--", path)
    if not tree:
        return None
    mode = tree.split(" ", 1)[0]
    result = _run(repo, "cat-file", "blob", f"{rev}:{path}")
    return (result.stdout, mode) if result.returncode == 0 else None


def _binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def _reverse(repo: Path, sha: str, parent: str, path: str) -> tuple[bytes, str] | None | bool:
    """A file with `sha`'s change to it undone on top of HEAD: its bytes and mode, None to
    delete it, or False when later changes overlap."""
    before, after = _blob(repo, parent, path), _blob(repo, sha, path)
    now = _blob(repo, "HEAD", path)
    if after == now:
        return before
    if after and now and after[0] == now[0]:  # only its mode changed since
        return before if before is None else (before[0], now[1])
    if after is None or now is None or before is None:
        return False  # deleted then recreated, or added then changed or deleted
    if any(_binary(b[0]) or b[1] == "120000" for b in (before, after, now)):
        return False
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name, blob in (("now", now), ("after", after), ("before", before)):
            (folder / name).write_bytes(blob[0])
        result = _run(folder, "merge-file", "-p", "now", "after", "before")
    if result.returncode != 0:
        return False
    return result.stdout, now[1]


def _snapshot(file: Path) -> tuple | None:
    """What is at a path now (a symlink isn't followed), for `_restore`."""
    if file.is_symlink():
        return ("link", os.readlink(file))
    if file.is_file():
        return ("file", file.read_bytes(), file.stat().st_mode & 0o7777)
    return None


def _restore(file: Path, snapshot: tuple | None) -> None:
    if file.is_symlink() or (file.exists() and snapshot is None):
        file.unlink()
    if snapshot and snapshot[0] == "link":
        if file.exists():
            file.unlink()
        os.symlink(snapshot[1], file)
    elif snapshot:
        _write(file, snapshot[1])
        os.chmod(file, snapshot[2])


def _place(file: Path, data: bytes, mode: str) -> None:
    """Put a git blob at a path: a symlink for mode 120000, else a file."""
    file.parent.mkdir(parents=True, exist_ok=True)
    if mode == "120000":
        _restore(file, ("link", data.decode("utf-8", "surrogateescape")))
        return
    if file.is_symlink():
        file.unlink()
    _write(file, data)
    os.chmod(file, 0o755 if mode == "100755" else 0o644)


def revert(agent: Agent, sha: str, body: dict) -> dict:
    """POST /commits/<sha>/revert: a new commit undoing `sha`'s changes to the agent's files
    (or only `paths`). Redo is reverting the undo."""
    paths = body.get("paths")
    if paths is not None and (not isinstance(paths, list) or not paths
                              or not all(isinstance(p, str) for p in paths)):
        raise Invalid("`paths` must be a non-empty list of paths")
    reason = body.get("reason") or ""
    if not isinstance(reason, str):
        raise Invalid("`reason` must be a string")
    push = _push_flag(body)
    scope = Scope(agent)
    place, found, parent, changes = scope.find(sha)
    if place.linked:
        raise Invalid(f"{found['short']} is from {place.repo}, a linked repository; "
                      "undo it there")
    if not found["parents"]:
        raise Invalid(f"{found['short']} is the repository's first commit; it can't be undone")
    if len(found["parents"]) > 1:
        raise Invalid(f"{found['short']} is a merge commit; it can't be undone here")
    if paths is not None:
        shown = {place.show(c.path) for c in changes}
        unknown = [p for p in paths if p not in shown]
        if unknown:
            raise Invalid(f"{found['short']} didn't change {', '.join(unknown)}")
        changes = [c for c in changes if place.show(c.path) in paths]
    names = [place.show(c.path) for c in changes]
    files = sorted({p for c in changes for p in (c.old, c.new)})
    repo = place.repo
    subject = f"{agent.name}: undo “{found['subject']}” ({found['short']})"
    if paths is not None and len(paths) == 1:
        subject += f" in {paths[0]}"
    with WRITING:
        _wait_unlocked(repo)
        dirty = _out(repo, "status", "--porcelain", "-z", "--untracked-files=all", "--", *files)
        if dirty:
            loose = sorted({place.show(e[3:]) for e in dirty.split("\0")
                            if len(e) > 3 and e[2] == " "})
            raise Conflict(f"{', '.join(loose)} has uncommitted changes; save or discard them "
                           "first", files=loose)
        targets, overlap = {}, []
        for change in changes:
            for path in sorted({change.old, change.new}):
                target = _reverse(repo, found["sha"], parent, path)
                if target is False:
                    overlap.append(place.show(change.path))
                targets[path] = target
        if overlap:
            overlap = sorted(set(overlap))
            raise Conflict(f"Later changes to {', '.join(overlap)} overlap this one; edit the "
                           "file instead", files=overlap)
        originals = {p: _snapshot(repo / p) for p in files}
        try:
            for path, target in targets.items():
                if target is None:
                    _restore(repo / path, None)
                else:
                    _place(repo / path, *target)
            _git_write(repo, "add", "-A", "--", *files)
            paragraphs = [subject, *([reason.strip()] if reason.strip() else []), TRAILER]
            new = _commit_files(repo, paragraphs, files)
        except Refused:  # put the files and the index back as they were (HEAD's)
            for path, snapshot in originals.items():
                _restore(repo / path, snapshot)
            try:
                _git_write(repo, "reset", "-q", "--", *files)
            except Refused:
                pass
            raise
        made = _log(repo, "-n1", new, specs=files, merges=True)
        pushed, error = _push(repo) if push else (False, None)
    return {"commit": _commit(made[0]) if made else None, "reverted": found["sha"],
            "files": names, "pushed": pushed, "push_error": error}
