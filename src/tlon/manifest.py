"""Load and validate an agent's `agent.toml`."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tlon import AgentError, look, schedule

NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
KEYS = {"name", "title", "description", "harness", "context", "skills", "models", "thinking",
        "jobs", "workspace_prompt", "subagents", "apps", "data", "look", "private",
        "ideas"}
SUBAGENT_KEYS = {"enabled", "max_depth"}
JOB_KEYS = {"schedule", "prompt", "retries"}
# Tau's thinking levels (a model offers some of them; Tau falls back to the nearest it has).
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
TITLE_LIMIT = 200  # characters


def check_title(value) -> str:
    """A display name as agent.toml keeps it: any one line of text, trimmed; "" for none.
    AgentError if it isn't."""
    if not isinstance(value, str):
        raise AgentError("`title` must be a string")
    value = value.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise AgentError("`title` must be one line, without control characters")
    if len(value) > TITLE_LIMIT:
        raise AgentError(f"`title` can be at most {TITLE_LIMIT} characters")
    return value


@dataclass(frozen=True)
class Agent:
    name: str
    path: Path
    description: str = ""
    harness: str = "tau"
    context: tuple[Path, ...] = ()
    skills: Path | None = None
    models: dict[str, str] = field(default_factory=dict)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    # tlon's own instruction on where to put files (prompts/workspace.md), added after the
    # context files unless `workspace_prompt = false`.
    workspace_prompt: bool = True
    # `[subagents]`: whether the harness may hand tasks to subagents, and how deep they
    # nest. Unset keys fall back to tlon's defaults (`subagents.resolved`).
    subagents: dict[str, Any] = field(default_factory=dict)
    # `thinking`: Tau's thinking level for chats and runs (`tau --thinking`); unset, Tau's
    # remembered default for the model.
    thinking: str | None = None
    # `title`: the name apps show (any text); the folder and `name` (the id) never change.
    # Unset, the name.
    title: str = ""
    # `[apps.<id>]`: pages and small servers apps show (`apps.parse`), in the file's order.
    apps: dict[str, dict[str, Any]] = field(default_factory=dict)
    # `[data.<id>]`: the SQLite databases agent.toml declares (`databases.declared`):
    # {id: {"path" (relative to the folder), "title", "description"}}.
    data: dict[str, dict[str, str]] = field(default_factory=dict)
    # `[look]`: the parts of the being apps draw for it (`look.check`); any may be missing.
    look: dict[str, str] = field(default_factory=dict)
    # `private`: backups of its data are encrypted, or not made at all (`backups`).
    private: bool = False
    # `ideas`: jobs leave ideas for what to ask it next, on its page (`ideas`).
    ideas: bool = True

    def __post_init__(self):
        if not self.title:
            object.__setattr__(self, "title", self.name)

    @property
    def loaded(self) -> tuple[Path, ...]:
        """Every context file the agent reads each session: its folder's AGENTS.md first
        (harnesses load it on their own, so `context` needn't name it), then `context`."""
        agents_md = self.path / "AGENTS.md"
        if not agents_md.is_file() or any(_same(agents_md, f) for f in self.context):
            return self.context
        return (agents_md, *self.context)


def _same(a: Path, b: Path) -> bool:
    try:
        return a.samefile(b)
    except OSError:
        return a == b


def _string(data: dict, key: str, where: str, default: str | None = None) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise AgentError(f"{where}: `{key}` must be a non-empty string")
    return value


