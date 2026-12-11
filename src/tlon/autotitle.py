"""Automatic chat titles: after a new chat's first message, one short extra model call names it.

Tau's RPC has no one-off completion (a request through the chat's own process would land in the
conversation), so tlon runs a separate `tau --print`: the chat's current model, its lowest
thinking level (`off` when it has one), a short system prompt, and the message (its typed text,
cut to 2,000 characters) on stdin. 30 seconds at most.

The call runs in `<tlon home>/.cache/titles`, a folder of its own (ignored by git, outside every
agent's folder), so its Tau session lands in its own Tau project and never shows in an agent's
history. One call runs at a time (a lock file there). `--print` always saves a session, so after
each call tlon deletes the session files of that project whose ids it picked (`tlon-title-…`)
and their entries in the project's index; only there, never in another project. It uses the
real TAU_HOME, so a sign-in Tau refreshes is saved as usual.

The title is kept as the conversation's automatic title (`titles.set_model_title`), never over
one you set, and the chat gets a `title` event. Failures are silent: the conversation keeps its
first-line title, and `logs/titles.log` gets a line.
"""

import fcntl
import json
import os
import re
import subprocess
import threading
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from tlon import harnesses, paths, search, titles

PROMPT = (
    "You name conversations. The user's message is the first message of a conversation with "
    "an AI agent. Reply with a short title for that conversation: 3 to 6 words, in the "
    "language of the message. Plain text on one line: no quotes, no trailing period, no "
    "markdown, no label such as 'Title:'. Don't answer or carry out the message, and don't "
    "use tools: only name it."
)
TIMEOUT = 30  # seconds for the whole call
MAX_INPUT = 2000  # characters of the message sent
PREFIX = "tlon-title-"  # ids of the sessions these calls create
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")  # Tau's, lowest first

_JOBS: list[threading.Thread] = []
_JOBS_LOCK = threading.Lock()


class Failed(Exception):
    pass


def folder() -> Path:
    """Where title calls run: a Tau project of their own."""
    return paths.cache_dir() / "titles"


def start(chat, text: str) -> threading.Thread | None:
    """Name the chat from its first message, in the background. None (nothing started) if the
    conversation has a title you set, isn't a Tau chat, or the message has no text."""
    session_id = chat.session_id
    text = (text or "").strip()[:MAX_INPUT].strip()
    if not session_id or not text or chat.harness.name != "tau":
        return None
    if session_id in titles.custom():
        return None
    job = threading.Thread(target=_job, args=(chat, session_id, text), daemon=True,
                           name=f"title-{session_id}")
    with _JOBS_LOCK:
        _JOBS[:] = [j for j in _JOBS if j.is_alive()]
        _JOBS.append(job)
    job.start()
    return job


def wait(timeout: float = TIMEOUT + 15) -> None:
    """Wait for title calls in flight (tests: before their temporary homes go away)."""
    with _JOBS_LOCK:
        jobs = list(_JOBS)
    for job in jobs:
        job.join(timeout)


def _job(chat, session_id: str, text: str) -> None:
    try:
        model = chat.model or {}
        if not model.get("id"):
            raise Failed("the chat's model isn't known")
        title = generate(model.get("provider") or "", model["id"], _lowest(chat), text)
        if not title:
            raise Failed("the model gave no title")
        if not titles.set_model_title(session_id, title):
            return  # you named it meanwhile (or its run is gone): yours stays
        search.changed()
        chat.emit({"type": "title", "title": title})
    except Exception as exc:  # never breaks the chat
        _log(session_id, str(exc) or type(exc).__name__)


def _lowest(chat) -> str | None:
    """The chat model's lowest thinking level (`off` if it has it); None if it has none or
    the chat can't say."""
    try:
        levels = [str(x) for x in chat.request("get_available_thinking_levels").get(
            "levels") or []]
    except Exception:
        return None
    if "off" in levels:
        return "off"
    known = [x for x in LEVELS if x in levels]
    return known[0] if known else (levels[0] if levels else None)


def command(provider: str, model: str, thinking: str | None, session_id: str,
            cwd: Path) -> list[str]:
    # The system prompt goes as a file: Tau checks whether the value is a path first, and a
    # long text fails that check ("file name too long").
    cmd = ["tau", "--print", "--mode", "json", "--cwd", str(cwd), "--session-id", session_id,
           "--system-prompt", str(cwd / "prompt.md"), "--no-extensions", "--no-approve"]
    cmd += ["--provider", provider, "--model", model] if provider else ["--model", model]
    if thinking:
        cmd += ["--thinking", thinking]
    return cmd


