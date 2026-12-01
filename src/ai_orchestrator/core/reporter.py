"""Reporter (ARCHITECTURE.md §2.5): aggregates a finished run into report.json.

Token/cost figures are copied from what providers measured; absent values
stay null — never estimated (risk R2). The verdict is parsed from the
reviewer's artifact when present.
"""

import re
from datetime import datetime

from pydantic import BaseModel

from ai_orchestrator.core.findings import count_by_severity, current_findings, has_previous_block
from ai_orchestrator.core.models import RunState, StageStatus
from ai_orchestrator.core.run_manager import RunManager

# Case-insensitive (ADR-034): a reviewer writing "verdict: needs work" is still a
# blocking verdict — the fix-loop must trigger on it. The match is normalised to
# the canonical upper-case form so every consumer compares against one spelling.
VERDICT_PATTERN = re.compile(
    r"Verdict\W{0,10}(APPROVE WITH NOTES|APPROVE|NEEDS WORK)", re.IGNORECASE
)


class StageReport(BaseModel):
    name: str
    provider: str | None
    status: StageStatus
    duration_s: float | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    artifact: str | None
    session_id: str | None
    error: str | None


COST_NOTE = (
    "cost figures are the provider-reported API-equivalent value; on "
    "subscription plans they consume plan quota — no per-run charge"
)


class Report(BaseModel):
    run_id: str
    request: str
    status: str
    created_at: datetime
    wall_duration_s: float | None  # first stage start → last stage finish
    total_input_tokens: int | None  # sum of measured values; null if none measured
    total_output_tokens: int | None
    total_cost_usd: float | None
    cost_note: str = COST_NOTE
    verdict: str | None  # parsed from review.md when present
    # ADR-037: the project's tests before the coder (baseline) and after it
    # (tester) — "PASSED" / "FAILED", or None when that stage did not run.
    tests_before: str | None = None
    tests_after: str | None = None
    tests_first: bool = False  # a test_writer ran: the "before" failure is the expected red
    # Providers whose stages reported tokens but no cost (codex, for one): the
    # total cost leaves them out, and every place that shows it must say so.
    cost_unreported: list[str] = []
    stages: list[StageReport]


SEVERITIES = ("blocker", "major", "minor")
_SEVERITY_PATTERN = re.compile(r"\b(blocker|major|minor)\b", re.IGNORECASE)


_TEST_RESULT = re.compile(r"\*\*Result: (PASSED|FAILED)\*\*")


def test_result(report_text: str) -> str | None:
    """PASSED / FAILED from a testrunner report (test_report.md, test_baseline.md)."""
    match = _TEST_RESULT.search(report_text)
    return match.group(1) if match else None


def review_findings(review_text: str, previous_review: str | None = None) -> dict[str, int]:
    """Count the Reviewer's findings by severity (ADR-036, ADR-041).

    Pure. When the review lists findings as items (`F1 · major · …` or a
    numbered list) each item counts once, by the first severity it names.
    Otherwise it falls back to counting severity words in the `Findings`
    section (up to `Suggestions`) — the 0.2 measurement, kept for reviews that
    do not follow the item format. Either way it measures the artifact; it
    never interprets it.
    """
    # On a re-review (ADR-041) the count is what is still wrong now — new
    # findings plus earlier ones still open — never a word count that would
    # include the findings the review just marked fixed.
    items = current_findings(review_text, previous_review)
    if items or has_previous_block(review_text):
        return count_by_severity(items)
    lower = review_text.lower()
    start = lower.find("findings")
    section = review_text[start:] if start != -1 else review_text
    end = section.lower().find("suggestions")
    if end != -1:
        section = section[:end]
    counts = dict.fromkeys(SEVERITIES, 0)
    for match in _SEVERITY_PATTERN.finditer(section):
        counts[match.group(1).lower()] += 1
    return counts


def diff_stats(patch: str) -> tuple[int, int, int]:
    """(files changed, lines added, lines removed) from a unified diff. Pure."""
    files = added = removed = 0
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return files, added, removed


def _total(values: list[int | float | None]) -> int | float | None:
    measured = [v for v in values if v is not None]
    return sum(measured) if measured else None


def build_report(state: RunState, run_manager: RunManager) -> Report:
    verdict = None
    artifacts = run_manager.artifacts_dir(state.run_id)
    review_path = artifacts / "review.md"
    if review_path.is_file():
        match = VERDICT_PATTERN.search(review_path.read_text(encoding="utf-8"))
        if match:
            verdict = match.group(1).upper()

    def tests(stage_name: str, artifact: str) -> str | None:
        # Only a stage that ran in *this* run counts: on a revise the old
        # artifact may still be on disk while the stage itself was skipped.
        ran = any(s.name == stage_name and s.status is StageStatus.SUCCEEDED for s in state.stages)
        path = artifacts / artifact
        return test_result(path.read_text(encoding="utf-8")) if ran and path.is_file() else None

    starts = [s.started_at for s in state.stages if s.started_at]
    ends = [s.finished_at for s in state.stages if s.finished_at]
    wall = (max(ends) - min(starts)).total_seconds() if starts and ends else None

    stages = [
        StageReport(
            name=s.name,
            provider=s.provider,
            status=s.status,
            duration_s=s.duration_s,
            input_tokens=s.usage.input_tokens if s.usage else None,
            output_tokens=s.usage.output_tokens if s.usage else None,
            cost_usd=s.usage.cost_usd if s.usage else None,
            artifact=s.artifact,
            session_id=s.session_id,
            error=s.error,
        )
        for s in state.stages
    ]
    return Report(
        run_id=state.run_id,
        request=state.request,
        status=state.status.value,
        created_at=state.created_at,
        wall_duration_s=wall,
        total_input_tokens=_total([s.input_tokens for s in stages]),
        total_output_tokens=_total([s.output_tokens for s in stages]),
        total_cost_usd=_total([s.cost_usd for s in stages]),
        verdict=verdict,
        cost_unreported=sorted({
            s.provider for s in stages
            if s.provider and s.cost_usd is None
            and (s.input_tokens is not None or s.output_tokens is not None)
        }),
        tests_first=any(
            s.role == "test_writer" and s.status is StageStatus.SUCCEEDED for s in state.stages
        ),
        tests_before=tests("baseline", "test_baseline.md"),
        tests_after=tests("tester", "test_report.md"),
        stages=stages,
    )


def save_report(state: RunState, run_manager: RunManager) -> Report:
    report = build_report(state, run_manager)
    path = run_manager.run_dir(state.run_id) / "report.json"
    path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return report