def _resolve(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def load(directory: str | Path, text: str | None = None) -> Agent:
    """The agent in this folder. With `text`, as if that were its agent.toml (to check an
    edit before writing it)."""
    from tlon import apps as declared_apps
    from tlon.databases import declared
    from tlon.harnesses import NAMES

    root = Path(directory).expanduser().resolve()
    file = root / "agent.toml"
    if text is None and not file.is_file():
        raise AgentError(f"no agent.toml in {root}")
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8") if text is None else text)
    except tomllib.TOMLDecodeError as exc:
        raise AgentError(f"{file}: {exc}") from None

    unknown = set(data) - KEYS
    if "scoped_models" in unknown:
        raise AgentError(f"{file}: `scoped_models` is one list for every agent now: move it to "
                         "`scoped_models` in the [defaults] table of config.toml")
    if unknown:
        raise AgentError(f"{file}: unknown keys: {', '.join(sorted(unknown))}")

    name = _string(data, "name", str(file))
    if not NAME.match(name):
        raise AgentError(f"{file}: `name` must use lowercase letters, digits and hyphens")
    harness = _string(data, "harness", str(file), "tau")
    if harness not in NAMES:
        raise AgentError(f"{file}: unknown harness {harness!r} (known: {', '.join(NAMES)})")
    try:
        title = check_title(data.get("title", ""))
    except AgentError as exc:
        raise AgentError(f"{file}: {exc}") from None
    description = data.get("description", "")
    if not isinstance(description, str):
        raise AgentError(f"{file}: `description` must be a string")

    context = data.get("context", [])
    if not isinstance(context, list) or not all(isinstance(c, str) for c in context):
        raise AgentError(f"{file}: `context` must be a list of paths")
    paths = tuple(_resolve(root, c) for c in context)
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise AgentError(f"{file}: context files not found: {', '.join(missing)}")

    skills = data.get("skills")
    if skills is not None:
        skills = _resolve(root, _string(data, "skills", str(file)))
        if not skills.is_dir():
            raise AgentError(f"{file}: skills directory not found: {skills}")

    models = data.get("models", {})
    if not isinstance(models, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in models.items()
    ):
        raise AgentError(f"{file}: `models` must map harness names to model strings")

    jobs = data.get("jobs", {})
    if not isinstance(jobs, dict):
        raise AgentError(f"{file}: `jobs` must be a table of jobs")
    for job, spec in jobs.items():
        where = f"{file}: jobs.{job}"
        if not NAME.match(job) or not isinstance(spec, dict):
            raise AgentError(f"{where}: invalid job")
        if set(spec) - JOB_KEYS:
            raise AgentError(f"{where}: unknown keys: {', '.join(sorted(set(spec) - JOB_KEYS))}")
        try:
            schedule.parse(_string(spec, "schedule", where))
        except AgentError as exc:
            raise AgentError(f"{where}: {exc}") from None
        _string(spec, "prompt", where)
        retries = spec.get("retries", 1)
        if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 5:
            raise AgentError(f"{where}: `retries` must be a whole number from 0 to 5")

    workspace_prompt = data.get("workspace_prompt", True)
    if not isinstance(workspace_prompt, bool):
        raise AgentError(f"{file}: `workspace_prompt` must be true or false")

    private = data.get("private", False)
    if not isinstance(private, bool):
        raise AgentError(f"{file}: `private` must be true or false")

    ideas = data.get("ideas", True)
    if not isinstance(ideas, bool):
        raise AgentError(f"{file}: `ideas` must be true or false")

    subagents = data.get("subagents", {})
    if not isinstance(subagents, dict):
        raise AgentError(f"{file}: `subagents` must be a table")
    if set(subagents) - SUBAGENT_KEYS:
        unknown_keys = ", ".join(sorted(set(subagents) - SUBAGENT_KEYS))
        raise AgentError(f"{file}: subagents: unknown keys: {unknown_keys}")
    if "enabled" in subagents and not isinstance(subagents["enabled"], bool):
        raise AgentError(f"{file}: `subagents.enabled` must be true or false")
    depth = subagents.get("max_depth", 1)  # levels below the main agent (`subagents`)
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= 2:
        raise AgentError(f"{file}: `subagents.max_depth` must be 1 (subagents can't start their "
                         "own) or 2 (one more level)")

    thinking = data.get("thinking")
    if thinking is not None and thinking not in THINKING_LEVELS:
        raise AgentError(f"{file}: `thinking` must be one of {', '.join(THINKING_LEVELS)}")

    apps = declared_apps.parse(root, data.get("apps", {}), file)
    stores = declared(root, data.get("data", {}), str(file))
    try:
        parts = look.check(data.get("look", {}))
    except AgentError as exc:
        raise AgentError(f"{file}: {exc}") from None

    return Agent(name, root, description, harness, paths, skills, models, jobs,
                 workspace_prompt=workspace_prompt, subagents=dict(subagents),
                 thinking=thinking, title=title, apps=apps, data=stores, look=parts,
                 private=private, ideas=ideas)


def is_model(value) -> bool:
    """A model as `provider/id`: both parts there, no spaces."""
    if not isinstance(value, str):
        return False
    provider, _, model = value.partition("/")
    return bool(provider and model) and not any(c.isspace() for c in value)
