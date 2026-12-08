import re
from collections import Counter
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "dashboard" / "static"
SCRIPT_TAG = re.compile(r'<script src="/static/([^"]+\.js)"></script>')
TOP_LEVEL_DECLARATION = re.compile(r"^(?:async\s+)?(?:function\*?|const|let|var|class)\s+([A-Za-z_$][\w$]*)", re.MULTILINE)


def page_scripts() -> list[Path]:
    return [STATIC_DIR / name for name in SCRIPT_TAG.findall((STATIC_DIR / "index.html").read_text())]


def top_level_names(script: Path) -> list[str]:
    return TOP_LEVEL_DECLARATION.findall(script.read_text())


def test_the_page_loads_more_than_one_script():
    assert len(page_scripts()) > 1


def test_no_two_page_scripts_declare_the_same_top_level_name():
    # The page's scripts are classic scripts sharing one global scope: a function declared again in a later script silently replaces the earlier
    # one for every caller, and a const declared twice stops the later script from loading at all.
    declared = Counter(name for script in page_scripts() for name in set(top_level_names(script)))
    assert [name for name, count in declared.items() if count > 1] == []
