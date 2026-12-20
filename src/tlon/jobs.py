"""Pause, resume and edit an agent's scheduled jobs.

Pausing is only a flag in `paused.json` in the tlon home: launchd keeps the job loaded, and a
scheduled run (`tlon run <agent> --job <job> --scheduled`) of a paused job exits without
running. Runs you start yourself still run. Unpausing doesn't catch up the times missed while
paused (`catchup.mark`).

Editing rewrites the job's lines in agent.toml (keeping everything else as written), commits
that file if it was clean, and updates the job's launchd entry if it's installed. The commit is
made the way the app's other edits are (`context.save`, `settings.save`): in a temporary index,
landed with a compare-and-swap, with an `Edited-in: tlon-app` trailer, and pushed only if asked.
"""

import copy
import fcntl
import json
import os
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path

from tlon import AgentError, catchup, context, manifest, paths, schedule, scheduler
from tlon.manifest import Agent

MAX_RETRIES = 5


# Pausing


def paused() -> dict[str, list[str]]:
    """Paused jobs by agent name. A missing or unreadable file means nothing is paused."""
    try:
        data = json.loads(paths.paused_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: [j for j in jobs if isinstance(j, str)] for name, jobs in data.items()
            if isinstance(name, str) and isinstance(jobs, list)}


def is_paused(agent: str, job: str) -> bool:
    return job in paused().get(agent, [])


