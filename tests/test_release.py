"""A release is not ready while the public pages still describe the previous one."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = (ROOT / "VERSION").read_text().strip()


def test_wiki_links_point_to_this_release():
    for name in ("install.md", "updates.md", "folders.md"):
        text = (ROOT / "wiki" / name).read_text()
        refs = set(re.findall(r"(?:ismanager/(?:blob/)?|--ref )v(\d+\.\d+\.\d+)", text))
        assert refs <= {VERSION}, name


def test_screenshots_were_retaken():
    assert (ROOT / "wiki/img/version.txt").read_text().strip() == VERSION, "run scripts/screenshots.py"


def test_changelog_describes_this_release():
    assert f"## {VERSION} " in (ROOT / "CHANGELOG.md").read_text()
