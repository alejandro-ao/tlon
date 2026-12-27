"""An agent's look: the generator (the same cases as tlon-app's), `[look]` in agent.toml, and
where the API and `tlon new` show or write it."""

import json
import tomllib
from pathlib import Path

import pytest

from tests.test_actions import call, chats  # noqa: F401
from tests.test_cli import make_agent
from tlon import AgentError, cli, create, home, look, manifest, paths, registry, status

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "look-vectors.json").read_text())
WHOLE = {"color": "teal", "shape": "gem", "top": "beanie", "extra": "none"}
# What an app from before `shape` sends.
OLD = {"color": "teal", "top": "bunny ears", "eyes": "wink", "mouth": "cat", "hands": "wave",
       "extra": "none"}


def toml(name: str) -> dict:
    return tomllib.loads((registry.load()[name] / "agent.toml").read_text())


def add_look(folder: Path, text: str) -> None:
    file = folder / "agent.toml"
    file.write_text(file.read_text().rstrip("\n") + f"\n\n[look]\n{text}\n")


def test_generator_matches_the_shared_cases():
    assert {text: look.hash32(text) for text in VECTORS["hash"]} == VECTORS["hash"]
    for case in VECTORS["looks"]:
        found = look.generate(case["id"], case["description"], case["taken"], case["shuffle"])
        assert list(found.items()) == list(case["look"].items()), case


def test_the_shared_cases_cover_every_part():
    looks = [case["look"] for case in VECTORS["looks"]]
    for part, values in look.PARTS.items():
        assert {found[part] for found in looks} == set(values)


def test_glasses_take_the_place_of_a_generated_monocle():
    assert look.generate("trip-planner")["top"] == "monocle"
    found = look.generate("trip-planner", "Keeps the budget")
    assert (found["top"], found["extra"]) == ("plain", "glasses")
    # The same when the glasses are the saved part; a monocle you saved stays.
    assert look.shown("trip-planner", "", {"extra": "glasses"})["top"] == "plain"
    both = {"top": "monocle", "extra": "glasses"}
    assert look.shown("trip-planner", "", both).items() >= both.items()


def test_generated_looks_pass_the_check():
    for case in VECTORS["looks"]:
        assert look.check(case["look"], whole=True) == case["look"]


def test_the_hash_reads_text_as_javascript_does():
    assert look.hash32("📚") != look.hash32("?")  # two UTF-16 units
    assert look.generate("reader", "📚 Bücher und Pläne")["extra"] == "book"


@pytest.mark.parametrize("text, message", [
    ('hat = "cap"', "unknown keys: hat"),
    ('top = "Party Hat"', "`look.top`"),
    ('top = ""', "`look.top`"),
    ('top = "a hat with far too long a name"', "`look.top`"),
    ('top = "cap\\n"', "`look.top`"),
    ("eyes = 3", "`look.eyes`"),
])
def test_manifest_rejects_a_bad_look(tmp_path, text, message):
    folder = make_agent(tmp_path)
    add_look(folder, text)
    with pytest.raises(AgentError, match=message):
        manifest.load(folder)


def test_manifest_keeps_parts_it_does_not_know(tmp_path):
    folder = make_agent(tmp_path)
    assert manifest.load(folder).look == {}
    add_look(folder, 'extra = "jet pack 2"\ncolor = "teal"')
    assert manifest.load(folder).look == {"color": "teal", "extra": "jet pack 2"}
    bad = 'look = "teal"\n' + (make_agent(tmp_path / "other") / "agent.toml").read_text()
    with pytest.raises(AgentError, match="`look` must be a table"):
        manifest.load(folder, text=bad)


def test_old_parts_load_and_are_shown_as_saved(tmp_path):
    folder = make_agent(tmp_path)
    add_look(folder, 'top = "bow"\neyes = "wink"\nmouth = "cat"\nhands = "hug"')
    agent = manifest.load(folder)
    assert agent.look == {"top": "bow", "eyes": "wink", "mouth": "cat", "hands": "hug"}
    shown = look.shown(agent.name, agent.description, agent.look)
    assert shown == {**look.generate(agent.name, agent.description), **agent.look}


