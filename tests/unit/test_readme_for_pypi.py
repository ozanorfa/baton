"""README.md is also the PyPI project page, which PyPI renders without the repository's files.

A relative link or image (`docs/HOW_TO_USE.md`, `docs/assets/logo.svg`) works on GitHub and is
broken on PyPI, so every target in the README must be absolute.
"""

import re
from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"

MARKDOWN_TARGET = re.compile(r"\]\(([^)\s]+)\)")
HTML_TARGET = re.compile(r'\b(?:src|href)="([^"]+)"')
ABSOLUTE = re.compile(r"^(?:https?:|mailto:|#)")


def _targets(text: str) -> list[str]:
    targets, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            targets += MARKDOWN_TARGET.findall(line) + HTML_TARGET.findall(line)
    return targets


def test_readme_has_links_and_images_to_check() -> None:
    targets = _targets(README.read_text(encoding="utf-8"))
    assert any("raw.githubusercontent.com" in t for t in targets)  # the logo and the demo
    assert len(targets) > 20


def test_readme_links_and_images_are_absolute_so_they_work_on_pypi() -> None:
    relative = [t for t in _targets(README.read_text(encoding="utf-8")) if not ABSOLUTE.match(t)]
    assert relative == [], (
        "PyPI renders README.md without the repo's files; use "
        "https://github.com/ozanorfa/baton/blob/main/<path> for links and "
        "https://raw.githubusercontent.com/ozanorfa/baton/main/<path> for images"
    )


def test_the_relative_target_check_catches_both_forms() -> None:
    sample = '[guide](docs/HOW_TO_USE.md) <img src="docs/assets/logo.svg"> [ok](https://x.y)'
    assert [t for t in _targets(sample) if not ABSOLUTE.match(t)] == [
        "docs/HOW_TO_USE.md",
        "docs/assets/logo.svg",
    ]
