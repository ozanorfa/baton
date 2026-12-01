"""Engine additions in 0.3: pause (ADR-039), quota fallback (ADR-043),
plan↔diff drift (ADR-038), previous review on revise (ADR-041), and session
chains kept per (provider, access level)."""

import subprocess
from pathlib import Path

import pytest

from ai_orchestrator.core.engine import FALLBACK_NOTE, PipelineEngine
from ai_orchestrator.core.models import (
    AgentResult,
    Capabilities,
    Health,
    RunStatus,
    StageSpec,
    StageStatus,
)
from ai_orchestrator.core.routing import Fallback, ResolvedStage
from ai_orchestrator.core.run_manager import RunManager
from ai_orchestrator.observability.events import EventLog
from ai_orchestrator.providers.base import ProviderAdapter
from ai_orchestrator.transport.base import Invocation, TransportResult


class Scripted(ProviderAdapter):
    """Answers per role from a script; records every prompt and session it saw."""

    name = "scripted"
    capabilities = Capabilities(supports_resume=True)

    def __init__(self, label: str, script: dict, project: Path | None = None):
        super().__init__(command=label)
        self.script = script
        self.project = project
        self.calls: list[tuple[str, str, str | None]] = []  # (role, prompt, session)

    def health_check(self, transport) -> Health:
        return Health(ok=True)

    def build_invocation(self, request) -> Invocation:
        self.calls.append((request.role, request.prompt, request.session_id))
        step = self.script[request.role]
        if callable(step):
            step = step(request)
        return Invocation(argv=[self.command], stdin=repr(step), workdir=request.workdir,
                          timeout_s=60)

    def parse(self, raw: TransportResult) -> AgentResult:
        return eval(raw.stdout)  # noqa: S307 — test-only round trip of a repr


class EchoTransport:
    def run(self, invocation: Invocation, on_line=None) -> TransportResult:
        stderr = "You've hit your usage limit" if "quota" in invocation.stdin else ""
        return TransportResult(exit_code=0, stdout=invocation.stdin, stderr=stderr,
                               duration_s=0.01)


def resolved(name, adapter, *, provider="p", inputs=(), output=None, edits=False,
             fallbacks=()) -> ResolvedStage:
    return ResolvedStage(
        spec=StageSpec(name=name, role=name, inputs=list(inputs), output=output or f"{name}.md"),
        provider_name=provider, adapter=adapter, timeout_s=60, enabled=True,
        allow_edits=edits, fallbacks=tuple(fallbacks),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
                   cwd=tmp_path, check=True)
    return tmp_path


def writer(path: Path, content: str, text: str = "done"):
    def step(_request):
        path.write_text(content, encoding="utf-8")
        return AgentResult(success=True, text=text)
    return step


def test_pause_after_stops_resumably_and_resume_uses_the_edited_artifact(repo: Path) -> None:
    manager = RunManager(repo)
    adapter = Scripted("a", {
        "planner": AgentResult(success=True, text="ORIGINAL PLAN"),
        "coder": writer(repo / "app.py", "x = 1\n"),
    })
    stages = [resolved("planner", adapter, output="plan.md"),
              resolved("coder", adapter, inputs=["plan.md"], edits=True)]
    engine = PipelineEngine(manager, EchoTransport())

    state = engine.execute("req", stages, pause_after="planner")
    assert state.status is RunStatus.PAUSED
    assert state.stage("coder").status is StageStatus.PENDING
    events = [e["event"] for e in EventLog(manager.logs_dir(state.run_id)).read()]
    assert events[-1] == "run_paused" and "run_finished" not in events

    (manager.artifacts_dir(state.run_id) / "plan.md").write_text("EDITED PLAN", encoding="utf-8")
    state = engine.resume(manager.load_run(state.run_id), stages)
    assert state.status is RunStatus.SUCCEEDED
    coder_prompt = adapter.calls[-1][1]
    assert "EDITED PLAN" in coder_prompt and "ORIGINAL PLAN" not in coder_prompt


def test_pause_after_the_last_stage_is_just_a_finished_run(repo: Path) -> None:
    adapter = Scripted("a", {"planner": AgentResult(success=True, text="P")})
    state = PipelineEngine(RunManager(repo), EchoTransport()).execute(
        "req", [resolved("planner", adapter)], pause_after="planner"
    )
    assert state.status is RunStatus.SUCCEEDED


