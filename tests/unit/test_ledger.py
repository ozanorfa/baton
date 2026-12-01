"""ADR-044: the cross-project usage ledger."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from ai_orchestrator.core import ledger
from ai_orchestrator.core.models import (
    AgentResult,
    RunState,
    StageResult,
    StageStatus,
    Usage,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _state(tmp_path: Path, finished: datetime) -> RunState:
    return RunState(
        run_id="r1", request="x", project_dir=tmp_path,
        stages=[
            StageResult(name="planner", role="planner", status=StageStatus.SUCCEEDED,
                        provider="codex", started_at=finished - timedelta(seconds=30),
                        finished_at=finished, usage=Usage(input_tokens=100, output_tokens=10)),
            StageResult(name="coder", role="coder", status=StageStatus.FAILED,
                        provider="claude", started_at=finished, finished_at=finished,
                        usage=Usage(input_tokens=50, output_tokens=5, cost_usd=0.25)),
            StageResult(name="reviewer", role="reviewer"),  # never ran
        ],
    )


def test_record_run_appends_finished_stages_since(tmp_path: Path) -> None:
    state = _state(tmp_path, NOW)
    ledger.record_run(state, since=NOW - timedelta(minutes=1))
    ledger.record_run(state, since=NOW + timedelta(minutes=1))  # nothing new: no doubles
    entries = ledger.read_ledger()
    assert [(e.stage, e.provider) for e in entries] == [("planner", "codex"), ("coder", "claude")]
    assert entries[1].cost_usd == 0.25 and entries[0].kind == "pipeline"


def test_record_call_and_torn_lines(tmp_path: Path) -> None:
    ledger.record_call(tmp_path, "review", "codex", AgentResult(success=True, usage=None))
    with ledger.ledger_path().open("a", encoding="utf-8") as f:
        f.write('{"ts": "broken\n')  # a crash mid-write
    entries = ledger.read_ledger()
    assert len(entries) == 1 and entries[0].kind == "review" and entries[0].input_tokens is None


def test_summarize_windows_and_unmeasured_calls(tmp_path: Path) -> None:
    entries = ledger._stage_entries(_state(tmp_path, NOW - timedelta(hours=2)), since=None)
    entries += ledger._stage_entries(_state(tmp_path, NOW - timedelta(days=2)), since=None)
    entries.append(ledger.Entry(ts=(NOW - timedelta(hours=1)).isoformat(), project="p",
                                provider="antigravity", kind="pipeline"))
    table = ledger.summarize(entries, now=NOW)
    assert table["last 5 h"]["codex"].input_tokens == 100
    assert table["last 7 d"]["codex"].input_tokens == 200  # both runs
    assert table["last 5 h"]["antigravity"].unmeasured == 1
    assert table["last 24 h"]["claude"].has_cost and table["last 24 h"]["claude"].cost_usd == 0.25


def test_project_history_fills_gaps_without_doubles(tmp_path: Path) -> None:
    state = _state(tmp_path, NOW)
    ledger.record_run(state, since=NOW - timedelta(minutes=1))
    merged = ledger.with_project_history(ledger.read_ledger(), [state])
    assert len(merged) == 2  # the same two stages, not four


def test_zero_token_providers_are_not_quota_pools(tmp_path: Path) -> None:
    """Found live: `batonai usage` listed the test runner as a pool with
    "2 unmeasured" calls — it calls no model and spends no quota."""
    state = _state(tmp_path, NOW)
    state.stages.append(StageResult(name="tester", role="tester", status=StageStatus.SUCCEEDED,
                                    provider="testrunner", started_at=NOW, finished_at=NOW))
    ledger.record_run(state, since=NOW - timedelta(minutes=1))
    assert "testrunner" not in {e.provider for e in ledger.read_ledger()}


def test_eval_calls_are_filed_under_the_project_not_the_clone(tmp_path: Path) -> None:
    """Final review: the eval's pipeline arm ran in a temp clone and its calls
    were filed there, invisible to `usage --here`."""
    clone = tmp_path / "clone"
    with ledger.attribute_to(tmp_path / "project", "eval"):
        ledger.record_run(_state(clone, NOW), since=NOW - timedelta(minutes=1))
        ledger.record_call(clone, "review", "codex", AgentResult(success=True))
    entries = ledger.read_ledger()
    assert {e.project for e in entries} == {str(tmp_path / "project")}
    assert {e.kind for e in entries} == {"eval"}
    ledger.record_call(clone, "review", "codex", AgentResult(success=True))  # outside: as is
    assert ledger.read_ledger()[-1].project == str(clone)
