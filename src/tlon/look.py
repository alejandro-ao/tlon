"""An agent's look: the small being apps draw for it, as four named parts.

`[look]` in agent.toml keeps the parts (`check`): their *shape* only, never a list of values,
so a part a newer app knows can't make an agent invalid. An agent without one is shown with a
look generated from its name and description (`generate`), always the same one, and nothing is
written to it. `tlon new` writes a generated look to the new agent's agent.toml.

Looks used to have `eyes`, `mouth` and `hands` too, and no `shape`. Those are still read, saved
and returned as written (`OLD`), for the files and the apps that have them, never generated.

The generator must match tlon-app's exactly: both are tested against the same cases
(`tests/fixtures/look-vectors.json`), so never change what it returns for a name.
"""

import re
import tomllib
from collections.abc import Iterable
from pathlib import Path

from tlon import AgentError

COLORS = ("orange", "pink", "red", "purple", "blue", "teal", "green", "yellow")
# What the generator picks from, in its order.
PARTS = {
    "color": COLORS,
    "shape": ("ball", "cube", "gem", "drop", "star", "wave", "pebble", "egg"),
    "top": ("plain", "beanie", "cap", "party hat", "sprout", "bow tie", "moustache", "monocle"),
}
OLD = ("eyes", "mouth", "hands")
WHOLE = (*PARTS, "extra")
KEYS = (*WHOLE, *OLD)
# What the agent holds or wears, from the first of these its name or description matches.
JOBS = tuple((re.compile(rf"\b({words})", re.IGNORECASE | re.ASCII), extra) for words, extra in (
    ("financ|budget|bank|invoice|tax|account|ledger", "glasses"),
    ("post|writ|draft|blog|newsletter|content", "pencil"),
    ("talk|podcast|record|music|video", "headphones"),
    ("read|book|study|learn", "book"),
    ("research|search|news|scout|watch|find", "magnifier"),
    ("calendar|plan(?!t)|meeting|mail", "calendar"),
))
VALUE = re.compile(r"[a-z][a-z0-9 ]{0,23}")
TURNS = 60  # looks tried for one whose colour is free


def hash32(text: str) -> int:
    """FNV-1a over the text's UTF-16 units (as JavaScript counts them), then mixed."""
    data = text.encode("utf-16-le", "surrogatepass")
    h = 0x811C9DC5
    for i in range(0, len(data), 2):
        h = ((h ^ int.from_bytes(data[i:i + 2], "little")) * 0x01000193) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 0x45D9F3B) & 0xFFFFFFFF
    return h ^ (h >> 15)


def _one_lens(parts: dict[str, str]) -> dict[str, str]:
    """Glasses leave no room for a generated monocle."""
    if parts["extra"] == "glasses" and parts["top"] == "monocle":
        return {**parts, "top": "plain"}
    return parts


def generate(name: str, description: str = "", taken: Iterable[str] = (),
             shuffle: int = 0) -> dict[str, str]:
    """The look of an agent with this name and description: the first one whose colour isn't
    `taken` (all are: the first). `shuffle` picks another."""
    taken = set(taken)
    seed = f"{name}#{shuffle}"
    extra = next((e for pattern, e in JOBS
                  if pattern.search(f"{seed} {name} {description}")), "none")

    def turn(n: int) -> dict[str, str]:
        parts = {part: values[hash32(f"{seed}/{n}/{part}") % len(values)]
                 for part, values in PARTS.items()}
        return _one_lens({**parts, "extra": extra})

    return next((found for n in range(TURNS) if (found := turn(n))["color"] not in taken),
                turn(0))


def check(value, whole: bool = False) -> dict[str, str]:
    """A look as agent.toml keeps it, in the parts' order; with `whole`, every part must be
    there (or, from an app older than `shape`, all six it knows). AgentError if it isn't one."""
    if not isinstance(value, dict):
        raise AgentError("`look` must be a table of parts")
    unknown = sorted(set(value) - set(KEYS))
    if unknown:
        raise AgentError(f"`look` has unknown keys: {', '.join(unknown)} (its parts are "
                         f"{', '.join(WHOLE)})")
    for part in KEYS:
        if part in value and not (isinstance(value[part], str) and VALUE.fullmatch(value[part])):
            raise AgentError(f"`look.{part}` must be a part's name: lowercase letters, digits "
                             "and spaces, 24 characters at most")
    missing = [part for part in WHOLE if part not in value]
    if missing == ["shape"] and all(part in value for part in OLD):
        missing = []
    if whole and missing:
        raise AgentError(f"`look` needs every part; missing: {', '.join(missing)}")
    return {part: value[part] for part in KEYS if part in value}


def shown(name: str, description: str, saved: dict[str, str]) -> dict[str, str]:
    """The look apps draw: the saved parts (old ones too) over the generated ones."""
    parts = {**generate(name, description), **saved}
    return parts if "top" in saved else _one_lens(parts)


def of_folder(name: str, folder: Path) -> tuple[dict[str, str], bool]:
    """The look of an agent whose agent.toml may not load, and whether it's saved: what can
    still be read of it, else the one its name gives."""
    try:
        data = tomllib.loads((folder / "agent.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # gone, not UTF-8, or not TOML
        data = {}
    description = data.get("description", "")
    try:
        saved = check(data.get("look", {}))
    except AgentError:
        saved = {}
    return shown(name, description if isinstance(description, str) else "", saved), bool(saved)
