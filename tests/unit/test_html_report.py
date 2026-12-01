"""`batonai runs show --html`: a self-contained, escaped page."""

from datetime import UTC, datetime

from ai_orchestrator.core.html_report import diff_html, markdown, render_html
from ai_orchestrator.core.models import RunState, RunStatus, StageResult, StageStatus
from ai_orchestrator.core.reporter import Report


def test_markdown_escapes_and_renders_the_common_subset() -> None:
    out = markdown("# Title\n\n- **bold** and `code`\n- <script>x</script>\n\n```\na < b\n```")
    assert "<h3>Title</h3>" in out
    assert "<strong>bold</strong>" in out and "<code>code</code>" in out
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<pre><code>a &lt; b" in out


def test_diff_lines_are_classed() -> None:
    out = diff_html("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new\n")
    assert '<div class="f">x.py</div>' in out
    assert '<div class="d">-old</div>' in out and '<div class="a">+new</div>' in out


def test_render_html_includes_sections_in_order(tmp_path) -> None:
    now = datetime.now(UTC)
    state = RunState(
        run_id="r1", request="add <toggle>", project_dir=tmp_path, status=RunStatus.SUCCEEDED,
        stages=[StageResult(name="coder", role="coder", status=StageStatus.SUCCEEDED,
                            provider="claude", started_at=now, finished_at=now)],
    )
    report = Report(run_id="r1", request=state.request, status="succeeded", created_at=now,
                    wall_duration_s=65, total_input_tokens=None, total_output_tokens=None,
                    total_cost_usd=None, verdict="APPROVE", tests_before="FAILED",
                    tests_after="PASSED", stages=[])
    page = render_html(state, report, {"plan.md": "PLAN", "review.md": "REVIEW",
                                       "diff.patch": "diff --git a/a b/a\n+x\n"})
    assert page.startswith("<!doctype html>")
    assert "add &lt;toggle&gt;" in page
    assert page.index("PLAN") < page.index("REVIEW") < page.index('class="diff"')
    assert "tests: failed → PASSED".lower() in page.lower() and "1m 05s" in page
