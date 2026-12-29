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


def test_worker_image_has_every_module_it_imports():
    """Dockerfile.worker copies a list of files, so a new import would only fail on the server."""
    copied = set(re.findall(r"app/(\w+)\.py", (ROOT / "Dockerfile.worker").read_text()))
    for name in copied:
        source = (ROOT / "app" / f"{name}.py").read_text()
        for one, many in re.findall(r"^\s*from \.(\w+) import|^\s*from \. import ([\w, ]+)", source, re.M):
            for module in ([one] if one else many.replace(" ", "").split(",")):
                assert module in copied, f"{name}.py imports {module}.py, add it to Dockerfile.worker"
