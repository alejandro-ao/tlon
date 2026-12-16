"""`GET /agents/<name>/paths`: files to mention with `@` in a message."""

from tests.test_attachments import api  # noqa: F401
from tests.test_cli import make_agent
from tlon import mentions, registry


def test_paths_match_every_word_best_first(tmp_path, api, monkeypatch):  # noqa: F811
    root = make_agent(tmp_path / "a")
    registry.add(root)
    (root / "drafts" / "launch").mkdir(parents=True)
    (root / "drafts" / "launch" / "post.md").write_text("x")
    (root / "drafts" / "post-notes.md").write_text("x")
    (root / "outputs").mkdir()
    (root / "outputs" / "plot.png").write_text("x")  # gitignored by tlon, still listed
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "post.md").write_text("x")  # skipped, as in Tau
    (root / ".git").mkdir()
    (root / ".git" / "post").write_text("x")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "post.md").write_text("x")
    (root / "linked").symlink_to(tmp_path / "secret")  # listed, not followed

    code, data = api("GET", "/api/v1/agents/demo/paths?q=post")
    assert code == 200, data
    assert data == {"paths": [{"path": "drafts/post-notes.md", "kind": "file"},
                              {"path": "drafts/launch/post.md", "kind": "file"}],
                    "truncated": False, "partial": False}
    # Every word, `/` too; folders end with `/`.
    data = api("GET", "/api/v1/agents/demo/paths?q=drafts/launch")[1]
    assert [p["path"] for p in data["paths"]] == ["drafts/launch/", "drafts/launch/post.md"]
    assert data["paths"][0]["kind"] == "dir"
    # A folder picked (`…/`): what's in it, not the folder.
    data = api("GET", "/api/v1/agents/demo/paths?q=drafts/")[1]
    assert [p["path"] for p in data["paths"]] == [
        "drafts/launch/", "drafts/post-notes.md", "drafts/launch/post.md"]
    # No query: shallow first, then short.
    data = api("GET", "/api/v1/agents/demo/paths?limit=3")[1]
    assert [p["path"] for p in data["paths"]] == ["drafts/", "linked", "outputs/"]
    assert data["truncated"] is True
    assert [p["path"] for p in api("GET", "/api/v1/agents/demo/paths?q=plot")[1]["paths"]] == \
        ["outputs/plot.png"]

    monkeypatch.setattr(mentions, "SCAN_LIMIT", 3)
    assert api("GET", "/api/v1/agents/demo/paths")[1]["partial"] is True
    assert api("GET", "/api/v1/agents/demo/paths?limit=0")[0] == 400
    assert api("GET", "/api/v1/agents/ghost/paths")[0] == 404
