import pytest

from tlon import images

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24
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


def test_home_is_the_real_home(tmp_path, monkeypatch):
    """HOME given through a link: paths in either spelling are inside it."""
    real = tmp_path / "real-home"
    real.mkdir()
    (real / "pic.png").write_bytes(PNG)
    (tmp_path / "home-link").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "home-link"))
    for path in ["~/pic.png", f"{tmp_path}/home-link/pic.png", f"{real}/pic.png"]:
        stream, name, mime, size = images.open_image(path)
        with stream:
            assert (stream.read(), name, mime, size) == (PNG, "pic.png", "image/png", len(PNG))
