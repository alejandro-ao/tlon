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
                                 "{tmp}/elsewhere", "/etc"])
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


def swap_after_check(monkeypatch, tmp_path, name, swap):
    """Run `swap` right after `attachments.inside` passes a path ending in `name`: another
    process changing the folder between tlon's check and its use."""
    real_inside = attachments.inside

    def racing(root, path):
        checked = real_inside(root, path)
        if path.as_posix().endswith(name):
            swap()
        return checked

    monkeypatch.setattr(attachments, "inside", racing)


def test_a_folder_swapped_for_a_link_out_after_the_check_is_refused(tmp_path, monkeypatch):
    root = tree(tmp_path)
    (root / "sub" / "inner").mkdir()
    (root / "sub" / "inner" / "ok.txt").write_text("ok")
    (tmp_path / "elsewhere" / "inner").mkdir()
    (tmp_path / "elsewhere" / "inner" / "id_rsa").write_text("secret")

    def swap():
        (root / "sub").rename(root / "sub.old")
        (root / "sub").symlink_to(tmp_path / "elsewhere")

    swap_after_check(monkeypatch, tmp_path, "sub/inner", swap)
    with pytest.raises(attachments.Outside):
        folders.listing(root, "sub/inner")
    with pytest.raises(attachments.Outside):  # /raw too
        attachments.open_file(root, "sub/inner/id_rsa")


def test_a_link_changed_after_the_check_is_left_out(tmp_path, monkeypatch):
    root = tree(tmp_path)
    (root / "posts").symlink_to(root / "drafts")

    def swap():
        (root / "posts").unlink()
        (root / "posts").symlink_to(tmp_path / "elsewhere")

    swap_after_check(monkeypatch, tmp_path, "/posts", swap)
    got = folders.listing(root, "")
    assert "posts" not in names(got) and got["total"] == len(got["entries"])


def test_raw_opens_what_it_checked(tmp_path):
    root = tree(tmp_path)
    stream, real = attachments.open_file(root, "drafts/post/README.md")
    with stream:
        assert stream.read() == b"# Post" and real.name == "README.md"
    for missing in ["drafts", "nope.md", "a\x00b", ""]:
        with pytest.raises(FileNotFoundError):
            attachments.open_file(root, missing)


def test_tilde_is_a_name(tmp_path):
    root = tree(tmp_path)
    (root / "~foo").mkdir()
    (root / "~foo" / "a.md").write_text("a")
    (root / "~").mkdir()
    (root / "~" / "x").mkdir()
    assert names(folders.listing(root, "~foo")) == ["a.md"]
    assert folders.listing(root, "~")["path"] == "~"
    assert folders.listing(root, "~/x")["path"] == "~/x"
    for missing in ["~nosuchuserzz", "~nosuchuserzz/x", "~root"]:
        with pytest.raises(FileNotFoundError):
            folders.listing(root, missing)
    stream, _ = attachments.open_file(root, "~foo/a.md")
    stream.close()


@pytest.mark.parametrize("probe", ["../plaindir/../agent", "../missing/../agent",
                                   "../linkdir/../agent", "../linkdir/../agents/agent",
                                   "drafts/../../agent"])
def test_paths_leaving_the_folder_by_name_are_refused_before_the_disk(tmp_path, probe):
    """Whether `..` from a name outside leads back can't be learned: it's refused unread."""
    root = tree(tmp_path)
    (tmp_path / "plaindir").mkdir()
    (tmp_path / "linkdir").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(attachments.Outside):
        folders.listing(root, probe)
    with pytest.raises(attachments.Outside):
        attachments.open_file(root, probe + "/MISSION.md")


def test_link_loops_and_links_to_git_are_left_out(tmp_path):
    root = tree(tmp_path)
    (root / "loop").symlink_to("loop")
    (root / "a").symlink_to("b")
    (root / "b").symlink_to("a")
    (root / "g").symlink_to(root / "sub" / ".GIT")
    (root / "head").symlink_to(root / "sub" / ".GIT" / "HEAD")
    got = names(folders.listing(root, ""))
    assert not {"loop", "a", "b", "g", "head"} & set(got)
    for missing in ["loop", "loop/x", "a"]:
        with pytest.raises(FileNotFoundError):
            folders.listing(root, missing)
        with pytest.raises(FileNotFoundError):
            attachments.open_file(root, missing)
    for bad in ["g", "head"]:
        with pytest.raises(attachments.Outside):
            folders.listing(root, bad)
        with pytest.raises(attachments.Outside):
            attachments.open_file(root, bad)


def test_offset_pages_and_stats_only_the_page(tmp_path, monkeypatch):
    root = tree(tmp_path)
    full = folders.listing(root, "")
    assert full["offset"] == 0 and full["total"] == len(full["entries"]) == 9
    stated = []
    real_entry = folders._entry
    monkeypatch.setattr(folders, "_entry", lambda key, prefix: stated.append(key[2])
                        or real_entry(key, prefix))
    pages = [folders.listing(root, "", offset, limit=4) for offset in (0, 4, 8, 12)]
    assert [p["truncated"] for p in pages] == [True, True, False, False]
    assert all(p["total"] == 9 for p in pages) and [p["offset"] for p in pages] == [0, 4, 8, 12]
    assert sum((p["entries"] for p in pages), []) == full["entries"]
    assert stated == names(full)  # each entry stat'ed once, on its page


def test_paths_come_back_in_the_case_on_disk(tmp_path):
    root = tree(tmp_path)
    if not (root / "DRAFTS").exists():
        pytest.skip("case-sensitive file system")
    got = folders.listing(root, "DRAFTS/POST")
    assert got["path"] == "drafts/post"
    assert [e["path"] for e in got["entries"]] == ["drafts/post/chart.png",
                                                   "drafts/post/README.md"]
    assert attachments.open_file(root, "MISSION.MD")[1].name == "MISSION.md"


def test_a_time_out_of_range_is_null():
    """APFS stores times up to 2262, but other file systems allow more than datetime does."""
    assert folders._iso(0) == "1970-01-01T00:00:00+00:00"
    assert folders._iso(2**40) is None and folders._iso(-(2**40)) is None
