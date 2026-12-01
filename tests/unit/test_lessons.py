"""ADR-042: project lessons kept by the user, read by every stage."""

from pathlib import Path

from ai_orchestrator.cli.commands.learn import suggested_text
from ai_orchestrator.context.manager import ContextManager
from ai_orchestrator.core.findings import Finding
from ai_orchestrator.core.lessons import (
    add_lesson,
    learned_sources,
    lessons_layer,
    read_lessons,
)
from ai_orchestrator.core.models import StageSpec

REL = ".ai/lessons.md"


def test_add_read_dedupe_and_sources(tmp_path: Path) -> None:
    assert add_lesson(tmp_path, REL, "Always   run the analyzer before finishing")
    assert not add_lesson(tmp_path, REL, "always run the analyzer before finishing")  # dup
    assert add_lesson(tmp_path, REL, "Never log tokens", source="2026-12-01_0900_ab12 F2")
    assert read_lessons(tmp_path, REL) == [
        ("Always run the analyzer before finishing", None),
        ("Never log tokens", "2026-12-01_0900_ab12 F2"),
    ]
    assert learned_sources(tmp_path, REL) == {"2026-12-01_0900_ab12 F2"}
    assert (tmp_path / REL).read_text(encoding="utf-8").startswith("# Lessons from past reviews")


def test_every_stage_prompt_carries_the_lessons(tmp_path: Path) -> None:
    assert lessons_layer(tmp_path, REL) == ""
    add_lesson(tmp_path, REL, "Keep widgets under 200 lines")
    manager = ContextManager(tmp_path, lessons_relpath=REL)
    for role in ("planner", "coder", "reviewer"):
        prompt = manager.build(StageSpec(name=role, role=role, output="x.md"), "req", {})
        assert "Lessons from past reviews" in prompt and "Keep widgets under 200 lines" in prompt


def test_suggested_text_strips_id_and_severity() -> None:
    finding = Finding(id="F2", severity="major",
                      text="F2 · major · `src/db.py:40` — N+1 query in the list view\nmore")
    assert suggested_text(finding) == "`src/db.py:40` — N+1 query in the list view"
    numbered = Finding(id="F1", severity="minor", text="1. **minor** — typo in README")
    assert suggested_text(numbered) == "typo in README"
