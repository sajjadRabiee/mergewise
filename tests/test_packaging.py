"""The PyPI long description: the README with every relative image and link made absolute.

PyPI cannot resolve paths relative to the repository, so the build (hatch-fancy-pypi-readme) rewrites them with the
substitutions in pyproject.toml. These tests apply the same substitutions, offline, and check the result.
"""
import re
import tomllib
from pathlib import Path

import mergewise

ROOT = Path(__file__).resolve().parents[1]
RAW = "https://raw.githubusercontent.com/sajjadRabiee/mergewise/main/"
BLOB = "https://github.com/sajjadRabiee/mergewise/blob/main/"
README_URL = "https://github.com/sajjadRabiee/mergewise#"
PYPI_BADGE = "https://img.shields.io/pypi/v/mergewise"
LIVE_BADGES = ("https://github.com/sajjadRabiee/mergewise/actions/workflows/", PYPI_BADGE)


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def long_description() -> str:
    cfg = _pyproject()["tool"]["hatch"]["metadata"]["hooks"]["fancy-pypi-readme"]
    text = "".join((ROOT / f["path"]).read_text() for f in cfg["fragments"])
    for sub in cfg["substitutions"]:
        text = re.sub(sub["pattern"], sub["replacement"], text)
    return text


def _images(text: str) -> list[str]:
    return [a or b for a, b in re.findall(r'<img[^>]* src="([^"]+)"|!\[[^\]]*\]\(([^)\s]+)\)', text)]


def _links(text: str) -> list[str]:
    return [a or b for a, b in re.findall(r'<a[^>]* href="([^"]+)"|(?<!!)\[[^\]]*\]\(([^)\s]+)\)', text)]


def test_the_long_description_has_no_relative_image_or_link():
    text = long_description()
    relative = [u for u in _images(text) + _links(text) if not u.startswith("https://")]
    assert not relative, relative


def test_images_are_raw_files_that_exist():
    for url in _images(long_description()):
        if url.startswith(LIVE_BADGES):  # live status that a committed file cannot show
            continue
        assert url.startswith(RAW), url
        assert (ROOT / url.removeprefix(RAW)).is_file(), url


def test_links_to_repo_files_and_sections_resolve():
    text = long_description()
    anchors = {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-")
               for h in re.findall(r"^#+ (.+)$", text, re.MULTILINE)}
    for url in _links(text):
        if url.startswith(BLOB):
            assert (ROOT / url.removeprefix(BLOB)).exists(), url
        elif url.startswith(README_URL):
            assert url.removeprefix(README_URL) in anchors, url


def test_the_github_readme_stays_relative():
    readme = (ROOT / "README.md").read_text()
    assert 'src="docs/images/architecture.svg"' in readme and "](CONTRIBUTING.md)" in readme


def test_version_is_single_sourced_and_a_pre_release():
    project = _pyproject()["project"]
    assert "version" in project["dynamic"] and "version" not in project
    assert _pyproject()["tool"]["hatch"]["version"]["path"] == "src/mergewise/__init__.py"
    assert mergewise.__version__ == "0.1.0a1"


def test_no_license_classifier_next_to_the_license_expression():
    project = _pyproject()["project"]
    assert project["license"] == "MIT"
    assert not [c for c in project["classifiers"] if c.startswith("License ::")]


def test_the_readme_installs_the_release_from_pypi_and_shows_its_version():
    readme = (ROOT / "README.md").read_text()
    assert f'<a href="https://pypi.org/project/mergewise/"><img src="{PYPI_BADGE}' in readme
    quick = readme[readme.index("## Quick start"):readme.index("## How it works")]
    assert "\npipx install mergewise\n" in quick and "uv tool install mergewise" in quick
    assert "--pre" not in quick and "not on PyPI" not in quick and "3.12" in quick


def test_the_site_installs_the_release_from_pypi():
    page = (ROOT / "site" / "index.html").read_text()
    assert "<code>pipx install mergewise</code>" in page and "<code>uv tool install mergewise</code>" in page
    assert "not on PyPI" not in page and "git+https://github.com/sajjadRabiee/mergewise.git" in page