@contextmanager
def _locked(name: str = "paused"):
    """One writer at a time: the server's threads and CLI processes may write at once."""
    lock = paths.cache_dir() / f"{name}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def set_paused(agent: Agent, names: list[str] | None, flag: bool) -> list[str]:
    """Pause (or resume) these jobs of the agent, or all of them; returns the job names.
    Entries for jobs the agent no longer has are dropped."""
    names = sorted(agent.jobs) if names is None else names
    unknown = [n for n in names if n not in agent.jobs]
    if unknown:
        raise AgentError(f"{agent.name} has no job {unknown[0]!r}"
                         f" (jobs: {', '.join(sorted(agent.jobs)) or 'none'})")
    if not names:
        raise AgentError(f"{agent.name} has no jobs")
    with _locked():
        data = paused()
        mine = {j for j in data.get(agent.name, []) if j in agent.jobs}
        resumed = sorted(mine & set(names)) if not flag else []
        mine = mine | set(names) if flag else mine - set(names)
        if mine:
            data[agent.name] = sorted(mine)
        else:
            data.pop(agent.name, None)
        file = paths.paused_file()
        tmp = file.with_name(f".{file.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(file)  # readers never see a half-written file
    for job in resumed:  # times missed while paused aren't caught up
        catchup.mark(agent.name, job)
    return names


def pause_warning(agent: Agent, names: list[str]) -> str | None:
    """Why pausing these jobs won't stop them yet: launchd entries installed by a tlon from
    before pausing existed run the job without `--scheduled`, so they never check the flag.
    None if every installed one checks it (or none is installed)."""
    old = []
    for job in names:
        installed = scheduler.arguments(agent.name, job)
        if installed and "--scheduled" not in installed:
            old.append(job)
    if not old:
        return None
    were = "was" if len(old) == 1 else "were"
    return (f"{', '.join(old)} {were} installed before pausing existed, so launchd still runs "
            f"{'it' if len(old) == 1 else 'them'}; run `tlon schedule` so the pause applies")


# Editing


def validate(changes: dict) -> dict:
    """The fields to change (`schedule`, `prompt`, `retries`), checked; raises AgentError."""
    unknown = set(changes) - {"schedule", "prompt", "retries"}
    if unknown:
        raise AgentError(f"unknown fields: {', '.join(sorted(unknown))}; "
                         "a job has `schedule`, `prompt` and `retries`")
    checked = {}
    if "schedule" in changes:
        value = changes["schedule"]
        if not isinstance(value, str) or not value.strip():
            raise AgentError("`schedule` must be a non-empty string, e.g. 'daily 07:00'")
        schedule.parse(value)
        checked["schedule"] = " ".join(value.split())
    if "prompt" in changes:
        value = changes["prompt"]
        if not isinstance(value, str) or not value.strip():
            raise AgentError("`prompt` must be a non-empty string")
        checked["prompt"] = value
    if "retries" in changes:
        value = changes["retries"]
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 0 <= value <= MAX_RETRIES:
            raise AgentError(f"`retries` must be a whole number from 0 to {MAX_RETRIES}")
        checked["retries"] = value
    return checked


def edit(agent: Agent, job: str, changes: dict, push: bool = False) -> dict:
    """Change a job's schedule, prompt or retries in agent.toml. Returns `changed`,
    `committed` (agent.toml was clean and is now committed), `reinstalled` (its launchd job
    was updated), `pushed` and `push_error` (with `push`, as `context.save` pushes).

    Raises AgentError for a bad field or an edit that wouldn't load, and `context.Refused`
    when git can't take the commit now (a rebase in progress, the repository moved, another
    process holding index.lock past the wait)."""
    if job not in agent.jobs:
        raise LookupError(f"{agent.name} has no job {job!r}")
    changes = validate(changes)
    # One git write at a time in this process (as the app's other saves), and one edit of
    # agent.toml at a time (the server edits from several threads), each on the file as the
    # last one left it, so none is lost. Same order as `settings.save`.
    with context.WRITING, _locked("edit"):
        result, repo = _write_edit(agent, job, changes)
    pushed, error = context._push(repo) if push and result["committed"] else (False, None)
    return {**result, "pushed": pushed, "push_error": error}


def _write_edit(agent: Agent, job: str, changes: dict) -> tuple[dict, Path | None]:
    """The edit, and the repository it was committed to (None if it wasn't)."""
    file = agent.path / "agent.toml"
    data = file.read_bytes()
    text = data.decode("utf-8")
    spec = tomllib.loads(text).get("jobs", {}).get(job, {})
    changes = {k: v for k, v in changes.items() if spec.get(k, 1 if k == "retries" else None)
               != v}
    if not changes:
        return {"changed": False, "committed": False, "reinstalled": False}, None
    new = rewrite(text, job, changes)
    updated = manifest.load(agent.path, text=new)  # checked before anything is written
    fields = ", ".join(sorted(changes))
    repo = _commit(agent, file, data, new.encode("utf-8"),
                   f"{agent.name}: edit {job} job ({fields})")
    if repo is None:  # not in git, or agent.toml has changes of yours: only write it
        _replace(file, new)
    result = {"changed": True, "committed": repo is not None, "reinstalled": False}
    try:
        result["reinstalled"] = scheduler.reinstall(updated, job)
    except AgentError as exc:  # agent.toml is saved; `tlon schedule` can install it later
        result["warning"] = str(exc)
    return result, repo


def _replace(file: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".agent.toml.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(tmp, file.stat().st_mode & 0o777)
        os.replace(tmp, file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _commit(agent: Agent, file: Path, before: bytes, after: bytes, message: str) -> Path | None:
    """Commit agent.toml as `after` through `context`'s temporary index, then write it; the
    repository, or None if it can't be committed for you (outside git, not tracked, ignored,
    a symlink, or it has uncommitted changes of its own). Raises `context.Refused` if git is
    busy (a rebase, a moved branch, a lock held too long): nothing is written then."""
    repo = context._toplevel(agent.path)
    real = Path(os.path.realpath(file))
    if repo is None or file.is_symlink() or not real.is_relative_to(repo):
        return None
    rel = real.relative_to(repo).as_posix()
    if context._run(repo, "ls-files", "--error-unmatch", "--", rel).returncode != 0 \
            or not context._out(repo, "rev-parse", "--verify", "-q", "HEAD") \
            or context._run(repo, "check-ignore", "-q", "--", rel).returncode == 0 \
            or context._dirty(repo, rel) or context._behind_symlink(repo, rel):
        return None
    deadline = context.Deadline()
    head = context._ready(repo)
    found = context._blob(repo, head, rel)
    if found is None or found[1] == "120000":
        return None
    writes = {rel: (after, found[1])}
    commit = context._commit_tree(repo, head, writes, [message, context.TRAILER])
    if commit is None:
        return None

    def still() -> None:
        if real.read_bytes() != before or context._dirty(repo, rel):
            raise context._uncommitted("agent.toml")

    context._land(repo, head, commit, writes, deadline, still)
    return repo


def toml_string(text: str) -> str:
    """A TOML basic string; multi-line text becomes a readable \"\"\" string."""
    out = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch in "\n\t":  # kept as they are: the string is multi-line if it has a newline
            out.append(ch)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    body = "".join(out)
    return f'"""\n{body}"""' if "\n" in text else f'"{body}"'


def _header(line: str) -> str | None:
    """The table a `[...]` header line opens, as dotted keys (`jobs.dream`); None otherwise."""
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    try:
        data = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError:
        return None
    keys = []
    while isinstance(data, dict) and len(data) == 1:
        key, data = next(iter(data.items()))
        keys.append(key)
    return ".".join(keys) if data == {} else None


def _value_end(lines: list[str], start: int) -> int:
    """The last line of the key/value pair that starts at `lines[start]`: the first one at
    which it parses as TOML (a multi-line string or array spans several)."""
    for end in range(start, len(lines)):
        try:
            tomllib.loads("\n".join(lines[start:end + 1]))
            return end
        except tomllib.TOMLDecodeError:
            continue
    raise AgentError("agent.toml doesn't parse")


def split_lines(text: str) -> tuple[list[str], str]:
    """A file's lines without their endings, and the ending to join them with: `\r\n` when
    most lines have it (a file mixing both gets that one throughout)."""
    newlines = text.count("\n")
    eol = "\r\n" if newlines and text.count("\r\n") * 2 > newlines else "\n"
    return [line.removesuffix("\r") for line in text.split("\n")], eol


def rewrite(text: str, job: str, changes: dict) -> str:
    """agent.toml with these keys of `[jobs.<job>]` replaced (or added), all else as is.
    Checked by parsing the result: if anything other than those keys would change, it
    raises rather than write a surprise."""
    lines, eol = split_lines(text)
    start = next((i for i, line in enumerate(lines) if _header(line) == f"jobs.{job}"), None)
    if start is None:
        raise AgentError(f"agent.toml has no [jobs.{job}] table to edit; edit it by hand")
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
        end = _value_end(lines, i)
        key = stripped.split("=", 1)[0].strip().strip("\"'")
        found[key] = (i, end)
        last = end
        i = end + 1
    replace = {found[k][0]: (found[k][1], f"{k} = {_literal(v)}")
               for k, v in changes.items() if k in found}
    added = [f"{k} = {_literal(v)}" for k, v in changes.items() if k not in found]
    out: list[str] = []
    i = 0
    while i < len(lines):
        if i in replace:
            end, line = replace[i]
            out.append(line)
            i = end + 1
        else:
            out.append(lines[i])
            i += 1
        if i - 1 == last and added:  # new keys go after the table's last pair
            out += added
            added = []
    if added:
        out += added
    new = eol.join(out)
    before, after = tomllib.loads(text), tomllib.loads(new)
    expected = copy.deepcopy(before)
    expected.setdefault("jobs", {}).setdefault(job, {}).update(changes)
    if after != expected:
        raise AgentError(f"couldn't edit [jobs.{job}] in agent.toml safely; edit it by hand")
    return new


def _literal(value) -> str:
    return str(value) if isinstance(value, int) else toml_string(value)
