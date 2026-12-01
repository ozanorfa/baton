"""`batonai revise "<correction>"` — iterate on the last run without starting over (ADR-019).

Re-runs a completed run from the Coder (by default), carrying the prior run's
provider sessions forward so the Coder resumes its own session and treats the
correction as the next turn. Keeps the same run-id and reuses on-disk artifacts.
The correction is injected into the run's request so every re-run stage sees it.
"""

from pathlib import Path

import typer
from rich.markup import escape

from ai_orchestrator.cli import render
from ai_orchestrator.cli.commands import _shared as shared
from ai_orchestrator.core.models import RunStatus
from ai_orchestrator.core.run_manager import RunManager
from ai_orchestrator.transport.headless import HeadlessTransport


def revise(
    correction: str = typer.Argument(..., help="What to fix or change about the last run."),
    run_id: str = typer.Option(
        None, "--run", help="Revise this run instead of the most recent one."
    ),
    from_stage: str = typer.Option(
        None, "--from", help="Re-run from this stage instead of the coder (e.g. planner)."
    ),
    with_designer: bool = typer.Option(
        False, "--with-designer",
        help="Also enable the Designer stage (the run's own stages are restored automatically)."
    ),
    with_tester: bool = typer.Option(
        False, "--with-tester",
        help="Also enable the Tester stage (the run's own stages are restored automatically)."
    ),
    with_publisher: bool = typer.Option(
        False, "--with-publisher",
        help="Also enable the Publisher stage (the run's own stages are restored automatically)."
    ),
) -> None:
    """Continue the last run with a correction — the Coder picks up where it left off."""
    project_dir = Path.cwd()
    manager = RunManager(project_dir)

    if not correction.strip():
        render.render_error("the correction is empty — say what should change.")
        raise typer.Exit(code=shared.EXIT_USAGE)

    if run_id is None:
        run_id = manager.latest_run_id()
        if run_id is None:
            render.render_error(
                'no runs to revise yet — start one with `batonai "<request>"`.'
            )
            raise typer.Exit(code=shared.EXIT_USAGE)

    try:
        state = manager.load_run(run_id)
    except FileNotFoundError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=shared.EXIT_USAGE) from exc

    if state.status is RunStatus.PAUSED:
        # Revising re-runs from the Coder; stages before it that never ran
        # (the baseline, say) would stay pending in a run reported "succeeded".
        render.render_error(
            f"run {run_id} is paused — continue it first with: batonai resume {run_id} "
            "(edit the paused stage's artifact before that if you want to change it)"
        )
        raise typer.Exit(code=shared.EXIT_USAGE)

    loaded = shared.load_config_or_exit(
        project_dir,
        {
            **shared.state_overrides(state, project_dir),
            **shared.stage_overrides(
                with_designer=with_designer, with_tester=with_tester,
                with_publisher=with_publisher,
            ),
        },
        preset=state.preset,
    )
    transport = HeadlessTransport()
    resolved = shared.preflight_or_exit(loaded, transport)
    shared.check_same_pipeline(state, resolved, "revise")

    render.console.print(f"[bold]revising[/bold] {run_id}: {escape(correction)}")
    engine, manager = shared.build_engine(project_dir, loaded, transport)
    state = shared.drive(
        lambda: engine.revise(state, resolved, correction, from_stage=from_stage), manager,
        run_id_hint=run_id,
    )
    shared.finish(state, manager)
