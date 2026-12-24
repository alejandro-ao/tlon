"""`tlon new`: create an agent's folder from the templates."""

import json
import shlex
import shutil
import subprocess
from pathlib import Path

from tlon import AgentError, home, jobs, look, manifest, paths, registry, schedule

CONTEXT = ["MISSION.md", "USER.md", "MEMORY.md"]
# The new agent's own .gitignore: its SQLite databases (`databases.FOLDER`) stay on this machine.
GITIGNORE = "# The agent's SQLite databases\ndata/\n"
DREAM_START, DREAM_STEP = 7 * 60, 15
DREAM_PROMPT = (
    "Dream: follow the dreaming skill in .agents/skills/dreaming/SKILL.md. You are running "
    "unattended, so don't ask questions; list open questions in the DREAM commit message."
)


class Exists(AgentError):
    """The name, or the folder the agent would go in, is taken (the API's 409)."""


def dream_schedule() -> str:
    """`daily 07:00`, or the next 15-minute slot no other agent's dream uses (to keep
    agents from committing to the shared repository at the same moment)."""
    taken = set()
    for name in registry.load():
        try:
            spec = registry.get(name).jobs.get("dream")
        except AgentError:
            continue
        if spec:
            when = schedule.parse(spec["schedule"])
            taken.add(when.hour * 60 + when.minute)
    minute = DREAM_START
    while minute in taken:
        minute = (minute + DREAM_STEP) % (24 * 60)
    return f"daily {minute // 60:02d}:{minute % 60:02d}"


def free_look(name: str, description: str = "") -> dict[str, str]:
    """A look for a new agent, in a colour no other agent has while one is free."""
    taken = {look.of_folder(n, folder)[0]["color"] for n, folder in registry.load().items()}
    return look.generate(name, description, taken)


def _manifest(name: str, description: str, dream: str | None, harness: str | None,
              parts: dict[str, str], model: str | None = None, thinking: str | None = None,
              title: str = "") -> str:
    defaults = registry.defaults()
    harness = harness or defaults.get("harness", "tau")
    lines = [
        f"name = {json.dumps(name)}",
        *([f"title = {json.dumps(title, ensure_ascii=False)}"] if title and title != name
          else []),
        f"description = {json.dumps(description)}",
        f"harness = {json.dumps(harness)}",
        f"context = {json.dumps(CONTEXT)}",
        'skills = ".agents/skills"',
    ]
    if thinking:
        lines.append(f"thinking = {json.dumps(thinking)}")
    models = defaults.get("models", {})
    models = dict(models) if isinstance(models, dict) else {}
    if model:
        models[harness] = model
    if models:
        lines += ["", "[models]"] + [f"{k} = {json.dumps(v)}" for k, v in models.items()]
    lines += ["", "[look]"] + [f"{k} = {json.dumps(v)}" for k, v in parts.items()]
    if dream:
        lines += ["", "[jobs.dream]", f"schedule = {json.dumps(dream)}",
                  f"prompt = {json.dumps(DREAM_PROMPT)}"]
    return "\n".join(lines) + "\n"


