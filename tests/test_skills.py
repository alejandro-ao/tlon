"""A skill's own files through `/agents/<name>/skills/<skill>/…`: listing, reading and saving
any file of a skill, linked ones included, confined to the skill's real folder; and which
agents share a skill (`shared_by`). Uses test_context's repositories: a home with alpha (whose
`ledger` skill links to another repository and `dreaming` to the shared one) and beta."""
# ruff: noqa: F811 (fixtures are imported, then taken as arguments)

import http.client
import json
import threading

from tests.test_context import call, git, head, status, world, write  # noqa: F401
from tlon import context, registry, server


def _gamma(world):
    """A third agent linking the same ledger and dreaming skills as alpha."""
    gamma = world.home / "agents" / "gamma"
    write(gamma / "agent.toml", 'name = "gamma"\ncontext = []\nskills = "skills"\n')
    (gamma / "skills").mkdir()
    (gamma / "skills" / "ledger").symlink_to(world.other / "skills" / "ledger")
    (gamma / "skills" / "dreaming").symlink_to("../../../shared/skills/dreaming")
    git(world.home, "add", "agents/gamma")
    git(world.home, "commit", "-q", "-m", "gamma: create agent")
    return gamma


def test_agents_say_who_shares_a_skill(world, call):
    _gamma(world)
    code, alpha = call("GET", "/agents/alpha")
    assert code == 200
    found = {s["name"]: s for s in alpha["skills"]}
    assert found["ledger"]["shared_by"] == ["gamma"] and found["ledger"]["link"]
    assert found["dreaming"]["shared_by"] == ["gamma"]
    assert found["writing"] == {"name": "writing", "link": None, "shared_by": []}
    gamma = next(a for a in call("GET", "/status")[1]["agents"] if a["name"] == "gamma")
    assert {s["name"]: s["shared_by"] for s in gamma["skills"]} == \
        {"dreaming": ["alpha"], "ledger": ["alpha"]}


def test_list_and_read_a_linked_skill(world, call, tmp_path):
    _gamma(world)
    ledger = world.other / "skills" / "ledger"
    write(ledger / "scripts" / "search.py", "print('hi')\n")
    (tmp_path / "secret.txt").write_text("secret")
    (ledger / "leak").symlink_to(tmp_path / "secret.txt")  # a link out of the skill
    (ledger / "readme").symlink_to("SKILL.md")  # a link that stays in it

    code, data = call("GET", "/agents/alpha/skills/ledger/dir")
    assert code == 200 and data["skill"] == "ledger" and data["path"] == ""
    assert [(e["name"], e["kind"]) for e in data["entries"]] == [
        ("scripts", "dir"), ("readme", "link"), ("SKILL.md", "file")]
    code, data = call("GET", "/agents/alpha/skills/ledger/dir?path=scripts")
    assert code == 200 and [e["path"] for e in data["entries"]] == ["scripts/search.py"]

    code, data = call("GET", "/agents/alpha/skills/ledger/files?path=scripts/search.py")
    assert code == 200
    assert data == {"skill": "ledger", "path": "scripts/search.py", "text": "print('hi')\n",
                    "hash": context._hash(b"print('hi')\n"), "editable": True,
                    "link": str(ledger.resolve()), "repo": data["repo"],
                    "shared_by": ["gamma"]}
    assert data["repo"].endswith("ledger-repo")
    assert call("GET", "/agents/alpha/skills/ledger/files?path=readme")[1]["path"] == "SKILL.md"

    # Nothing out of the skill's folder: `..`, a link that leads out, its repository's .git.
    for path in ("../../skills/ledger/SKILL.md", "../ledger/SKILL.md", "leak",
                 "/etc/hosts", "../../.git/config"):
        code, data = call("GET", f"/agents/alpha/skills/ledger/files?path={path}")
        assert code == 403 and data["reason"] == "outside", path
        assert str(tmp_path) not in data["error"]
    assert call("GET", "/agents/alpha/skills/ledger/dir?path=..")[0] == 403
    assert call("GET", "/agents/alpha/skills/ledger/files?path=nope.md")[0] == 404
    assert call("GET", "/agents/alpha/skills/nope/dir")[1]["reason"] == "missing"
    assert call("GET", "/agents/alpha/skills/..%2Fwriting/dir")[0] == 404
    assert call("GET", "/agents/ghost/skills/ledger/dir")[0] == 404


def _raw(world, path):
    srv = server.make_server(0, "secret-token")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", f"/api/v1{path}", headers={
            "Host": f"127.0.0.1:{port}", "Authorization": "Bearer secret-token"})
        res = conn.getresponse()
        return res.status, res.getheader("Content-Type"), res.read()
    finally:
        srv.shutdown()
        srv.server_close()


def test_raw_serves_a_skill_file_and_nothing_out_of_it(world, tmp_path):
    ledger = world.other / "skills" / "ledger"
    (tmp_path / "secret.txt").write_text("secret")
    (ledger / "leak").symlink_to(tmp_path / "secret.txt")
    code, kind, body = _raw(world, "/agents/alpha/skills/ledger/raw?path=SKILL.md")
    assert code == 200 and body == (ledger / "SKILL.md").read_bytes()
    code, _, body = _raw(world, "/agents/alpha/skills/ledger/raw?path=leak")
    assert code == 403 and json.loads(body)["reason"] == "outside"
    code, _, body = _raw(world, "/agents/alpha/skills/ledger/raw?path=nope")
    assert code == 404 and json.loads(body)["reason"] == "missing"