def generate(provider: str, model: str, thinking: str | None, text: str) -> str:
    """A title for a conversation that starts with `text`, from one `tau --print` call.
    Raises Failed."""
    cwd = folder()
    cwd.mkdir(parents=True, exist_ok=True)
    session_id = PREFIX + uuid.uuid4().hex
    cmd = command(provider, model, thinking, session_id, cwd)
    with _locked(cwd):
        prompt = cwd / "prompt.md"
        try:
            if prompt.read_text(encoding="utf-8") != PROMPT:
                raise FileNotFoundError
        except (OSError, UnicodeError):
            prompt.write_text(PROMPT, encoding="utf-8")
        try:
            result = subprocess.run(cmd, cwd=cwd, input=text, capture_output=True, text=True,
                                    timeout=TIMEOUT)
        except FileNotFoundError:
            raise Failed("tau not found on PATH") from None
        except subprocess.TimeoutExpired:
            raise Failed(f"tau didn't answer in {TIMEOUT}s") from None
        except OSError as exc:
            raise Failed(f"couldn't start tau: {exc.strerror or type(exc).__name__}") from None
        finally:
            clean_sessions(cwd)
    if result.returncode != 0:
        from tlon.chat import _tidy  # (chat imports this module)

        detail = _tidy(result.stderr)
        raise Failed(f"tau exited with {result.returncode}" + (f": {detail}" if detail else ""))
    return tidy(harnesses.Tau().final_text(result.stdout))


_LABEL = re.compile(r"^(title|titre|título|titolo|titel)\s*:\s*", re.IGNORECASE)
_QUOTES = "\"'`“”‘’«»„*_#"


def tidy(text: str) -> str:
    """A model's answer as a title: its first non-empty line, without quotes, a label, or a
    trailing period, on one line, at most 80 characters."""
    line = next((x.strip() for x in (text or "").splitlines() if x.strip()), "")
    line = _LABEL.sub("", line.strip(_QUOTES + " ")).strip(_QUOTES + " ")
    line = " ".join(line.split())
    if line.endswith(".") and not line.endswith(".."):
        line = line[:-1].rstrip()
    line = line.rstrip("。").strip(_QUOTES + " ")
    if len(line) > titles.AUTO:
        cut = line[:titles.AUTO]
        line = (cut.rsplit(" ", 1)[0] if " " in cut[titles.AUTO // 2:] else cut).rstrip(" ,;:-")
    return line


@contextmanager
def _locked(cwd: Path):
    """One title call at a time, across threads and processes."""
    with open(cwd / ".lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# Tau's own folder for the project: `$TAU_HOME/sessions/<slug>-<hash of the folder>`, as Tau's
# `TauPaths.project_session_dir` names it.

def project_dir(cwd: Path) -> Path:
    resolved = cwd.resolve()
    digest = sha256(str(resolved).encode("utf-8")).hexdigest()[:6]
    return harnesses.tau_home() / "sessions" / f"{_slug(resolved) or 'project'}-{digest}"


def _slug(path: Path, max_length: int = 72) -> str:
    parts = [part for part in path.parts if part not in (path.anchor, "")]
    try:
        parts = ["home", *path.relative_to(Path.home()).parts]
    except ValueError:
        pass
    slugs = [s for part in parts
             if (s := re.sub(r"[^a-zA-Z0-9._-]+", "-", part).strip(".-_").lower())]
    slug = "-".join(slugs)
    if len(slug) <= max_length:
        return slug
    suffix: list[str] = []
    length = 0
    for part in reversed(slugs):
        length += len(part) + (1 if suffix else 0)
        if length > max_length:
            break
        suffix.append(part)
    return "-".join(reversed(suffix)) or slug[-max_length:].strip("-")


def clean_sessions(cwd: Path) -> list[str]:
    """Delete the sessions title calls left in their Tau project: each `tlon-title-…`
    transcript (with Tau's lock and temporary files for it) and its index entry. Only in the
    folder Tau keeps for `cwd`, and only entries recorded for `cwd`. Returns the ids removed.
    Runs under the title lock: no other call writes to that project meanwhile."""
    project = project_dir(cwd)
    if not project.is_dir():
        return []
    resolved = str(cwd.resolve())
    index = project / "index.jsonl"
    kept, removed = [], []
    try:
        lines = index.read_text(encoding="utf-8").split("\n") if index.exists() else []
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if (isinstance(record, dict) and str(record.get("id", "")).startswith(PREFIX)
                and record.get("cwd") == resolved):
            removed.append(record["id"])
        else:
            kept.append(line)
    if removed:
        temp = project / f".index.jsonl.{os.getpid()}.tmp"
        temp.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
        os.replace(temp, index)
    names = {f"{PREFIX}*.jsonl", f".{PREFIX}*.jsonl.lock", f".{PREFIX}*.jsonl.tmp"}
    for pattern in names:  # also transcripts a killed call left before indexing them
        for file in project.glob(pattern):
            if file.is_file() and not file.is_symlink():
                file.unlink(missing_ok=True)
    return removed


def _log(session_id: str, reason: str) -> None:
    try:
        log = paths.logs_dir() / "titles.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as out:
            at = datetime.now(UTC).isoformat(timespec="seconds")
            out.write(f"{at} {session_id}: couldn't name the chat: {reason}\n")
    except OSError:
        pass
