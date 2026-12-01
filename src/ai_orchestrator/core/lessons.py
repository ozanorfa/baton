"""Project lessons: rules the user kept from past reviews (ADR-042).

The smallest honest version of "memory": a plain markdown list in
`.ai/lessons.md`, written only by the user (`batonai learn`), read by every
stage as part of the project layer. Nothing is learned automatically — a
finding becomes a lesson because a person decided it should, and deleting a
line forgets it. The file is meant to be committed with the project.
"""

import re
from pathlib import Path

HEADER = (
    "# Lessons from past reviews\n\n"
    "<!-- Rules this project kept from earlier reviews. Every baton stage reads this\n"
    "     file, so keep each line short and specific. Edit or delete freely;\n"
    "     `batonai learn` appends here. -->\n\n"
)
_SOURCE = re.compile(r"\s*<!--\s*from (.+?)\s*-->\s*$")
_BULLET = re.compile(r"^\s*[-*]\s+(.+)$")


def lessons_path(project_dir: Path, relpath: str) -> Path:
    return project_dir / relpath


def read_lessons(project_dir: Path, relpath: str) -> list[tuple[str, str | None]]:
    """(lesson, source) pairs; source is e.g. '2026-12-01_0942_ab12 F2' or None."""
    path = lessons_path(project_dir, relpath)
    if not path.is_file():
        return []
    lessons: list[tuple[str, str | None]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        bullet = _BULLET.match(line)
        if not bullet:
            continue
        text = bullet.group(1)
        source = _SOURCE.search(text)
        lessons.append((_SOURCE.sub("", text).strip(), source.group(1) if source else None))
    return [(text, source) for text, source in lessons if text]


def add_lesson(project_dir: Path, relpath: str, text: str, source: str | None = None) -> bool:
    """Append one lesson. False (and nothing written) if it is already there."""
    text = " ".join(text.split())
    if not text:
        return False
    existing = read_lessons(project_dir, relpath)
    if any(t.lower() == text.lower() for t, _ in existing):
        return False
    path = lessons_path(project_dir, relpath)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = path.read_text(encoding="utf-8") if path.is_file() else HEADER
    if current and not current.endswith("\n"):
        current += "\n"
    suffix = f" <!-- from {source} -->" if source else ""
    # LF on every platform: the file is committed and shared (a CRLF rewrite
    # on Windows would show every line as changed).
    path.write_text(current + f"- {text}{suffix}\n", encoding="utf-8", newline="\n")
    return True


def learned_sources(project_dir: Path, relpath: str) -> set[str]:
    return {source for _, source in read_lessons(project_dir, relpath) if source}


def lessons_layer(project_dir: Path, relpath: str) -> str:
    """The prompt section every stage gets, or '' when there are no lessons."""
    lessons = read_lessons(project_dir, relpath)
    if not lessons:
        return ""
    bullets = "\n".join(f"- {text}" for text, _ in lessons)
    return (
        "## Lessons from past reviews in this project\n\n"
        "The project owner kept these from earlier reviews. Treat them as project "
        "rules: follow them when you build, check them when you review.\n\n"
        f"{bullets}"
    )
