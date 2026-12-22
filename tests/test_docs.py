"""docs/architecture.md keeps up with the code: every module has its row in the page's table,
and its place in the picture above it."""

import re
from pathlib import Path

import tlon

ROOT = Path(__file__).parents[1]
MODULES = sorted(p.stem for p in Path(tlon.__file__).parent.glob("*.py") if p.stem != "__init__")


def test_every_module_has_a_row_in_the_architecture_page():
    page = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    rows = set(re.findall(r"^\| `(\w+)` \|", page, re.MULTILINE))
    missing = [m for m in MODULES if m not in rows]
    assert not missing, f"add a row to the module table in docs/architecture.md for: {missing}"


def test_every_module_is_in_the_modules_diagram():
    file = ROOT / "docs" / "assets" / "architecture" / "modules.svg"
    text = re.findall(r'class="m">([^<]*)<', file.read_text(encoding="utf-8"))
    missing = [m for m in MODULES if m not in " ".join(text).split()]
    assert not missing, f"add these to docs/assets/architecture/modules.svg: {missing}"