def test_quota_failure_moves_the_stage_to_its_fallback(repo: Path) -> None:
    manager = RunManager(repo)
    primary = Scripted("primary", {"coder": AgentResult(success=False, error="quota")})
    backup = Scripted("backup", {"coder": writer(repo / "app.py", "y = 2\n")})
    stage = resolved("coder", primary, provider="claude", edits=True,
                     fallbacks=[Fallback("codex", backup, 60)])
    state = PipelineEngine(manager, EchoTransport()).execute("req", [stage])

    assert state.status is RunStatus.SUCCEEDED
    assert state.stage("coder").provider == "codex"
    assert FALLBACK_NOTE.strip() in backup.calls[0][1]  # told about the partial attempt
    log = EventLog(manager.logs_dir(state.run_id)).read()
    fallback = next(e for e in log if e["event"] == "stage_fallback")
    assert (fallback["from_provider"], fallback["to_provider"]) == ("claude", "codex")
    logs = manager.logs_dir(state.run_id)
    assert (logs / "01-coder.stdout").is_file() and (logs / "01-coder.codex.stdout").is_file()


def test_a_non_quota_failure_never_falls_back(repo: Path) -> None:
    primary = Scripted("primary", {"coder": AgentResult(success=False, error="syntax error")})
    backup = Scripted("backup", {"coder": AgentResult(success=True, text="x")})
    stage = resolved("coder", primary, edits=True, fallbacks=[Fallback("codex", backup, 60)])
    state = PipelineEngine(RunManager(repo), EchoTransport()).execute("req", [stage])
    assert state.status is RunStatus.FAILED
    assert backup.calls == []


def test_drift_artifact_follows_the_diff(repo: Path) -> None:
    manager = RunManager(repo)
    adapter = Scripted("a", {
        "planner": AgentResult(success=True, text="1. Edit `app.py` and `lib/other.py`."),
        "coder": writer(repo / "app.py", "z = 3\n"),
        "reviewer": AgentResult(success=True, text="**Verdict** — APPROVE"),
    })
    stages = [resolved("planner", adapter, output="plan.md"),
              resolved("coder", adapter, inputs=["plan.md"], edits=True),
              resolved("reviewer", adapter, inputs=["drift.md"], output="review.md")]
    state = PipelineEngine(manager, EchoTransport()).execute("req", stages)
    drift = (manager.artifacts_dir(state.run_id) / "drift.md").read_text(encoding="utf-8")
    assert "planned paths changed: 1 of 2" in drift and "`lib/other.py`" in drift
    assert "Plan ↔ diff drift" in adapter.calls[-1][1]  # the reviewer received it


def test_revise_hands_the_reviewer_its_previous_review(repo: Path) -> None:
    manager = RunManager(repo)
    counter = iter(range(10))
    adapter = Scripted("a", {
        "coder": lambda r: writer(repo / "app.py", f"v = {next(counter)}\n")(r),
        "reviewer": AgentResult(success=True, text="**Verdict** — NEEDS WORK\nF1 · blocker"),
    })
    stages = [resolved("coder", adapter, edits=True),
              resolved("reviewer", adapter, inputs=["previous_review.md"], output="review.md")]
    engine = PipelineEngine(manager, EchoTransport())
    state = engine.execute("req", stages)
    assert not (manager.artifacts_dir(state.run_id) / "previous_review.md").exists()
    engine.revise(state, stages, "fix F1")
    previous = manager.artifacts_dir(state.run_id) / "previous_review.md"
    assert "F1 · blocker" in previous.read_text(encoding="utf-8")
    assert "F1 · blocker" in adapter.calls[-1][1]


def test_sessions_chain_per_provider_and_access_level(repo: Path) -> None:
    """codex as read-only planner, then as an editing test writer, then as the
    read-only reviewer: the reviewer must still resume the PLANNER's session."""
    sessions = iter(["s-planner", "s-writer", "s-reviewer"])
    adapter = Scripted("codex", {
        "planner": lambda r: AgentResult(success=True, text="P", session_id=next(sessions)),
        "test_writer": lambda r: (
            (repo / "t.py").write_text("t\n", encoding="utf-8"),
            AgentResult(success=True, text="T", session_id=next(sessions)),
        )[1],
        "reviewer": lambda r: AgentResult(success=True, text="R", session_id=next(sessions)),
    })
    stages = [resolved("planner", adapter, provider="codex", output="plan.md"),
              resolved("test_writer", adapter, provider="codex", edits=True, output="tests.md"),
              resolved("reviewer", adapter, provider="codex", output="review.md")]
    PipelineEngine(RunManager(repo), EchoTransport()).execute("req", stages)
    resumed = {role: session for role, _, session in adapter.calls}
    assert resumed == {"planner": None, "test_writer": None, "reviewer": "s-planner"}


