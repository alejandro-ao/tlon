"""Context files' history, diffs, edits and undo, read from git, for `tlon serve`.

An agent's context files and skills usually live in one git repository shared by many agents
(the tlon home): its USER.md is a symlink to the shared root file, and a skill can be a symlink
to another repository. Reads follow symlinks to the real files.

Edits and undos never touch the shared index while they build their commit: the commit is made
in a temporary index (`read-tree HEAD`, the new blobs, `write-tree`, `commit-tree`), and HEAD
moves with `update-ref <new> <old>`, which fails if anyone committed meanwhile. Only then are the
changed files written and their index entries reset to the new HEAD, so other agents' staged or
unstaged work in the same repository is never committed or disturbed. Every commit carries an
`Edited-in: tlon-app` trailer. See docs/reference/api.md for the JSON.
"""

import difflib
import functools
import hashlib
import os
import re
import select
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tlon import runs
from tlon.manifest import Agent
from tlon.threads import _hunks

TRAILER = "Edited-in: tlon-app"
LOCK_TIMEOUT = 10.0  # seconds a write may wait, in all, for another git process's locks
LOCK_POLL = 0.1
GIT_TIMEOUT = 60.0  # seconds any one git command may take before it's killed
PUSH_TIMEOUT = 60.0
DIFF_LINES = 4000  # diff lines a commit's file shows before `diff_truncated`
MAX_TEXT = 1024 * 1024
RUN_LIMIT = timedelta(hours=12)  # how long a run with no recorded end can own commits
SHA = re.compile(r"^[0-9a-fA-F]{4,40}$")
YOU = re.compile(rf"(?m)^{re.escape(TRAILER)}\s*$")
# One commit: \x1e, then fields split by \x1f, then (with --numstat -z) its file stats.
LOG = "%x1e%H%x1f%h%x1f%cI%x1f%aI%x1f%P%x1f%s%x1f%b%x1f"
# Operations that leave a repository half-way; saving or undoing waits until they're done.
IN_PROGRESS = {"rebase-merge": "rebase", "rebase-apply": "rebase", "MERGE_HEAD": "merge",
               "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert"}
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


def _env(extra: dict | None = None) -> dict:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
            **(extra or {})}