def _render(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def _mission(text: str | None) -> str:
    page = home.template("MISSION.md")
    if text and text.strip():
        return page.split("\n", 1)[1].replace("{{mission}}", text.strip())
    return page.replace("{{mission}}", home.NO_MISSION)


def create(name: str, *, mission: str | None = None, description: str = "",
           path: str | None = None, dream: bool = True, editor: str | None = None,
           harness: str | None = None, push: bool = True, model: str | None = None,
           thinking: str | None = None, title: str = "",
           parts: dict | None = None) -> tuple[manifest.Agent, str]:
    """Create the agent; returns it and a note about how it was committed. With `push` false,
    its commits aren't pushed (`tlon serve` pushes on its own terms). `model` is the harness's
    model (`[models] <harness>`; default: config.toml's), `thinking` Tau's thinking level
    (Tau agents only; default: Tau's own), `title` the name apps show (default: `name`),
    `parts` its whole look (default: a generated one, `free_look`)."""
    from tlon.harnesses import NAMES  # (harnesses imports manifest, which this file uses)

    if not manifest.NAME.match(name):
        raise AgentError("names use lowercase letters, digits and hyphens, e.g. reading-buddy")
    harness = harness or registry.defaults().get("harness", "tau")
    if harness not in NAMES:
        raise AgentError(f"unknown harness {harness!r} (known: {', '.join(NAMES)})")
    if model is not None and (not model.strip() or any(c.isspace() for c in model)):
        raise AgentError("a model can't be empty or have spaces (Tau's are `provider/id`)")
    if thinking is not None:
        if harness != "tau":
            raise AgentError(f"a thinking level is for Tau agents; this one runs on {harness}")
        if thinking not in manifest.THINKING_LEVELS:
            raise AgentError(f"thinking must be one of {', '.join(manifest.THINKING_LEVELS)}")
    title = manifest.check_title(title or "")
    if parts is not None:
        parts = look.check(parts, whole=True)
    # One creation at a time, across the server's threads and CLI processes: two at once
    # could both find the name free, or pick the same dream slot.
    with jobs._locked("create"):
        agent, shared = _write(name, mission, description, path, dream, harness, push,
                               model, thinking, title, parts)
    if editor:
        subprocess.run([*shlex.split(editor), str(agent.path / "MISSION.md")])
    return agent, _commit(agent, shared, push)


def _write(name: str, mission: str | None, description: str, path: str | None, dream: bool,
           harness: str, push: bool, model: str | None = None,
           thinking: str | None = None, title: str = "",
           parts: dict | None = None) -> tuple[manifest.Agent, bool]:
    if name in registry.load():
        raise Exists(f"an agent named {name!r} already exists")
    target = Path(path).expanduser().resolve() if path else paths.agents_dir() / name
    if target.exists() and any(target.iterdir()):
        raise Exists(f"{target} already exists and isn't empty")
    shared = paths.in_home(target)
    root = str(paths.home())
    values = {"name": name, "home": root}

    target.mkdir(parents=True, exist_ok=True)
    rules = _render(home.template("git-shared.md" if shared else "git-own.md"), values)
    agents_md = _render(home.template("AGENTS.md"), values).replace("{{git}}", rules.strip())
    (target / "AGENTS.md").write_text(agents_md, encoding="utf-8")
    (target / "MISSION.md").write_text(_mission(mission), encoding="utf-8")
    (target / "MEMORY.md").write_text(home.template("MEMORY.md"), encoding="utf-8")
    (target / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
    skills = target / ".agents" / "skills"
    skills.mkdir(parents=True)
    if shared:  # links into the same repository, so git tracks them
        (target / "USER.md").symlink_to("../../USER.md")
        (skills / "dreaming").symlink_to("../../../../shared/skills/dreaming")
    else:  # outside the shared repository: link to the shared USER.md, copy the skill
        (target / "USER.md").symlink_to(paths.user_file())
        shutil.copytree(paths.shared_skills() / "dreaming", skills / "dreaming")
    text = _manifest(name, description, dream_schedule() if dream else None, harness,
                     parts or free_look(name, description), model, thinking, title)
    (target / "agent.toml").write_text(text, encoding="utf-8")

    agent = manifest.load(target)
    if not shared:
        registry.add(target, push=push)
    return agent, shared


def _commit(agent: manifest.Agent, shared: bool, push: bool = True) -> str:
    message = f"{agent.name}: create agent"
    if shared:
        where = paths.home()
        relative = str(agent.path.relative_to(where))
        return f"committed to {where}" if home.commit(message, relative, and_push=push) \
            else "not committed"
    inside = home.git("rev-parse", "--show-toplevel", cwd=agent.path)
    if inside and inside.returncode == 0:
        return f"inside the git repository {inside.stdout.strip()}; commit it there yourself"
    if not home.git("init", "-q", cwd=agent.path):
        return "git isn't installed; not committed"
    home.git("add", "-A", cwd=agent.path)
    result = home.git("commit", "-q", "-m", message, cwd=agent.path)
    return "committed to a new git repository" if result and result.returncode == 0 \
        else "not committed"