def test_status_shows_saved_parts_over_generated_ones():
    agent, _ = create.create("reading-buddy", dream=False, description="Keeps my reading list")
    file = agent.path / "agent.toml"
    before = file.read_text().split("[look]")[0]
    file.write_text(before)
    shown = status.collect("reading-buddy")["agents"][0]
    generated = look.generate("reading-buddy", "Keeps my reading list")
    assert (shown["look"], shown["look_saved"]) == (generated, False)
    assert file.read_text() == before  # showing it writes nothing
    file.write_text(before + '[look]\ntop = "cap"\n')
    shown = status.collect("reading-buddy")["agents"][0]
    assert (shown["look"], shown["look_saved"]) == ({**generated, "top": "cap"}, True)


def test_an_invalid_agent_still_has_a_look():
    agent, _ = create.create("broken", dream=False, parts=WHOLE)
    file = agent.path / "agent.toml"
    file.write_text(file.read_text().replace('harness = "tau"', 'harness = "nope"'))
    shown = status.collect("broken")["agents"][0]
    assert shown["health"] == "invalid" and shown["has_mission"] is False
    assert (shown["look"], shown["look_saved"]) == (WHOLE, True)  # what can still be read
    file.write_text("not toml [")
    shown = status.collect("broken")["agents"][0]
    assert (shown["look"], shown["look_saved"]) == (look.generate("broken"), False)
    file.write_text('name = "broken"\n[look]\ncolor = 3\n')
    shown = status.collect("broken")["agents"][0]
    assert (shown["look"], shown["look_saved"]) == (look.generate("broken"), False)


def test_has_mission():
    agent, _ = create.create("empty", dream=False)
    assert home.has_mission(agent.path) is False
    mission = agent.path / "MISSION.md"
    mission.write_text(mission.read_text().replace(home.NO_MISSION, "Water the plants."))
    assert home.has_mission(agent.path) is True  # even with the placeholder comment left in
    mission.unlink()
    assert home.has_mission(agent.path) is None
    agent, _ = create.create("told", mission="Read the news.", dream=False)
    assert status.collect("told")["agents"][0]["has_mission"] is True


def test_new_agents_get_their_own_colour(capsys):
    for i in range(len(look.COLORS)):
        assert cli.main(["new", f"a{i}", "--no-dream"]) == 0
    colors = [toml(f"a{i}")["look"]["color"] for i in range(len(look.COLORS))]
    assert sorted(colors) == sorted(look.COLORS)
    assert cli.main(["new", "one-more", "--no-dream"]) == 0  # none free: its first one
    assert toml("one-more")["look"] == look.generate("one-more")


def test_taken_counts_looks_that_are_not_saved():
    agent, _ = create.create("first", dream=False)
    file = agent.path / "agent.toml"
    file.write_text(file.read_text().split("[look]")[0])
    second, _ = create.create("second", dream=False)
    assert second.look == look.generate("second", "", [look.generate("first")["color"]])


def test_api_creates_with_a_look(call):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "drawn", "look": WHOLE})
    assert code == 201, data
    assert (data["look"], data["look_saved"], data["has_mission"]) == (WHOLE, True, False)
    assert toml("drawn")["look"] == WHOLE
    code, data = call("POST", "/agents", {"name": "left", "dream": False, "look": None})
    assert code == 201 and data["look_saved"] and data["look"] == toml("left")["look"]
    assert data["look"]["color"] != "teal"
    _, everyone = call("GET", "/status")
    assert {a["name"]: a["look"] for a in everyone["agents"]}["drawn"] == WHOLE


def test_api_creates_with_a_look_from_an_older_app(call):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "drawn", "look": OLD})
    assert code == 201, data
    assert toml("drawn")["look"] == OLD  # no shape written: the one its name gives is shown
    assert data["look"] == {**OLD, "shape": look.generate("drawn")["shape"]}


@pytest.mark.parametrize("value, message", [
    ("teal", "must be a table"),
    ({**WHOLE, "hat": "cap"}, "unknown keys"),
    ({k: v for k, v in WHOLE.items() if k != "shape"}, "missing: shape"),
    ({k: v for k, v in WHOLE.items() if k != "top"}, "missing: top"),
    ({k: v for k, v in OLD.items() if k != "eyes"}, "missing: shape"),
    ({k: v for k, v in OLD.items() if k != "top"}, "missing: shape, top"),
    ({}, "missing"),
    ({**OLD, "eyes": "BIG"}, "`look.eyes`"),
    ({**WHOLE, "shape": None}, "`look.shape`"),
])
def test_api_refuses_a_bad_look(call, value, message):  # noqa: F811
    code, data = call("POST", "/agents", {"name": "x", "look": value})
    assert code == 400 and message in data["error"]
    assert not (paths.agents_dir() / "x").exists()
