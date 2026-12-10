"""Pause, resume and edit an agent's scheduled jobs.

Pausing is only a flag in `paused.json` in the tlon home: launchd keeps the job loaded, and a
scheduled run (`tlon run <agent> --job <job> --scheduled`) of a paused job exits without
running. Runs you start yourself still run.

Editing rewrites the job's lines in agent.toml (keeping everything else as written), commits
that file if it was clean, and updates the job's launchd entry if it's installed.
"""

import copy
import fcntl
import json
import os
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path

from tlon import AgentError, home, launchd, manifest, paths, schedule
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
        mine = mine | set(names) if flag else mine - set(names)
        if mine:
            data[agent.name] = sorted(mine)
        else:
            data.pop(agent.name, None)
        file = paths.paused_file()
        tmp = file.with_name(f".{file.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(file)  # readers never see a half-written file
    return names


def pause_warning(agent: Agent, names: list[str]) -> str | None:
    """Why pausing these jobs won't stop them yet: launchd entries installed by a tlon from
    before pausing existed run the job without `--scheduled`, so they never check the flag.
    None if every installed one checks it (or none is installed)."""
    old = []
    for job in names:
        installed = launchd.read(launchd.plist_path(agent.name, job))
        if installed and "--scheduled" not in (installed.get("ProgramArguments") or []):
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


def edit(agent: Agent, job: str, changes: dict) -> dict:
    """Change a job's schedule, prompt or retries in agent.toml. Returns `changed`,
    `committed` (agent.toml was clean and is now committed) and `reinstalled` (its launchd
    job was updated)."""
    if job not in agent.jobs:
        raise LookupError(f"{agent.name} has no job {job!r}")
    changes = validate(changes)
    # One edit at a time (the server edits from several threads), each on the file as the
    # last one left it, so none is lost.
    with _locked("edit"):
        return _write_edit(agent, job, changes)


def _write_edit(agent: Agent, job: str, changes: dict) -> dict:
    file = agent.path / "agent.toml"
    text = file.read_text(encoding="utf-8")
    spec = tomllib.loads(text).get("jobs", {}).get(job, {})
    changes = {k: v for k, v in changes.items() if spec.get(k, 1 if k == "retries" else None)
               != v}
    if not changes:
        return {"changed": False, "committed": False, "reinstalled": False}
    new = rewrite(text, job, changes)
    clean = _clean(file)
    fd, tmp = tempfile.mkstemp(dir=file.parent, prefix=".agent.toml.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(new)
        os.chmod(tmp, file.stat().st_mode & 0o777)
        os.replace(tmp, file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        updated = manifest.load(agent.path)
    except AgentError:
        file.write_text(text, encoding="utf-8")
        raise
    fields = ", ".join(sorted(changes))
    committed = clean and _commit(file, f"{agent.name}: edit {job} job ({fields})")
    result = {"changed": True, "committed": committed, "reinstalled": False}
    try:
        result["reinstalled"] = launchd.reinstall(updated, job)
    except AgentError as exc:  # agent.toml is saved; `tlon schedule` can install it later
        result["warning"] = str(exc)
    return result


def _clean(file: Path) -> bool:
    """True if git tracks the file and it has no changes of its own (so committing it commits
    only this edit)."""
    tracked = home.git("ls-files", "--error-unmatch", "--", file.name, cwd=file.parent)
    if not tracked or tracked.returncode != 0:
        return False
    status = home.git("status", "--porcelain", "--", file.name, cwd=file.parent)
    return bool(status) and status.returncode == 0 and not status.stdout.strip()


def _commit(file: Path, message: str) -> bool:
    top = home.git("rev-parse", "--show-toplevel", cwd=file.parent)
    if not top or top.returncode != 0:
        return False
    return home.commit(message, str(file), root=Path(top.stdout.strip()))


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
