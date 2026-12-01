"""`batonai resume <run-id>` — continue a failed run from its failed stage,
reusing every artifact that already succeeded (T33)."""

from pathlib import Path

import typer
from rich.markup import escape

from ai_orchestrator.cli import render
from ai_orchestrator.cli.commands import _shared as shared
from ai_orchestrator.core.reporter import save_report
from ai_orchestrator.core.run_manager import RunManager
from ai_orchestrator.transport.headless import HeadlessTransport


def resume(
    run_id: str = typer.Argument(..., help="Run id (see `batonai runs list`)."),
    from_stage: str = typer.Option(
        None, "--from", help="Deliberately redo from this stage instead of the failed one."
    ),
    with_designer: bool = typer.Option(
        False, "--with-designer",
        help="Also enable the Designer stage (runs made with 0.3+ restore their own stages).",
    ),
    with_tester: bool = typer.Option(
        False, "--with-tester",
        help="Also enable the Tester stage (runs made with 0.3+ restore their own stages).",
    ),
    with_publisher: bool = typer.Option(
        False, "--with-publisher",
        help="Also enable the Publisher stage (runs made with 0.3+ restore their own stages).",
    ),
    pause_after: str = typer.Option(
        None, "--pause-after", help="Stop again after this stage (ADR-039)."
    ),
) -> None:
    """Continue a failed run from its failed stage."""
    project_dir = Path.cwd()
    manager = RunManager(project_dir)
    try:
        state = manager.load_run(run_id)
    except FileNotFoundError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=shared.EXIT_USAGE) from exc

    # ADR-039: the run remembers its preset and which optional stages it had
    # on, so resuming rebuilds the same pipeline; the flags still add to it.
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
    shared.check_same_pipeline(state, resolved, "resume")
    pause = shared.resolve_pause(loaded, resolved, pause_after) if pause_after else None
    if pause is not None and from_stage is None:
        record = next((s for s in state.stages if s.name == pause), None)
        if record is not None and record.status.value == "succeeded":
            render.render_error(
                f"--pause-after {pause!r}: that stage already ran in run {state.run_id}; "
                "nothing left to pause after (use --from to redo it)"
            )
            raise typer.Exit(code=shared.EXIT_USAGE)

    render.console.print(f"[bold]resuming:[/bold] {escape(state.request)}")
    engine, manager = shared.build_engine(project_dir, loaded, transport)
    state = shared.drive(
        lambda: engine.resume(state, resolved, from_stage=from_stage, pause_after=pause),
        manager, run_id_hint=run_id,
    )
    report = save_report(state, manager)
    render.render_run_summary(state, manager.run_dir(state.run_id), report)

    # ADR-023/039: a run started with the fix-loop keeps it across a pause or a
    # failure — including one *after* the reviewer (a failed publisher, a pause
    # after review). fix_loop() itself checks the verdict, the run's success and
    # that the run's one fix pass is still unused.
    state, report = shared.fix_loop(engine, state, resolved, manager, report, loaded)
    if shared.exit_code_for(state):
        raise typer.Exit(code=shared.exit_code_for(state))
