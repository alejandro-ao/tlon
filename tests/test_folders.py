from datetime import datetime

import pytest

from tlon import attachments, folders


def tree(tmp_path):
    """An agent folder with folders, files, dotfiles, a .git, and links in and out."""
    root = tmp_path / "agent"
    (root / "drafts" / "post").mkdir(parents=True)
    (root / "drafts" / "post" / "README.md").write_text("# Post")
    (root / "drafts" / "post" / "chart.png").write_bytes(b"\x89PNG")
    (root / "Zeta").mkdir()
    (root / "alpha").mkdir()
    (root / "MISSION.md").write_text("mission")
    (root / "b.json").write_text("{}")
    (root / "_x.weird").write_text("x")
    (root / "Makefile").write_text("all:")
    (root / ".gitignore").write_text("*.log\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]")
    (root / "sub" / ".GIT").mkdir(parents=True)  # a nested repository, in another case
    (root / "sub" / ".GIT" / "HEAD").write_text("ref: refs/heads/main")
    (root / "sub" / "notes.txt").write_text("notes")
    (tmp_path / "secret.txt").write_text("secret")
    (tmp_path / "elsewhere").mkdir()
    return root


def names(listing):
    return [e["name"] for e in listing["entries"]]


def test_root_listing_sorts_folders_first_ignoring_case(tmp_path):
    root = tree(tmp_path)
    got = folders.listing(root, "")
    assert got["path"] == "" and got["truncated"] is False
    assert names(got) == ["alpha", "drafts", "sub", "Zeta",
                          ".gitignore", "_x.weird", "b.json", "Makefile", "MISSION.md"]
    by_name = {e["name"]: e for e in got["entries"]}
    assert by_name["drafts"] == {"name": "drafts", "path": "drafts", "kind": "dir",
                                 "bytes": None, "modified": by_name["drafts"]["modified"],
                                 "type": None}
    assert by_name["MISSION.md"]["kind"] == "file" and by_name["MISSION.md"]["bytes"] == 7
    assert by_name[".gitignore"]["path"] == ".gitignore"  # dotfiles are listed
    when = datetime.fromisoformat(by_name["MISSION.md"]["modified"])
    assert when.utcoffset().total_seconds() == 0
    assert folders.listing(root) == got


def test_mime_types(tmp_path):
    root = tree(tmp_path)
    types = {e["name"]: e["type"] for e in folders.listing(root, "")["entries"]}
    assert types["MISSION.md"] == "text/markdown"
    assert types["b.json"] == "application/json"
    assert types["_x.weird"] is None and types["Makefile"] is None
    assert types["alpha"] is None
    post = folders.listing(root, "drafts/post")["entries"]
    assert [(e["name"], e["type"]) for e in post] == [("chart.png", "image/png"),
                                                      ("README.md", "text/markdown")]


def test_nested_folder(tmp_path):
    root = tree(tmp_path)
    got = folders.listing(root, "drafts/post")
    assert got["path"] == "drafts/post"
    assert [e["path"] for e in got["entries"]] == ["drafts/post/chart.png",
                                                   "drafts/post/README.md"]
    assert folders.listing(root, "drafts/post/") == got
    assert folders.listing(root, str(root / "drafts" / "post")) == got  # absolute inside
    assert names(folders.listing(root, "drafts")) == ["post"]


def test_git_is_hidden_and_refused(tmp_path):
    root = tree(tmp_path)
    assert ".git" not in names(folders.listing(root, ""))
    assert names(folders.listing(root, "sub")) == ["notes.txt"]  # .GIT hidden too
    for bad in [".git", ".GIT", ".git/", "sub/.GIT", "sub/.git", "sub/.Git"]:
        with pytest.raises(attachments.Outside):
            folders.listing(root, bad)


def test_links(tmp_path):
    root = tree(tmp_path)
    (root / "in.md").symlink_to(root / "MISSION.md")
    (root / "posts").symlink_to(root / "drafts")
    (root / "out.txt").symlink_to(tmp_path / "secret.txt")
    (root / "outdir").symlink_to(tmp_path / "elsewhere")
    (root / "gitlink").symlink_to(root / ".git" / "config")
    (root / "broken.md").symlink_to(root / "gone.md")
    got = folders.listing(root, "")
    by_name = {e["name"]: e for e in got["entries"]}
    for left_out in ["out.txt", "outdir", "gitlink", "broken.md"]:
        assert left_out not in by_name
    # Links to folders sort with the folders; bytes and type describe the target.
    assert names(got)[:5] == ["alpha", "drafts", "posts", "sub", "Zeta"]
    assert by_name["posts"]["kind"] == "link" and by_name["posts"]["bytes"] is None
    assert by_name["posts"]["type"] is None and by_name["posts"]["path"] == "posts"
    assert by_name["in.md"] == {**by_name["in.md"], "kind": "link", "bytes": 7,
                                "type": "text/markdown", "path": "in.md"}
    # A folder reached through a link inside is listed under its real path.
    assert folders.listing(root, "posts")["path"] == "drafts"
    with pytest.raises(attachments.Outside):
        folders.listing(root, "outdir")


@pytest.mark.parametrize("bad", ["..", "../elsewhere", "drafts/../..", "drafts/../../elsewhere",
                                 "{tmp}/elsewhere", "/etc", "~"])
def test_paths_out_of_the_folder_are_refused(tmp_path, bad):
    root = tree(tmp_path)
    with pytest.raises(attachments.Outside):
        folders.listing(root, bad.format(tmp=tmp_path))


@pytest.mark.parametrize("missing", ["nope", "drafts/nope", "MISSION.md", "drafts/post/README.md",
                                     "a\x00b"])
def test_missing_or_not_a_folder(tmp_path, missing):
    root = tree(tmp_path)
    with pytest.raises(FileNotFoundError):
        folders.listing(root, missing)


def test_truncation(tmp_path, monkeypatch):
    root = tree(tmp_path)
    full = names(folders.listing(root, ""))
    monkeypatch.setattr(folders, "LIMIT", 3)
    got = folders.listing(root, "")
    assert names(got) == full[:3] and got["truncated"] is True
    assert folders.listing(root, "", limit=len(full))["truncated"] is False
    assert folders.listing(root, "", limit=len(full) - 1)["truncated"] is True
