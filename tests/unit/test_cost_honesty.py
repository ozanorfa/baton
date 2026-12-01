"""Found in a live eval: codex reports tokens but no cost, so a run's "$0.25"
covered Claude only while reading as the whole run — and an eval compared it
with a single session's full cost. Every place a total is shown now says what
it leaves out."""

from datetime import UTC, datetime
from pathlib import Path

from ai_orchestrator.cli.commands.eval_cmd import _arm_cells
from ai_orchestrator.core.evaluation import ArmResult
from ai_orchestrator.core.models import RunStatus, StageResult, StageStatus, Usage
from ai_orchestrator.core.reporter import build_report
from ai_orchestrator.core.run_manager import RunManager


def test_report_names_providers_that_reported_tokens_but_no_cost(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    manager = RunManager(tmp_path)
    state = manager.create_run("x", [])
    state.status = RunStatus.SUCCEEDED
    state.stages = [
        StageResult(name="planner", role="planner", status=StageStatus.SUCCEEDED,
                    provider="codex", started_at=now, finished_at=now,
                    usage=Usage(input_tokens=1000, output_tokens=10)),
        StageResult(name="coder", role="coder", status=StageStatus.SUCCEEDED,
                    provider="claude", started_at=now, finished_at=now,
                    usage=Usage(input_tokens=500, output_tokens=5, cost_usd=0.25)),
        StageResult(name="designer", role="designer", status=StageStatus.SUCCEEDED,
                    provider="antigravity", started_at=now, finished_at=now),  # no usage at all
    ]
    report = build_report(state, manager)
    assert report.total_cost_usd == 0.25
    assert report.cost_unreported == ["codex"]


def test_eval_cost_cell_says_what_is_missing() -> None:
    arm = ArmResult(arm="baton", ok=True, cost_usd=0.25, cost_unreported=["codex"])
    assert _arm_cells(arm)[5] == "$0.25 + codex (no $)"
    assert _arm_cells(ArmResult(arm="single", ok=True, cost_usd=0.24))[5] == "$0.24"