def _start(cwd: Path, args: tuple, env: dict | None, stdin) -> subprocess.Popen:
    """git in its own process group (so a timeout can kill it and anything it started).
    Paths are literal (check-ignore refuses that flag: it matches each path as given)."""
    literal = [] if args[:1] == ("check-ignore",) else ["--literal-pathspecs"]
    return subprocess.Popen(["git", *literal, *args], cwd=cwd, env=_env(env),
                            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:  # it just ended
        pass
    proc.communicate()


def _run(cwd: Path, *args: str, data: bytes | None = None, env: dict | None = None,
         timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
    """Run git; never reads the terminal, never waits longer than `timeout` (then Failed)."""
    try:
        proc = _start(cwd, args, env, subprocess.DEVNULL if data is None else subprocess.PIPE)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, b"", b"git isn't installed")
    try:
        out, err = proc.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        raise Failed(f"git {args[0]} took over {timeout:g}s in {cwd}, so it was stopped") \
            from None
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def _out(cwd: Path, *args: str) -> str | None:
    """stdout of a git command whose failure is an answer (not a repository, no such rev)."""
    result = _run(cwd, *args)
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None


def _err(result: subprocess.CompletedProcess) -> str:
    parts = [result.stderr.decode("utf-8", "replace").strip(),
             result.stdout.decode("utf-8", "replace").strip()]
    return "\n".join(p for p in parts if p)[-2000:]


def _failed(cwd: Path, args: tuple, result: subprocess.CompletedProcess) -> Failed:
    return Failed(f"git {args[0]} failed in {cwd}: {_err(result) or f'exit {result.returncode}'}")


def _must(cwd: Path, *args: str, data: bytes | None = None, env: dict | None = None) -> str:
    """stdout of a git command that has to work."""
    result = _run(cwd, *args, data=data, env=env)
    if result.returncode:
        raise _failed(cwd, args, result)
    return result.stdout.decode("utf-8", "replace")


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


def _parse_commit(chunk: str, stats: bool) -> dict:
    head, _, rest = chunk.rpartition("\x1f")
    sha, short, date, authored, parents, subject, body = head.split("\x1f", 6)
    return {"sha": sha, "short": short, "date": date, "authored": authored,
            "parents": parents.split(), "subject": subject, "body": body,
            "files": _numstat(rest) if stats else []}


def _log(repo: Path, *args: str, specs: list[str] | tuple[str, ...] = (), merges: bool = False,
         stats: bool = True, keep: Callable[[dict], bool] | None = None,
         limit: int | None = None, timeout: float = GIT_TIMEOUT) -> list[dict]:
    """Commits from one streamed `git log`, newest first, each with its files' line counts
    (only the files `specs` match). With `keep` and `limit` it stops reading, and stops git,
    as soon as it has `limit` commits that `keep` accepts. A repository without commits has
    none; any other failure is an error."""
    flags = ["-z", "-M", f"--format={LOG}"]
    if stats:
        flags.append("--numstat")
    if not merges:
        flags.append("--no-merges")
    cmd = ("log", *flags, *args, "--", *specs)
    proc = _start(repo, cmd, None, subprocess.DEVNULL)
    found: list[dict] = []
    buffer = b""
    deadline = time.monotonic() + timeout
    try:
        fd = proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Failed(f"git log took over {timeout:g}s in {repo}, so it was stopped")
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                continue
            chunk = os.read(fd, 1 << 16)
            parts = (buffer + chunk).split(b"\x1e")
            buffer = parts.pop() if chunk else b""
            for part in [p for p in parts if p]:
                commit = _parse_commit(part.decode("utf-8", "replace"), stats)
                if keep is None or keep(commit):
                    found.append(commit)
                    if limit is not None and len(found) >= limit:
                        return found
            if not chunk:
                break
        err = proc.stderr.read()
        if proc.wait() != 0:
            result = subprocess.CompletedProcess(cmd, proc.returncode, b"", err)
            if b"does not have any commits yet" in err:
                return []
            raise _failed(repo, cmd, result)
        return found
    finally:
        if proc.poll() is None:
            _kill(proc)
        else:
            proc.stdout.close()
            proc.stderr.close()


def _by(commit: dict) -> str:
    if commit["subject"].startswith("DREAM("):
        return "dream"
    return "you" if YOU.search(commit["body"]) else "agent"


def title(subject: str, name: str) -> str:
    """A commit's subject without the agent's own `<name>: ` or `DREAM(<name>): ` prefix
    (another agent's prefix stays)."""
    for prefix in (f"{name}: ", f"DREAM({name}): "):
        if subject.startswith(prefix):
            return subject[len(prefix):]
    return subject


def _commit(commit: dict, files: list[Change] | None = None, name: str = "") -> dict:
    """The Commit object: its line counts are those of `files` (by default the ones the log
    reported for its pathspecs); `title` drops agent `name`'s prefix."""
    files = commit["files"] if files is None else files
    return {"sha": commit["sha"], "short": commit["short"], "date": commit["date"],
            "subject": commit["subject"], "title": title(commit["subject"], name),
            "by": _by(commit),
            "added": sum(f.added for f in files), "removed": sum(f.removed for f in files)}


def _brief(commit: dict, name: str = "") -> dict:
    return {k: v for k, v in _commit(commit, [], name).items() if k not in ("added", "removed")}


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _lines(text: str) -> list[str]:
    """Lines with their newline kept, so a missing newline at the end counts as a change."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _diff_lines(lines) -> list[str]:
    """Unified-diff lines from the first `@@` on, without `\\ No newline` notes."""
    return [line for line in _hunks(lines) if not line.startswith("\\")]


def _write(file: Path, data: bytes, scratch: Path | None = None) -> None:
    """Replace a file's bytes atomically, keeping its mode. The temporary file goes in
    `scratch` (the repository's git folder) when it's on the same disk, else next to it."""
    mode = file.stat().st_mode & 0o7777 if file.exists() else 0o644
    for folder in ([scratch] if scratch else []) + [file.parent]:
        tmp = folder / f".tlon-write-{uuid.uuid4().hex}"
        try:
            tmp.write_bytes(data)
            os.chmod(tmp, mode)
            os.replace(tmp, file)
            return
        except OSError:
            tmp.unlink(missing_ok=True)
            if folder == file.parent:
                raise


# Writing commits safely in a shared repository


class Deadline:
    """One request's budget for waiting on other git processes' locks."""

    def __init__(self, seconds: float | None = None):
        self.end = time.monotonic() + (LOCK_TIMEOUT if seconds is None else seconds)

    def left(self) -> float:
        return self.end - time.monotonic()


def _busy(repo: Path) -> Busy:
    return Busy(f"another git process is using {repo} (index.lock); try again in a moment")


def _git_path(repo: Path, name: str) -> Path:
    found = _must(repo, "rev-parse", "--git-path", name).strip()
    return repo / found  # an absolute path stays as it is


def _wait_unlocked(repo: Path, deadline: Deadline) -> None:
    """Wait for another git process to release the index; never delete its lock."""
    lock = _git_path(repo, "index.lock")
    while lock.exists():
        if deadline.left() <= 0:
            raise _busy(repo)
        time.sleep(LOCK_POLL)


def _ready(repo: Path) -> str:
    """HEAD's commit, if the repository is on a branch with nothing half-done; else 409."""
    if _run(repo, "symbolic-ref", "-q", "HEAD").returncode != 0:
        raise Conflict(f"{repo} is on a detached HEAD (a rebase or checkout?); try again once "
                       "it's back on a branch", reason="repo_busy")
    for name, what in IN_PROGRESS.items():
        if _git_path(repo, name).exists():
            raise Conflict(f"a {what} is in progress in {repo}; try again once it's done",
                           reason="repo_busy")
    head = _out(repo, "rev-parse", "--verify", "-q", "HEAD")
    if not head:
        raise Conflict(f"{repo} has no commits yet", reason="repo_busy")
    return head.strip()


def _behind_symlink(repo: Path, path: str) -> bool:
    """True if writing `path` would go through a symlinked folder (perhaps out of the
    repository): every folder on the way must be a real folder inside it."""
    folder = repo
    for part in Path(path).parts[:-1]:
        folder = folder / part
        if folder.is_symlink():
            return True
        if not folder.exists():
            break
        if not folder.is_dir() or os.path.realpath(folder) != str(folder):
            return True
    return False


def _blob(repo: Path, rev: str | None, path: str) -> tuple[bytes, str] | None:
    """A file's bytes and mode at a commit, or None if it isn't there."""
    if rev is None:
        return None
    tree = _must(repo, "ls-tree", "-z", rev, "--", path)
    if not tree:
        return None
    mode, kind, _ = tree.split(" ", 2)
    if kind != "blob":
        return None
    result = _run(repo, "cat-file", "blob", f"{rev}:{path}")
    if result.returncode:
        raise _failed(repo, ("cat-file",), result)
    return result.stdout, mode


def _commit_tree(repo: Path, head: str, writes: dict[str, tuple[bytes, str] | None],
                 paragraphs: list[str]) -> str | None:
    """A commit on top of `head` with these files changed (None deletes one), built in a
    temporary index so the repository's own index isn't touched; None if it changes
    nothing."""
    gitdir = Path(_must(repo, "rev-parse", "--absolute-git-dir").strip())
    index = gitdir / f"tlon-index-{uuid.uuid4().hex}"
    env = {"GIT_INDEX_FILE": str(index)}
    try:
        _must(repo, "read-tree", head, env=env)
        for path, target in writes.items():
            if target is None:
                _must(repo, "update-index", "--force-remove", "--", path, env=env)
                continue
            blob = _must(repo, "hash-object", "-w", "--stdin", data=target[0]).strip()
            _must(repo, "update-index", "--add", "--cacheinfo", f"{target[1]},{blob},{path}",
                  env=env)
        tree = _must(repo, "write-tree", env=env).strip()
    finally:
        index.unlink(missing_ok=True)
        Path(f"{index}.lock").unlink(missing_ok=True)
    if tree == _must(repo, "rev-parse", f"{head}^{{tree}}").strip():
        return None
    args = ["commit-tree", tree, "-p", head]
    for paragraph in paragraphs:
        args += ["-m", paragraph]
    return _must(repo, *args).strip()


def _advance(repo: Path, new: str, old: str, deadline: Deadline) -> None:
    """Move HEAD's branch from `old` to `new`; 409 if it moved meanwhile."""
    while True:
        result = _run(repo, "update-ref", "-m", "tlon-app: commit", "HEAD", new, old)
        if result.returncode == 0:
            return
        err = _err(result)
        if "but expected" in err or "is at " in err:
            raise Conflict("the repository changed while saving; try again", reason="repo_moved")
        if ".lock" not in err:
            raise _failed(repo, ("update-ref",), result)
        if deadline.left() <= 0:
            raise _busy(repo)
        time.sleep(LOCK_POLL)


def _put(repo: Path, path: str, target: tuple[bytes, str] | None) -> None:
    """Make the working tree's `path` match a blob (a symlink for mode 120000), or remove
    it."""
    file = repo / path
    if target is None:
        if file.is_symlink() or file.is_file():
            file.unlink()
        return
    data, mode = target
    file.parent.mkdir(parents=True, exist_ok=True)  # checked: inside the repository
    if mode == "120000":
        if file.is_symlink() or file.exists():
            file.unlink()
        os.symlink(data.decode("utf-8", "surrogateescape"), file)
        return
    if file.is_symlink():
        file.unlink()
    old = file.stat().st_mode & 0o7777 if file.is_file() else None
    gitdir = Path(_must(repo, "rev-parse", "--absolute-git-dir").strip())
    _write(file, data, gitdir)
    if old is None or bool(old & 0o100) != (mode == "100755"):  # else keep its own mode
        os.chmod(file, 0o755 if mode == "100755" else 0o644)


def _land(repo: Path, head: str, new: str, writes: dict[str, tuple[bytes, str] | None],
          deadline: Deadline, still: Callable[[], None]) -> None:
    """Publish a commit made by `_commit_tree`: wait for the index, check `still` (nothing
    changed on disk meanwhile), move HEAD, then write the files and point just their index
    entries at the new HEAD."""
    _wait_unlocked(repo, deadline)
    still()
    _advance(repo, new, head, deadline)
    for path, target in writes.items():
        _put(repo, path, target)
    grace = Deadline(max(deadline.left(), 2.0))  # the commit is in; try to tidy the index
    while True:
        result = _run(repo, "reset", "-q", "--", *writes)
        if result.returncode == 0 or ".lock" not in _err(result) or grace.left() <= 0:
            return  # a stale entry only looks like a change to git status; nothing is lost
        time.sleep(LOCK_POLL)


def _push(repo: Path) -> tuple[bool, str | None]:
    """`git push`, without pulling first, never asking for a password or host key; the error
    is the end of git's message. A branch that tracks no remote isn't pushed, and that's no
    error (as `home.push` does): `(False, None)`."""
    if _run(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
            ).returncode != 0:
        return False, None
    env = {}
    if not os.environ.get("GIT_SSH_COMMAND") and not os.environ.get("GIT_SSH") \
            and not _out(repo, "config", "--get", "core.sshCommand"):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    try:
        result = _run(repo, "push", "-q", env=env, timeout=PUSH_TIMEOUT)
    except Failed:
        return False, f"git push took over {PUSH_TIMEOUT:g}s, so it was stopped"
    if result.returncode == 0:
        return True, None
    lines = _err(result).splitlines()
    return False, ("\n".join(lines[-5:])[-500:] or "git push failed")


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

    @functools.cached_property
    def editable(self) -> bool:
        """Not linked from another repository, and text tlon can save without changing other
        bytes (UTF-8)."""
        return self.link is None and self.real.is_file() and _utf8(self.real.read_bytes())

    def rel(self, path: Path | None = None) -> str | None:
        if self.repo is None:
            return None
        return (path or self.real).relative_to(self.repo).as_posix()


def tilde(path: str) -> str:
    """An absolute path as an answer may show it: `~/…` under the home folder, else its
    name."""
    home = str(Path.home())
    if path == home or path.startswith(home.rstrip("/") + "/"):
        return "~" + path[len(home.rstrip("/")):]
    return os.path.basename(path)


def _realpath(path: str) -> str | None:
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):  # a NUL byte, a link loop
        return None


class ContextFiles:
    """Which files are the agent's context, by the path a tool call names (relative to its
    folder, or absolute), by the same rule as `Scope`: its context files (`agent.loaded`,
    following their links, like the shared USER.md) and the files in its skills, a skill being
    a folder of its skills folder with a SKILL.md. A file is in a skill when its real path is in
    the skill folder's real path, so a link inside a skill that leads elsewhere isn't. Cheap
    (no git), for every thread read and live chat event."""

    def __init__(self, agent: Agent):
        self.root = agent.path
        self.real_root = _realpath(str(agent.path)) or str(agent.path)
        self.loaded: dict[str, str] = {}  # real path -> the path agent.toml gives (absolute)
        self.lexical: set[str] = set()
        for file in agent.loaded:
            lexical = os.path.normpath(file)
            self.lexical.add(lexical)
            self.loaded[_realpath(lexical) or lexical] = lexical
        self.units: dict[str, tuple[str, str]] = {}  # name -> (folder as listed, real folder)
        try:
            folders = sorted(agent.skills.iterdir()) if agent.skills else []
        except OSError:  # not a folder, or unreadable
            folders = []
        for folder in folders:
            if (folder / "SKILL.md").is_file():
                real = _realpath(str(folder))
                if real:
                    self.units[folder.name] = (os.path.normpath(folder), real)

    def _abs(self, path: str) -> str | None:
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        if path == "~" or path.startswith("~/"):
            path = str(Path.home()) + path[1:]
        return os.path.normpath(path if os.path.isabs(path) else self.root / path)

    def loaded_file(self, path: str) -> str | None:
        """The context file `path` names (as agent.toml gives it), if it names one."""
        lexical = self._abs(path)
        if lexical is None:
            return None
        if lexical in self.lexical:
            return lexical
        return self.loaded.get(_realpath(lexical) or "")

    def skill(self, path: str) -> str | None:
        """The name of the skill whose folder `path` really is in, if it is in one."""
        lexical = self._abs(path)
        real = _realpath(lexical) if lexical else None
        if real is None:
            return None
        for name, (_, unit) in self.units.items():
            if real != unit and real.startswith(unit.rstrip("/") + "/"):
                return name
        return None

    def __contains__(self, path: str) -> bool:
        return self.loaded_file(path) is not None or self.skill(path) is not None

    def real(self, path: str) -> str | None:
        """The real file a context path leads to (None if it isn't one)."""
        if path not in self:
            return None
        return _realpath(self._abs(path))

    def protected(self, path: str) -> bool:
        """A file whose loss leaves the agent broken: a context file or a skill's SKILL.md."""
        if self.loaded_file(path):
            return True
        name = self.skill(path)
        return bool(name) and self.real(path) == os.path.join(self.units[name][1], "SKILL.md")

    def key(self, path: str) -> str | None:
        """One name per file: relative to the agent's folder when it's in it (`./a` and the
        absolute path are `a`), a context file as agent.toml lists it, a skill file through
        the skills folder; else its absolute path."""
        lexical = self._abs(path)
        if lexical is None:
            return None
        for base in {os.path.normpath(self.root), self.real_root}:
            if lexical == base or lexical.startswith(base.rstrip("/") + "/"):
                return os.path.relpath(lexical, base).replace(os.sep, "/")
        listed = self.loaded_file(lexical)
        if listed:
            return self._rel(listed)
        name = self.skill(lexical)
        if name:
            folder, unit = self.units[name]
            return self._rel(os.path.join(folder, os.path.relpath(_realpath(lexical), unit)))
        return lexical

    def _rel(self, path: str) -> str:
        root = os.path.normpath(self.root)
        if path.startswith(root.rstrip("/") + "/"):
            return os.path.relpath(path, root).replace(os.sep, "/")
        return path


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
        for file in agent.loaded:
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

    def _context_specs(self) -> list[str]:
        """Pathspecs of the agent's context files and skill folders in its own repository."""
        inside = [e for e in self.entries.values() if e.link is None and e.repo == self.repo]
        files = {e.rel() for e in inside if e.kind == "context"}
        units = {e.rel(e.unit) for e in inside if e.kind == "skill"} - {"."}
        return sorted(files | units)

    def commits(self, limit: int, by: str | None = None,
                context_only: bool = False) -> list[dict]:
        """The newest `limit` commits that touch the agent's files (made `by` someone; with
        `context_only`, only its context files and skills, by pathspec), from one `git log`
        that stops as soon as it has them."""
        place = self.own()
        if place is None:
            return []
        specs = self._context_specs() if context_only else place.specs
        if not specs:
            return []
        # A grep only narrows the walk (it matches any line); `_by` decides.
        hint = {"dream": ["--basic-regexp", "--grep=^DREAM("],
                "you": ["--basic-regexp", f"--grep=^{TRAILER}"]}.get(by or "", [])
        found = _log(place.repo, *hint, specs=specs, limit=limit,
                     keep=None if by is None else lambda c: _by(c) == by)
        return [{**_commit(c, name=self.agent.name),
                 "files": [{"path": place.show(f.path), "added": f.added, "removed": f.removed}
                           for f in c["files"]]}
                for c in found]


def _changes(repo: Path, sha: str, parent: str | None, specs: list[str]) -> list[Change]:
    """What a commit changed in `specs`, compared with its first parent."""
    trees = [parent, sha] if parent else ["--root", sha]
    common = ["diff-tree", "-r", "-z", "-M", "--no-commit-id"]
    names = _must(repo, *common, "--name-status", *trees, "--", *specs)
    counts = {c.new: c for c in _numstat(_must(repo, *common, "--numstat", *trees, "--",
                                               *specs))}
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
    text = _must(repo, "diff-tree", "-p", "-M", "--no-commit-id", *trees, "--", *paths)
    return _diff_lines(text.splitlines())


def _history(entry: Entry, limit: int, name: str = "") -> list[dict]:
    if entry.repo is None:
        return []
    return [_commit(c, name=name)
            for c in _log(entry.repo, f"-n{limit}", "--follow", specs=[entry.rel()])]


def _last(entry: Entry, name: str = "") -> dict | None:
    found = _history(entry, 1, name)
    return found[0] if found else None


def _since(repo: Path, sha: str, path: str, name: str = "") -> list[dict]:
    return [_brief(c, name) for c in _log(repo, f"{sha}..HEAD", specs=[path], stats=False)]


def _parse(stamp: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _run_id(agent: str, commit: dict) -> str | None:
    """The agent's run whose start..end contains the commit's date (best effort). Commits
    made from an app (`by: you`) belong to no run."""
    if _by(commit) == "you":
        return None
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
    """GET /files: one context file or SKILL.md, with its hash and whether it can be edited.
    A file that isn't UTF-8 is shown with replacement characters and can't be edited."""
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
                      "repo": str(entry.repo) if entry.repo else None,
                      "last": _last(entry, agent.name)})
    dream = scope.commits(1, "dream")
    return {"files": files, "last_dream": dream[0] if dream else None,
            "git": scope.repo is not None}


