"""`batonai learn` — keep a reviewer finding as a project rule (ADR-042).

Three ways in:
- `batonai learn "Always run flutter analyze before finishing"` adds one line;
- `batonai learn` in a terminal walks the findings you judged *real*
  (`batonai runs judge`) — or, if you have judged none, the latest review's —
  and asks which to keep, letting you reword each one;
- `batonai learn --list` shows what the project has kept.
"""

import re
import sys
from pathlib import Path

import typer
from rich.markup import escape

from ai_orchestrator.cli import render
from ai_orchestrator.config.loader import ConfigError, load_config
from ai_orchestrator.core.findings import Finding, judgeable_findings, load_judgement
from ai_orchestrator.core.lessons import add_lesson, learned_sources, lessons_path, read_lessons
from ai_orchestrator.core.run_manager import RunManager

_LEAD = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?\s*(?:F\d+|\d+[.)])\s*(?:\*\*)?\s*[·:—–-]?\s*"
    r"(?:\*\*)?(?:(?:blocker|major|minor)\b(?:\*\*)?\s*[·:—–-]?\s*)?",
    re.IGNORECASE,
)


def suggested_text(finding: Finding, limit: int = 200) -> str:
    """A finding's first line without its ID/severity lead — a starting point
    for the lesson, which the user rewords into a rule."""
    first = finding.text.strip().splitlines()[0] if finding.text.strip() else ""
    text = " ".join(_LEAD.sub("", first).replace("**", "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _candidates(manager: RunManager, run_id: str | None, learned: set[str]):
    """(run_id, finding) pairs worth offering, newest run first."""
    run_ids = [run_id] if run_id else list(reversed(manager.list_run_ids()))
    judged: list[tuple[str, Finding]] = []
    for rid in run_ids:
        judgement = load_judgement(manager.run_dir(rid))
        if judgement:
            judged += [(rid, f) for f in judgement.findings if f.real]
    if judged or not run_ids:
        pool = judged
    else:
        # Nothing judged yet: offer every finding the latest run's reviews raised.
        artifacts = manager.artifacts_dir(run_ids[0])
        review, previous = artifacts / "review.md", artifacts / "previous_review.md"
        findings = judgeable_findings(
            review.read_text(encoding="utf-8"),
            previous.read_text(encoding="utf-8") if previous.is_file() else None,
        ) if review.is_file() else []
        pool = [(run_ids[0], f) for f in findings]
    return [(rid, f) for rid, f in pool if f"{rid} {f.id}" not in learned]


def learn(
    text: str = typer.Argument(None, help="The lesson to add, as one short rule."),
    list_only: bool = typer.Option(False, "--list", help="Show the lessons this project keeps."),
    run_id: str = typer.Option(None, "--run", help="Offer findings from this run only."),
) -> None:
    """Keep a lesson from a review; every stage reads the project's lessons."""
    project_dir = Path.cwd()
    try:
        relpath = load_config(project_dir).config.context.lessons
    except ConfigError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=2) from exc
    path = lessons_path(project_dir, relpath)

    if list_only:
        lessons = read_lessons(project_dir, relpath)
        if not lessons:
            render.console.print(f"no lessons yet ({path} does not list any).")
            return
        for i, (lesson, source) in enumerate(lessons, start=1):
            origin = f" [dim]({source})[/dim]" if source else ""
            render.console.print(f"{i:>2}. {escape(lesson)}{origin}", highlight=False)
        render.console.print(f"[dim]{path}[/dim]")
        return

    if text:
        added = add_lesson(project_dir, relpath, text)
        render.console.print(
            f"[green]kept[/green] — every stage will read it from {path}" if added
            else "already in the lessons — nothing to add."
        )
        return

    if not sys.stdin.isatty():
        render.render_error('no terminal: pass the lesson as text — batonai learn "<rule>"')
        raise typer.Exit(code=2)

    manager = RunManager(project_dir)
    candidates = _candidates(manager, run_id, learned_sources(project_dir, relpath))
    if not candidates:
        render.console.print(
            "no findings to learn from — judge a run's findings with "
            "`batonai runs judge`, or add a rule directly: batonai learn \"<rule>\""
        )
        return

    kept = 0
    render.console.print(
        "For each finding: keep it as a project rule? Reword it so it applies beyond this "
        "one change. (k = keep · s = skip · q = quit)\n"
    )
    for rid, finding in candidates:
        render.console.print(f"[bold]{rid} {finding.id}[/bold] [dim]{finding.severity or ''}[/dim]")
        render.console.print(finding.text, markup=False, highlight=False)
        choice = typer.prompt("  keep?", default="s").strip().lower()[:1]
        if choice == "q":
            break
        if choice != "k":
            continue
        lesson = typer.prompt("  as a rule", default=suggested_text(finding))
        if add_lesson(project_dir, relpath, lesson, source=f"{rid} {finding.id}"):
            kept += 1
        render.console.print()
    render.console.print(f"kept {kept} lesson(s) · {path}")
