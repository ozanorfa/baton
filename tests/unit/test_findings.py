"""ADR-041: reviewer findings as data — IDs, re-review status, the user's judgement."""

from pathlib import Path

from ai_orchestrator.core.findings import (
    count_by_severity,
    current_findings,
    load_judgement,
    parse_findings,
    save_judgement,
)
from ai_orchestrator.core.reporter import review_findings

ID_STYLE = """## Verdict
NEEDS WORK

## Verification performed
Ran pytest: no blockers in the suite itself.

## Findings
F1 · blocker · `src/a.py:10` — crashes on empty input;
  the caller passes "" on first launch.
F2 · minor · naming — `x` should say what it holds (a major annoyance? no).

## Suggestions
- A minor refactor later.
"""

RE_REVIEW = """1. **Verdict** — APPROVE WITH NOTES
2. **Verification performed** — reran the tests.
3. **Findings**
   **Previous findings**
   - F1 — fixed: empty input is handled.
   - F2 — dispute accepted: the name matches the domain term.
   **New findings**
   - F3 · minor · docs — README not updated.
4. **Suggestions** — none.
"""


def test_parse_id_style_findings_with_continuation_lines() -> None:
    findings = parse_findings(ID_STYLE)
    assert [(f.id, f.severity) for f in findings] == [("F1", "blocker"), ("F2", "minor")]
    assert "first launch" in findings[0].text  # the continuation line belongs to F1


def test_counts_each_item_once_by_its_own_severity() -> None:
    # word counting would see "major" inside F2's text and "minor" in Suggestions;
    # item parsing counts F2 once, as the severity it leads with
    assert review_findings(ID_STYLE) == {"blocker": 1, "major": 0, "minor": 1}


def test_re_review_separates_previous_status_from_new_findings() -> None:
    assert [f.id for f in parse_findings(RE_REVIEW)] == ["F3"]
    # F1 fixed and F2's dispute accepted: neither is open; only the new F3 is
    assert [f.id for f in current_findings(RE_REVIEW)] == ["F3"]


def test_none_and_missing_sections_yield_no_findings() -> None:
    assert parse_findings("## Findings\nNone\n\n## Suggestions\n- x\n") == []
    assert parse_findings("just prose, no sections") == []
    assert count_by_severity([]) == {"blocker": 0, "major": 0, "minor": 0}


def test_numbered_findings_without_ids_get_positional_ids() -> None:
    review = "**Findings**\n1. major — slow query\n2. something unrated\n\n**Suggestions**\n"
    findings = parse_findings(review)
    assert [(f.id, f.severity) for f in findings] == [("F1", "major"), ("F2", None)]


def test_judgement_round_trip(tmp_path: Path) -> None:
    findings = parse_findings(ID_STYLE)
    findings[0].real, findings[0].note = True, "reproduced"
    findings[1].real = False
    save_judgement(tmp_path, findings)
    judgement = load_judgement(tmp_path)
    assert judgement is not None
    assert (judgement.real, judgement.judged) == (1, 2)
    assert judgement.findings[0].note == "reproduced"
    assert load_judgement(tmp_path / "nowhere") is None


def test_numbered_steps_inside_an_id_finding_stay_part_of_it() -> None:
    review = (
        "## Findings\n"
        "F1 · blocker · a.py — crashes on empty input. To reproduce:\n"
        "  1. open the app\n"
        "  2. submit an empty form\n"
        "F2 · minor · b.py — naming\n\n"
        "## Suggestions\n"
    )
    findings = parse_findings(review)
    assert [f.id for f in findings] == ["F1", "F2"]
    assert "submit an empty form" in findings[0].text


def test_not_fixed_is_still_open() -> None:
    previous = "## Findings\nF1 · blocker · a.py — crash\nF2 · minor · b.py\n## Suggestions\n"
    review = "**Previous findings**\n- F1 — not fixed: still crashes\n- F2 — fixed\n"
    open_now = current_findings(review, previous)
    assert [(f.id, f.severity) for f in open_now] == [("F1", "blocker")]


def test_a_first_review_mentioning_fixed_is_not_a_status_report() -> None:
    review = "## Findings\nF1 · major · a.py — the bug fixed in 1.2 is back\n## Suggestions\n"
    assert [f.id for f in current_findings(review)] == ["F1"]


def test_previous_block_written_as_a_list_item_is_recognised() -> None:
    """Final review: `- **Previous findings**` (a bullet) was not seen as the
    re-review block, so fixed findings were counted as still open."""
    previous = (
        "## Findings\nF1 · blocker · a.py — crash\nF2 · major · b.py — slow\n## Suggestions\n"
    )
    review = (
        "## Verdict\nAPPROVE\n## Findings\n"
        "   - **Previous findings**\n     - F1 — fixed\n     - F2 · major — not fixed: still slow\n"
        "   - **New findings**\n     - None\n## Suggestions\n"
    )
    assert [f.id for f in current_findings(review, previous)] == ["F2"]  # F1 read as fixed
    assert review_findings(review, previous) == {"blocker": 1, "major": 1, "minor": 0}


def test_judgeable_findings_keep_what_the_fix_pass_fixed_and_earlier_judgements() -> None:
    """Final review: after a successful fix pass the reviewer's real catches
    could no longer be judged, and re-judging erased earlier judgements."""
    from ai_orchestrator.core.findings import Finding, judgeable_findings

    previous = "## Findings\nF1 · blocker · a.py — crash\n## Suggestions\n"
    review = ("## Findings\n**Previous findings**\n- F1 — fixed\n**New findings**\n"
              "F2 · minor · c.py — typo\n## Suggestions\n")
    older = [Finding(id="F0", severity="major", text="from an older review", real=True)]
    found = judgeable_findings(review, previous, older)
    assert [f.id for f in found] == ["F0", "F1", "F2"]
    assert found[0].real is True and "crash" in found[1].text


def test_re_review_counts_every_finding_raised_and_tracks_what_is_open() -> None:
    """The count is what the run's reviews *raised* (the number "real" is
    judged against); what is still open is tracked separately. Before, a
    re-review with "New findings: None" fell back to word counting, and later
    counted only open findings — so a blocker the fix pass fixed vanished from
    the evaluation while `runs judge` still counted it as real."""
    previous = (
        "## Findings\nF1 · blocker · a.py — crash\nF2 · major · b.py — slow\n## Suggestions\n"
    )
    nothing_new = (
        "## Verdict\nNEEDS WORK\n## Findings\n**Previous findings**\n"
        "- F1 — still open: still crashes\n- F2 — fixed\n**New findings**\nNone\n## Suggestions\n"
    )
    assert review_findings(nothing_new, previous) == {"blocker": 1, "major": 1, "minor": 0}
    assert [f.id for f in current_findings(nothing_new, previous)] == ["F1"]  # open now

    one_new = nothing_new.replace("None\n", "F3 · minor · c.py — typo\n")
    assert review_findings(one_new, previous) == {"blocker": 1, "major": 1, "minor": 1}

    all_fixed = nothing_new.replace("still open: still crashes", "fixed")
    assert review_findings(all_fixed, previous) == {"blocker": 1, "major": 1, "minor": 0}
    assert current_findings(all_fixed, previous) == []  # nothing open any more