def history(agent: Agent, path: str, limit: int) -> dict:
    """GET /history: the commits that changed one file, newest first, across renames."""
    entry = Scope(agent).entry(path)
    return {"path": path, "commits": _history(entry, limit, agent.name)}


def commits(agent: Agent, limit: int, by: str | None = None,
            context_only: bool = False) -> dict:
    """GET /commits: commits that touch the agent's files (or, with `context_only`, its
    context files and skills), newest first."""
    if by not in (None, "dream", "you", "agent"):
        raise Invalid("`by` must be dream, you or agent")
    return {"commits": Scope(agent).commits(limit, by, context_only)}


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
                      "changed_since": _since(place.repo, found["sha"], change.path,
                                                        agent.name)})
    return {**_commit(found, changes, agent.name), "body": found["body"].strip(),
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
    """POST /files/diff: what saving `text` would change; writes nothing. A change to the
    newline at the end counts, as it does when saving."""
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


def _uncommitted(path: str) -> Conflict:
    return Conflict(f"{path} has uncommitted changes (the agent may be writing it); try again "
                    "after it commits", reason="uncommitted", files=[path])


def _dirty(repo: Path, rel: str) -> bool:
    """The file differs from HEAD on disk or in the index, or git doesn't track it."""
    for args in (("diff", "--quiet", "HEAD", "--", rel), ("diff", "--cached", "--quiet", "--",
                                                          rel)):
        result = _run(repo, *args)
        if result.returncode not in (0, 1):
            raise _failed(repo, args, result)
        if result.returncode == 1:
            return True
    return _run(repo, "ls-files", "--error-unmatch", "--", rel).returncode != 0


def save(agent: Agent, path: str, body: dict) -> dict:
    """PUT /files: write the file and commit only it, if it hasn't changed since `base`."""
    entry = Scope(agent).entry(path)
    if not entry.editable:
        if entry.link:
            raise Invalid(f"{path} is linked from {entry.link}; edit it there")
        raise Invalid(f"{path} isn't UTF-8 text, so it can't be edited here; use an editor")
    return save_file(agent, path, entry.real, entry.repo, body)


def save_file(agent: Agent, path: str, real: Path, repo: Path | None, body: dict) -> dict:
    """Write `real` (named `path` in answers) and commit only it in `repo` (the repository
    it's in, if any), if it hasn't changed since `base`."""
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
    rel = real.relative_to(repo).as_posix() if repo else None
    deadline = Deadline()
    with WRITING:
        current = real.read_bytes()
        now = _hash(current)
        if now != base:
            last = _log(repo, "-n1", "--follow", specs=[rel]) if repo and rel else []
            raise Conflict(f"{path} changed since you opened it", reason="changed", hash=now,
                           changed_by=_commit(last[0], name=agent.name) if last else None)
        done = {"path": path, "hash": _hash(data), "commit": None, "pushed": False,
                "push_error": None}
        if data == current:
            return done
        if repo is None or rel is None \
                or _run(repo, "check-ignore", "-q", "--", rel).returncode == 0:
            _write(real, data)  # not in git: nothing to commit
            return done
        head = _ready(repo)
        if _dirty(repo, rel):
            raise _uncommitted(path)
        if _behind_symlink(repo, rel):
            raise Conflict(f"{path} is now behind a symlink; can't save it here",
                           reason="symlink", files=[path])
        mode = (_blob(repo, head, rel) or (b"", "100644"))[1]
        writes = {rel: (data, mode)}
        new = _commit_tree(repo, head, writes, [message, TRAILER])
        if new is None:
            return done

        def still() -> None:
            if real.read_bytes() != current or _dirty(repo, rel):
                raise _uncommitted(path)

        _land(repo, head, new, writes, deadline, still)
        made = _log(repo, "-n1", new, specs=[rel], merges=True)
    pushed, error = _push(repo) if push else (False, None)
    return {**done, "commit": _commit(made[0], name=agent.name) if made else None,
            "pushed": pushed,
            "push_error": error}


def undo_change(agent: Agent, file: Path, path: str, before: str | None, after: str,
                message: str, undo_of: str, push: bool = False) -> dict:
    """POST /threads/<id>/files/undo: put back one context file as it was before a chat's
    change (`before` → `after`), keeping later changes (a 3-way merge), and commit only it,
    the way saves are committed, with an `Undo-of: <undo_of>` trailer. `file` is the real
    file (no link); `before` None means the change created it: undoing it deletes it. `path`
    is the file as errors may name it. 409 `already_undone` while an earlier undo of the same
    change (`undo_of`) stands (not reverted)."""
    deadline = Deadline()
    with WRITING:
        repo = _toplevel(file.parent)
        rel = file.relative_to(repo).as_posix() if repo and file.is_relative_to(repo) else None
        tracked = repo is not None and rel is not None \
            and _run(repo, "check-ignore", "-q", "--", rel).returncode != 0
        if tracked and _undo_stands(repo, rel, undo_of):
            raise Conflict(f"that change to {path} is already undone", reason="already_undone",
                           files=[path])
        try:
            current = file.read_bytes()
        except FileNotFoundError:
            current = None
        except OSError:
            raise Failed(f"couldn't read {path}") from None
        target = _undone(current, before, after, path)
        if target == current:
            raise Conflict(f"{path} is already as it was before that change",
                           reason="already_undone", files=[path])
        done = {"sha": None, "short": None, "path": path, "pushed": False, "push_error": None}
        if not tracked:
            _put_plain(file, target, path)
            return {**done, "note": f"{path} isn't in a git repository (or git ignores it), so "
                                    "tlon put it back without a commit; there's no redo"}
        if repo != _toplevel(agent.path):
            raise Invalid(f"{path} is in another repository; undo it there", reason="linked")
        head = _ready(repo)
        if _dirty(repo, rel):
            raise _uncommitted(path)
        if _behind_symlink(repo, rel):
            raise Conflict(f"{path} is now behind a symlink; can't undo it here",
                           reason="symlink", files=[path])
        mode = (_blob(repo, head, rel) or (b"", "100644"))[1]
        writes = {rel: None if target is None else (target, mode)}
        new = _commit_tree(repo, head, writes, [message, f"Undo-of: {undo_of}\n{TRAILER}"])
        if new is None:
            raise Conflict(f"{path} is already as it was before that change",
                           reason="already_undone", files=[path])

        def still() -> None:
            try:
                now = file.read_bytes()
            except FileNotFoundError:
                now = None
            if now != current or _dirty(repo, rel):
                raise _uncommitted(path)

        _land(repo, head, new, writes, deadline, still)
        made = _log(repo, "-n1", new, specs=[rel], merges=True, stats=False)
    pushed, error = _push(repo) if push else (False, None)
    commit = made[0] if made else {"sha": new, "short": new[:7]}
    return {**done, "sha": commit["sha"], "short": commit["short"], "pushed": pushed,
            "push_error": error}


def tracked(file: Path) -> bool:
    """The file is in a git repository, and git doesn't ignore it."""
    repo = _toplevel(file.parent)
    if repo is None or not file.is_relative_to(repo):
        return False
    rel = file.relative_to(repo).as_posix()
    return _run(repo, "check-ignore", "-q", "--", rel).returncode != 0


def undone(file: Path, undo_of: str) -> bool:
    """An undo of `undo_of` (`<session>/<turn>/<path>`) stands in the file's repository."""
    repo = _toplevel(file.parent) if file.parent.is_dir() else None
    if repo is None or not file.is_relative_to(repo):
        return False
    return _undo_stands(repo, file.relative_to(repo).as_posix(), undo_of)


def _trailer_lines(commit: dict) -> list[str]:
    return [line.strip() for line in commit["body"].splitlines()]


def _undo_stands(repo: Path, rel: str, undo_of: str) -> bool:
    """An undo commit for `undo_of` that no later commit reverted (a redo: tlon's, with a
    `Reverts:` trailer, or `git revert`'s)."""
    line = f"Undo-of: {undo_of}"
    for commit in _log(repo, "-F", f"--grep={line}", specs=[rel], stats=False):
        if line not in _trailer_lines(commit):
            continue
        marks = {f"Reverts: {commit['sha']}", f"This reverts commit {commit['sha']}."}
        if not any(marks & set(_trailer_lines(c))
                   for c in _log(repo, "-F", f"--grep={commit['sha']}", specs=[rel],
                                 stats=False)):
            return True
    return False


def _undone(current: bytes | None, before: str | None, after: str, path: str) -> bytes | None:
    """The file with a change from `before` to `after` taken out of `current`: `before` if
    nothing changed since, else a 3-way merge; Conflict if later changes overlap it."""
    after_data = after.encode("utf-8")
    before_data = None if before is None else before.encode("utf-8")
    if current == after_data:
        return before_data
    if current is None or before_data is None:
        raise Conflict(f"{path} changed since; undo it from Context and skills",
                       reason="conflict", files=[path])
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name, data in (("current", current), ("after", after_data),
                           ("before", before_data)):
            (folder / name).write_bytes(data)
        result = _run(folder, "merge-file", "-p", "current", "after", "before")
    if result.returncode != 0:
        raise Conflict(f"{path} changed since in the same lines; undo it from Context and "
                       "skills", reason="conflict", files=[path])
    return result.stdout


def _put_plain(file: Path, data: bytes | None, path: str) -> None:
    """Write (or remove) a file outside git; never through a link."""
    if file.is_symlink() or os.path.realpath(file) != str(file):
        raise Conflict(f"{path} is behind a link; can't undo it here", reason="symlink",
                       files=[path])
    if data is None:
        file.unlink(missing_ok=True)
    else:
        _write(file, data)


def _binary(data: bytes) -> bool:
    return b"\0" in data[:8000]


def _reverse(repo: Path, sha: str, parent: str, path: str, head: str):
    """A file with `sha`'s change to it undone on top of HEAD: its (bytes, mode), None to
    delete it, or False when later changes overlap."""
    before, after = _blob(repo, parent, path), _blob(repo, sha, path)
    now = _blob(repo, head, path)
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


def _loose(repo: Path, files: list[str], place: Place) -> list[str]:
    """Which of these files have uncommitted changes (or untracked files in their place)."""
    args = ("status", "--porcelain", "-z", "--untracked-files=all", "--", *files)
    result = _run(repo, *args)
    if result.returncode:
        raise _failed(repo, args, result)
    entries = result.stdout.decode("utf-8", "replace").split("\0")
    return sorted({place.show(e[3:]) for e in entries if len(e) > 3 and e[2] == " "})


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
    short, repo = found["short"], place.repo
    if place.linked:
        raise Invalid(f"{short} is from {repo}, a linked repository; undo it there")
    if not found["parents"]:
        raise Invalid(f"{short} is the repository's first commit; it can't be undone")
    if len(found["parents"]) > 1:
        raise Invalid(f"{short} is a merge commit; it can't be undone here")
    ancestor = _run(repo, "merge-base", "--is-ancestor", found["sha"], "HEAD")
    if ancestor.returncode == 1:
        raise Invalid(f"{short} isn't in the current branch's history; it can't be undone here")
    if ancestor.returncode:
        raise _failed(repo, ("merge-base",), ancestor)
    if paths is not None:
        shown = {place.show(c.path) for c in changes}
        unknown = [p for p in paths if p not in shown]
        if unknown:
            raise Invalid(f"{short} didn't change {', '.join(unknown)}")
        changes = [c for c in changes if place.show(c.path) in paths]
    names = [place.show(c.path) for c in changes]
    files = sorted({p for c in changes for p in (c.old, c.new)})
    subject = f"{agent.name}: undo “{found['subject']}” ({short})"
    if paths is not None and len(paths) == 1:
        subject += f" in {paths[0]}"
    paragraphs = [subject, *([reason.strip()] if reason.strip() else []),
                  f"Reverts: {found['sha']}\n{TRAILER}"]
    deadline = Deadline()
    with WRITING:
        head = _ready(repo)
        loose = _loose(repo, files, place)
        if loose:
            raise Conflict(f"{', '.join(loose)} has uncommitted changes; save or discard them "
                           "first", reason="uncommitted", files=loose)
        writes, overlap = {}, []
        for change in changes:
            for path in sorted({change.old, change.new}):
                target = _reverse(repo, found["sha"], parent, path, head)
                if target is False:
                    overlap.append(place.show(change.path))
                writes[path] = target
        if overlap:
            overlap = sorted(set(overlap))
            raise Conflict(f"Later changes to {', '.join(overlap)} overlap this one; edit the "
                           "file instead", reason="overlap", files=overlap)
        if all(target == _blob(repo, head, path) for path, target in writes.items()):
            raise Conflict(f"{short} is already undone in {', '.join(names)}",
                           reason="already_undone", files=names)
        behind = sorted({place.show(p) for p in writes if _behind_symlink(repo, p)})
        if behind:
            raise Conflict(f"{', '.join(behind)} is now behind a symlink; can't undo here",
                           reason="symlink", files=behind)
        new = _commit_tree(repo, head, writes, paragraphs)
        if new is None:
            raise Conflict(f"{short} is already undone in {', '.join(names)}",
                           reason="already_undone", files=names)

        def still() -> None:
            moved = _loose(repo, files, place)
            if moved:
                raise Conflict(f"{', '.join(moved)} has uncommitted changes; save or discard "
                               "them first", reason="uncommitted", files=moved)

        _land(repo, head, new, writes, deadline, still)
        made = _log(repo, "-n1", new, specs=files, merges=True)
    pushed, error = _push(repo) if push else (False, None)
    return {"commit": _commit(made[0], name=agent.name) if made else None,
            "reverted": found["sha"],
            "files": names, "pushed": pushed, "push_error": error}