def test_a_plan_token_too_long_for_a_file_name_never_breaks_the_run(repo: Path) -> None:
    """Review finding: Path.exists() raises ENAMETOOLONG for a >255-char token,
    which escaped the stage loop and left run.json "running"."""
    manager = RunManager(repo)
    adapter = Scripted("a", {
        "planner": AgentResult(success=True, text="Edit `" + "x" * 300 + ".py` and `app.py`."),
        "coder": writer(repo / "app.py", "q = 9\n"),
    })
    stages = [resolved("planner", adapter, output="plan.md"),
              resolved("coder", adapter, inputs=["plan.md"], edits=True)]
    state = PipelineEngine(manager, EchoTransport()).execute("req", stages)
    assert state.status is RunStatus.SUCCEEDED
    assert "`app.py`" not in (manager.artifacts_dir(state.run_id) / "drift.md").read_text(
        encoding="utf-8")  # app.py was planned and changed: no drift reported for it


def test_revise_from_planner_keeps_the_original_baseline(repo: Path) -> None:
    """Review finding: re-running the baseline on a tree that already holds the
    run's edits labelled the run's own regression 'pre-existing'."""
    manager = RunManager(repo)
    results = iter(["**Result: PASSED**", "**Result: FAILED**"])
    adapter = Scripted("a", {
        "planner": AgentResult(success=True, text="plan"),
        "baseline": lambda r: AgentResult(success=True, text=next(results)),
        "coder": lambda r: writer(repo / "app.py", f"v = {len(adapter.calls)}\n")(r),
    })
    stages = [resolved("planner", adapter, output="plan.md"),
              resolved("baseline", adapter, output="test_baseline.md"),
              resolved("coder", adapter, inputs=["plan.md"], edits=True)]
    engine = PipelineEngine(manager, EchoTransport())
    state = engine.execute("req", stages)
    engine.revise(state, stages, "again", from_stage="planner")
    baseline = manager.artifacts_dir(state.run_id) / "test_baseline.md"
    assert "PASSED" in baseline.read_text(encoding="utf-8")  # the pre-change measurement
    assert [role for role, _, _ in adapter.calls].count("baseline") == 1
    log = EventLog(manager.logs_dir(state.run_id)).read()
    assert any(e["event"] == "stage_reused" for e in log)


def test_a_pass_that_leaves_the_tree_clean_drops_the_stale_diff(repo: Path) -> None:
    """Pre-0.3 edge found in the final read: when a revise undid every change,
    the previous pass's diff.patch still went to the Reviewer."""
    manager = RunManager(repo)
    target = repo / "app.py"

    def first(_r):
        target.write_text("x = 1\n", encoding="utf-8")
        return AgentResult(success=True, text="added")

    def undo(_r):
        target.unlink()
        return AgentResult(success=True, text="removed again")

    steps = iter([first, undo])
    adapter = Scripted("a", {
        "planner": AgentResult(success=True, text="Edit `app.py`."),
        "coder": lambda r: next(steps)(r),
        "reviewer": AgentResult(success=True, text="**Verdict** — APPROVE"),
    })
    stages = [resolved("planner", adapter, output="plan.md"),
              resolved("coder", adapter, inputs=["plan.md"], edits=True),
              resolved("reviewer", adapter, inputs=["diff.patch", "drift.md"], output="review.md")]
    engine = PipelineEngine(manager, EchoTransport())
    state = engine.execute("req", stages)
    assert (manager.artifacts_dir(state.run_id) / "diff.patch").is_file()
    engine.revise(state, stages, "undo it")
    assert not (manager.artifacts_dir(state.run_id) / "diff.patch").exists()
    assert not (manager.artifacts_dir(state.run_id) / "drift.md").exists()
    assert "x = 1" not in adapter.calls[-1][1]  # the reviewer saw no stale diff
