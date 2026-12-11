import http.client
import json
import os
import shutil
import stat
import threading
import unicodedata
import zlib
from urllib.parse import quote

import pytest

from tests.test_cli import make_agent
from tlon import images, registry, server

TOKEN = "secret-token"
IHDR = b"IHDR" + (1).to_bytes(4, "big") * 2 + b"\x08\x06\0\0\0"
PNG = (b"\x89PNG\r\n\x1a\n" + b"\0\0\0\x0d" + IHDR + zlib.crc32(IHDR).to_bytes(4, "big")
       + b"\0" * 12)
CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
MATPLOTLIB_SVG = (b'<?xml version="1.0" encoding="utf-8" standalone="no"?>\n'
                  b'<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"\n'
                  b'  "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n'
                  b'<svg xmlns:xlink="http://www.w3.org/1999/xlink" width="460pt">')


@pytest.mark.parametrize("head, mime", [
    (PNG, "image/png"),
    (b"\xff\xd8\xff\xe0\0\x10JFIF", "image/jpeg"),
    (b"GIF89a\x01\0", "image/gif"),
    (b"GIF87a\x01\0", "image/gif"),
    (b"RIFF\x24\0\0\0WEBPVP8 ", "image/webp"),
    (b"BM" + b"\0" * 12 + (40).to_bytes(4, "little"), "image/bmp"),
    (b"\0\0\0\x1cftypavif\0\0\0\0avifmif1miaf", "image/avif"),
    (b"\0\0\0\x1cftypmif1\0\0\0\0mif1avifmiaf", "image/avif"),  # avif as a compatible brand
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
    (b"\xef\xbb\xbf \n\t<?xml version='1.0'?><!-- made by hand --><svg>", "image/svg+xml"),
    (MATPLOTLIB_SVG, "image/svg+xml"),
    (b"<svg/>", "image/svg+xml"),
    (b'<!DOCTYPE svg PUBLIC "a>b" \'c[d]\'><svg/>', "image/svg+xml"),  # > and [ in quotes
    # A PNG's IHDR must be whole and its checksum right.
    (PNG[:29] + b"\0\0\0\0", None),
    (PNG[:20], None),
    # Not served: TIFF and HEIC (browsers can't show them), and anything that isn't an image.
    (b"II*\0\x08\0\0\0", None),
    (b"MM\0*\0\0\0\x08", None),
    (b"\0\0\0\x18ftypheic\0\0\0\0mif1heic", None),
    (b"BMW notes: the car is blue, the bike is red.", None),
    (b"hello", None),
    (b"", None),
    (b"<html><svg></svg></html>", None),
    (b"<svgx/>", None),
    (b"<?xml-stylesheet href='x.css'?><svg/>", None),
    (b"<?xml version='1.0'?><?xml-stylesheet href='x.css'?><svg/>", None),
    (b'<!DOCTYPE svg "><svg/>"><html/>', None),  # the <svg is inside a quoted string
    (b'<!DOCTYPE svg "never closed><svg/>', None),
    (b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg>&a;</svg>', None),
    (b"<!-- never closed <svg/>", None),
    (b" " * images.SNIFF + b"<svg/>", None),  # must start within the bytes sniffed
    (b"\x89PNG but not really", None),
])
def test_kind_by_magic_bytes(head, mime):
    assert images.kind(head[:images.SNIFF]) == mime


def test_svg_sniffing_is_linear():
    assert images.kind(b"<!---->" * 1000 + b" " * 1000) is None
    assert images.kind((b" " * 4000 + b"<!-- x -->") * 2) is None


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A temporary home folder (never the real one) with an agent registered."""
    user = tmp_path / "user"
    user.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("TLON_IMAGE_HOME", str(user))  # the test hook `tlon serve` reads
    registry.add(make_agent(tmp_path / "a"))
    return user


@pytest.fixture
def api(home):
    srv = server.make_server(0, TOKEN)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def get(path, agent="demo", route="image", token=TOKEN, raw_query=False):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        query = path if raw_query else quote(path, safe="")
        headers = {"Host": f"127.0.0.1:{port}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request("GET", f"/api/v1/agents/{agent}/{route}?path={query}", headers=headers)
        res = conn.getresponse()
        body = res.read()
        conn.close()
        if res.getheader("Content-Type") == "application/json":
            return res.status, json.loads(body), res
        return res.status, body, res

    yield get
    srv.shutdown()
    srv.server_close()


def test_serves_an_image_from_anywhere_in_home(home, api):
    folder = home / "Downloads" / "post-performance-2026-12-09"
    folder.mkdir(parents=True)
    (folder / "top-posts.png").write_bytes(PNG)
    for path in [f"{folder}/top-posts.png", "~/Downloads/post-performance-2026-12-09/top-posts.png",
                 f"{home}/Downloads/./x/../post-performance-2026-12-09//top-posts.png"]:
        code, body, res = api(path)
        assert code == 200 and body == PNG
        assert res.getheader("Content-Type") == "image/png"
        assert res.getheader("Content-Length") == str(len(PNG))
        assert res.getheader("X-Content-Type-Options") == "nosniff"
        assert res.getheader("Content-Security-Policy") == CSP
        assert res.getheader("Cache-Control") == "no-store"
        assert res.getheader("Access-Control-Allow-Origin") == "*"
        assert res.getheader("Content-Disposition") is None  # it may name a link's target
    # Names with spaces and other characters, encoded once in the query.
    (home / "Pictures").mkdir()
    (home / "Pictures" / "año 50% #1 + more.jpg").write_bytes(b"\xff\xd8\xff\xe0 jpeg")
    code, body, res = api("~/Pictures/año 50% #1 + more.jpg")
    assert code == 200 and res.getheader("Content-Type") == "image/jpeg"
    # The type is the file's, not its name's.
    (home / "chart.txt").write_bytes(PNG)
    assert api("~/chart.txt")[2].getheader("Content-Type") == "image/png"
    # A link inside home to an image inside home is followed.
    (home / "latest.png").symlink_to(folder / "top-posts.png")
    assert api("~/latest.png")[1] == PNG
    # Images inside the agent's own folder are under home too, when it is.
    agent = home / "agents" / "demo"
    agent.mkdir(parents=True)
    (agent / "plot.png").write_bytes(PNG)
    assert api("~/agents/demo/plot.png")[0] == 200
    # Dot-folders in general are fine: agents live in ~/.tlon.
    (home / ".tlon" / "agents" / "demo").mkdir(parents=True)
    (home / ".tlon" / "agents" / "demo" / "plot.png").write_bytes(PNG)
    assert api("~/.tlon/agents/demo/plot.png")[0] == 200


def test_svg_is_sandboxed(home, api):
    (home / "plot.svg").write_bytes(MATPLOTLIB_SVG + b"<script>alert(1)</script></svg>")
    code, body, res = api("~/plot.svg")
    assert code == 200 and res.getheader("Content-Type") == "image/svg+xml"
    assert res.getheader("Content-Security-Policy") == CSP
    assert res.getheader("X-Content-Type-Options") == "nosniff"


@pytest.mark.parametrize("path, code, reason", [
    ("", 400, "bad_path"),
    ("pic.png", 400, "bad_path"),
    ("./pic.png", 400, "bad_path"),
    ("~root/pic.png", 400, "bad_path"),
    ("~nosuchuserzz/pic.png", 400, "bad_path"),
    ("{home}/pic.png\x00", 400, "bad_path"),
    ("file:///{home}/pic.png", 400, "bad_path"),  # the app turns file: URLs into paths
    ("{tmp}/outside.png", 403, "outside_home"),
    ("/etc/passwd", 403, "outside_home"),
    ("/nowhere/at/all.png", 403, "outside_home"),
    ("~/../outside.png", 403, "outside_home"),
    ("{home}/../outside.png", 403, "outside_home"),
    ("~/out.png", 403, "outside_home"),  # a link that leads out
    ("~/dangling.png", 403, "outside_home"),  # a link out to nothing
    ("~/outdir/outside.png", 403, "outside_home"),  # a folder link that leads out
    ("~/repo/.git/pic.png", 403, "private"),
    ("~/repo/.GIT/pic.png", 403, "private"),
    ("~/repo/.Git/../pic.png", 403, "private"),
    ("~/.ssh/pic.png", 403, "private"),
    ("~/.SSH/pic.png", 403, "private"),
    ("~/.gnupg/pic.png", 403, "private"),
    ("~/.GnuPG/pic.png", 403, "private"),
    ("~/.\u017fsh/pic.png", 403, "private"),  # a long s: the same folder as .ssh on APFS
    ("~/Library/Keychains/pic.png", 403, "private"),
    ("~/library/KEYCHAINS/pic.png", 403, "private"),
    ("~/Library/Caches/pic.png", 403, "private"),  # all of ~/Library
    ("~/LIBRARY/Caches/pic.png", 403, "private"),
    ("~/Pictures/Photos Library.photoslibrary/originals/pic.png", 403, "private"),
    ("~/Pictures/Old.PhotosLibrary/pic.png", 403, "private"),
    ("~/key.png", 403, "private"),  # a link into ~/.ssh
    ("~/gitlink/pic.png", 403, "private"),  # a folder link into a .git
    ("~/notes.png", 403, "not_image"),
    ("~/scan.tiff", 403, "not_image"),
    ("~/photo.heic", 403, "not_image"),
    ("~/nope.png", 404, "missing"),
    ("~/Pictures", 404, "missing"),
    ("~", 404, "missing"),
    ("~/loop.png", 404, "missing"),
    ("~/pipe.png", 404, "missing"),  # a FIFO: opened without waiting, then refused
])
def test_refusals(tmp_path, home, api, path, code, reason):
    (tmp_path / "outside.png").write_bytes(PNG)
    (home / "out.png").symlink_to(tmp_path / "outside.png")
    (home / "dangling.png").symlink_to(tmp_path / "nothing.png")
    (home / "outdir").symlink_to(tmp_path)
    for folder in ["repo/.git", ".ssh", ".gnupg", "Library/Keychains", "Library/Caches",
                   "Pictures/Photos Library.photoslibrary/originals", "Pictures/Old.PhotosLibrary",
                   "Pictures"]:
        (home / folder).mkdir(parents=True, exist_ok=True)
        (home / folder / "pic.png").write_bytes(PNG)
    (home / "repo" / "pic.png").write_bytes(PNG)
    (home / "key.png").symlink_to(home / ".ssh" / "pic.png")
    (home / "gitlink").symlink_to(home / "repo" / ".git")
    (home / "notes.png").write_text("not an image")
    (home / "scan.tiff").write_bytes(b"II*\0\x08\0\0\0")
    (home / "photo.heic").write_bytes(b"\0\0\0\x18ftypheic\0\0\0\0mif1heic")
    (home / "loop.png").symlink_to(home / "loop.png")
    os.mkfifo(home / "pipe.png")

    status, data, _ = api(path.format(home=home, tmp=tmp_path))
    assert (status, data["reason"]) == (code, reason)
    assert set(data) == {"error", "reason"}
    assert str(tmp_path) not in data["error"] and "/" not in data["error"].replace("~/", "")


def test_size_limit(home, api, monkeypatch):
    monkeypatch.setattr(images, "LIMIT", len(PNG))
    (home / "fits.png").write_bytes(PNG)
    (home / "big.png").write_bytes(PNG + b"\0")
    assert api("~/fits.png")[0] == 200
    code, data, _ = api("~/big.png")
    assert (code, data["reason"]) == (413, "too_large")


def test_size_is_checked_before_reading(home, api, monkeypatch):
    def sniffed(head):
        raise AssertionError("read a file over the limit")

    monkeypatch.setattr(images, "kind", sniffed)
    monkeypatch.setattr(images, "LIMIT", 10)
    (home / "big.txt").write_text("not an image, and over the limit")
    code, data, _ = api("~/big.txt")
    assert (code, data["reason"]) == (413, "too_large")


def test_twenty_megabytes():
    assert images.LIMIT == 20 * 1024 * 1024


def test_unknown_agent(home, api):
    (home / "pic.png").write_bytes(PNG)
    code, data, _ = api("~/pic.png", agent="ghost")
    assert code == 404 and data == {"error": "unknown agent 'ghost'", "reason": "unknown_agent"}


def test_token_only_in_the_header(home, api):
    (home / "pic.png").write_bytes(PNG)
    assert api("~/pic.png", token="nope")[0] == 401
    path = f"~%2Fpic.png&token={TOKEN}"
    code, data, _ = api(path, token="", raw_query=True)
    assert code == 401 and data == {"error": "send the token in the Authorization header"}


def test_a_file_swapped_for_a_link_after_the_check_is_not_read(tmp_path, home, api,
                                                               monkeypatch):
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "pic.png").write_bytes(PNG + b"secret")
    (home / "pics").mkdir()
    (home / "pics" / "pic.png").write_bytes(PNG)
    resolve = images.resolve

    def swap_file(path):
        real = resolve(path)
        (home / "pics" / "pic.png").unlink()
        (home / "pics" / "pic.png").symlink_to(tmp_path / "secret" / "pic.png")
        return real

    monkeypatch.setattr(images, "resolve", swap_file)
    code, data, _ = api("~/pics/pic.png")
    assert (code, data["reason"]) == (404, "missing")  # O_NOFOLLOW: the link isn't followed

    def swap_folder(path):
        real = resolve(path)
        shutil.rmtree(home / "pics")
        (home / "pics").symlink_to(tmp_path / "secret")
        return real

    shutil.rmtree(home / "pics")
    (home / "pics").mkdir()
    (home / "pics" / "pic.png").write_bytes(PNG)
    monkeypatch.setattr(images, "resolve", swap_folder)
    code, data, _ = api("~/pics/pic.png")
    assert (code, data["reason"]) == (403, "outside_home")  # checked by what was opened


def test_errors_never_show_where(tmp_path, home, api, monkeypatch):
    (home / "locked.png").write_bytes(PNG)
    os.chmod(home / "locked.png", 0)
    try:
        if os.access(home / "locked.png", os.R_OK):
            pytest.skip("running as a user that reads everything")
        code, data, _ = api("~/locked.png")
        assert code == 500 and data == {"error": "couldn't read that file", "reason": "unreadable"}
    finally:
        os.chmod(home / "locked.png", 0o644)

    def broken(path):
        raise RuntimeError(str(tmp_path))

    monkeypatch.setattr(images, "open_image", broken)
    code, data, _ = api("~/locked.png")
    assert code == 500 and data == {"error": "tlon failed: RuntimeError", "reason": "failed"}


def test_home_is_the_real_home(tmp_path, monkeypatch):
    """HOME given through a link: paths in either spelling are inside it."""
    real = tmp_path / "real-home"
    real.mkdir()
    (real / "pic.png").write_bytes(PNG)
    (tmp_path / "home-link").symlink_to(real)
    monkeypatch.setattr(images, "user_home", lambda: str(tmp_path / "home-link"))
    for path in ["~/pic.png", f"{tmp_path}/home-link/pic.png", f"{real}/pic.png"]:
        stream, mime, size = images.open_image(path)
        with stream:
            assert (stream.read(), mime, size) == (PNG, "image/png", len(PNG))


def test_raw_is_unchanged(home, api):
    """`/raw` still refuses what's outside the agent's folder, even an image in home."""
    (home / "pic.png").write_bytes(PNG)
    assert api("~/pic.png")[0] == 200
    code, data, _ = api(f"{home}/pic.png", route="raw")
    assert code == 403 and data["reason"] == "outside"


def test_home_comes_from_the_user_database(monkeypatch):
    import pwd
    monkeypatch.setenv("HOME", "/somewhere/else")
    monkeypatch.delenv("TLON_IMAGE_HOME", raising=False)
    assert images.user_home() == pwd.getpwuid(os.getuid()).pw_dir
    monkeypatch.setenv("TLON_IMAGE_HOME", "/test/home")
    assert images.user_home() == "/test/home"


@pytest.mark.parametrize("given", ["", "/", "relative", "//"])
def test_a_bad_image_home_serves_nothing(tmp_path, monkeypatch, given):
    """`TLON_IMAGE_HOME` follows the same rules as the real home: absolute and not `/`."""
    (tmp_path / "pic.png").write_bytes(PNG)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TLON_IMAGE_HOME", given)
    for path in [f"{tmp_path}/pic.png", "~/pic.png", "/etc/hosts"]:
        with pytest.raises(images.Refused) as refused:
            images.open_image(path)
        assert refused.value.reason in {"outside_home", "bad_path"}


@pytest.mark.parametrize("given", ["", "/", "relative", "//"])
def test_no_usable_home_serves_nothing(tmp_path, monkeypatch, given):
    (tmp_path / "pic.png").write_bytes(PNG)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(images, "user_home", lambda: given)
    for path in [f"{tmp_path}/pic.png", "~/pic.png", "/etc/hosts"]:
        with pytest.raises(images.Refused) as refused:
            images.open_image(path)
        assert refused.value.reason in {"outside_home", "bad_path"}


def test_home_spelled_another_way(tmp_path, monkeypatch):
    """Home is matched ignoring case and Unicode normalisation, as macOS names are."""
    real = tmp_path / unicodedata.normalize("NFC", "Jos\u00e9")
    real.mkdir()
    (real / "pic.png").write_bytes(PNG)
    nfd = unicodedata.normalize("NFD", real.name)
    upper = real.name.upper()
    if not (tmp_path / nfd).exists() or not (tmp_path / upper).exists():
        pytest.skip("a file system that tells case or normalisation apart")
    for home in [str(real), str(tmp_path / nfd), str(tmp_path / upper)]:
        monkeypatch.setattr(images, "user_home", lambda home=home: home)
        for path in [f"{tmp_path}/{nfd}/pic.png", f"{tmp_path}/{upper}/pic.png", "~/pic.png"]:
            stream, mime, _ = images.open_image(path)
            with stream:
                assert stream.read() == PNG and mime == "image/png"


def test_hard_links_are_refused(tmp_path, home, api):
    (home / ".ssh").mkdir()
    (home / ".ssh" / "pic.png").write_bytes(PNG + b"private")
    (tmp_path / "outside.png").write_bytes(PNG + b"outside")
    os.link(home / ".ssh" / "pic.png", home / "to-ssh.png")
    os.link(tmp_path / "outside.png", home / "to-outside.png")
    (home / "a.png").write_bytes(PNG)
    os.link(home / "a.png", home / "b.png")  # even both in plain sight: its other name is unknown
    for path in ["~/to-ssh.png", "~/to-outside.png", "~/a.png", "~/b.png"]:
        code, data, _ = api(path)
        assert (code, data["reason"]) == (403, "linked")
    (home / "b.png").unlink()
    assert api("~/a.png")[0] == 200


@pytest.mark.skipif(not hasattr(os, "chflags"), reason="no file flags")
def test_cloud_files_are_not_downloaded(home, api, monkeypatch):
    """A dataless file (in iCloud, not on this Mac) is refused before it's read; a flag a test
    can set stands in for SF_DATALESS, which only the system sets."""
    monkeypatch.setattr(images, "DATALESS", stat.UF_NODUMP)
    (home / "cloud.png").write_bytes(PNG)
    os.chflags(home / "cloud.png", stat.UF_NODUMP)
    code, data, _ = api("~/cloud.png")
    assert (code, data["reason"]) == (403, "not_downloaded")
    os.chflags(home / "cloud.png", 0)
    assert api("~/cloud.png")[0] == 200


def test_a_forged_header_is_served_as_that_image(home, api):
    """Only the start is checked: what follows a valid header isn't (a documented limit). It's
    sent as an image, which nosniff and the CSP keep from being read as anything else."""
    (home / "poly.png").write_bytes(PNG + b"-----BEGIN OPENSSH PRIVATE KEY-----")
    code, _, res = api("~/poly.png")
    assert code == 200 and res.getheader("Content-Type") == "image/png"