def _save(call, agent, skill, path, text, message="update", base=None, **extra):
    if base is None:
        base = call("GET", f"/agents/{agent}/skills/{skill}/files?path={path}")[1]["hash"]
    return call("PUT", f"/agents/{agent}/skills/{skill}/files?path={path}",
                {"text": text, "base": base, "message": message, **extra})


def test_save_a_file_of_a_skill_in_another_repository(world, call):
    ledger = world.other / "skills" / "ledger"
    write(ledger / "notes.md", "notes\n")
    write(world.other / "unrelated.md", "theirs\n")
    git(world.other, "add", "skills/ledger/notes.md")
    git(world.other, "commit", "-q", "-m", "notes")
    write(world.other / "staged.md", "staged by someone\n")
    git(world.other, "add", "staged.md")  # someone else's staged work
    home_head = head(world.home)

    code, data = _save(call, "alpha", "ledger", "notes.md", "notes\nmore\n", "add a note")
    assert code == 200, data
    assert data["skill"] == "ledger" and data["path"] == "notes.md"
    assert data["commit"]["subject"] == "alpha: add a note" and data["commit"]["by"] == "you"
    assert git(world.other, "show", "--name-only", "--format=", "HEAD") == \
        "skills/ledger/notes.md"
    assert git(world.other, "log", "-1", "--format=%B").endswith("Edited-in: tlon-app")
    assert (ledger / "notes.md").read_text() == "notes\nmore\n"
    assert sorted(status(world.other).splitlines()) == ["?? unrelated.md", "A  staged.md"]
    assert head(world.home) == home_head  # the agent's own repository isn't touched

    # A stale base: 409, and who changed it.
    code, data = _save(call, "alpha", "ledger", "notes.md", "x\n", base="0" * 64)
    assert code == 409 and data["reason"] == "changed"
    assert data["changed_by"]["subject"] == "alpha: add a note"
    # The agent writing it, uncommitted: 409.
    write(ledger / "notes.md", "the agent is writing\n")
    code, data = _save(call, "alpha", "ledger", "notes.md", "y\n")
    assert code == 409 and data["reason"] == "uncommitted"
    # Out of the skill: never written.
    code, data = _save(call, "alpha", "ledger", "../../unrelated.md", "z\n", base="0" * 64)
    assert code == 403 and (world.other / "unrelated.md").read_text() == "theirs\n"


def test_save_a_shared_skill_commits_and_pushes_only_it(world, call):
    _gamma(world)
    write(world.beta / "MEMORY.md", "beta is mid-run\n")
    git(world.home, "add", "agents/beta/MEMORY.md")  # another agent's staged work
    dreaming = world.home / "shared" / "skills" / "dreaming" / "SKILL.md"
    git(world.home, "push", "-q", "origin", "HEAD")

    code, data = _save(call, "gamma", "dreaming", "SKILL.md", dreaming.read_text() + "More.\n",
                       "dream better", push=True)
    assert code == 200, data
    assert data["pushed"] is True and data["path"] == "SKILL.md"
    assert git(world.home, "show", "--name-only", "--format=", "HEAD") == \
        "shared/skills/dreaming/SKILL.md"
    assert git(world.remote, "rev-parse", "HEAD") == data["commit"]["sha"]
    assert status(world.home).splitlines() == ["M  agents/beta/MEMORY.md"]
    assert dreaming.read_text().endswith("More.\n")
    # Every agent linking it sees the change.
    alpha = registry.get("alpha").skills / "dreaming" / "SKILL.md"
    assert alpha.read_text().endswith("More.\n")


def test_a_full_size_skill_file_can_be_saved(world, call):
    notes = world.other / "skills" / "ledger" / "notes.md"
    write(notes, "\x01" * context.MAX_TEXT)  # 6 bytes each in JSON
    git(world.other, "add", "-A")
    git(world.other, "commit", "-q", "-m", "notes")
    new = "b" + "\x01" * (context.MAX_TEXT - 1)
    code, data = _save(call, "alpha", "ledger", "notes.md", new)
    assert code == 200, data
    assert notes.read_text() == new


def test_skill_files_that_cannot_be_saved(world, call):
    ledger = world.other / "skills" / "ledger"
    (ledger / "logo.bin").write_bytes(b"\xff\xfe\x00")
    git(world.other, "add", "-A")
    git(world.other, "commit", "-q", "-m", "logo")
    code, data = call("GET", "/agents/alpha/skills/ledger/files?path=logo.bin")
    assert code == 200 and data["editable"] is False
    code, data = _save(call, "alpha", "ledger", "logo.bin", "text")
    assert code == 400
    code, data = call("PUT", "/agents/alpha/skills/ledger/files?path=SKILL.md",
                      {"text": "x", "base": "0" * 64})
    assert code == 400  # no message
