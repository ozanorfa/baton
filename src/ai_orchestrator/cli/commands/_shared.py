"""What `run`, `resume` and `revise` have in common (ADR-034).

The three pipeline commands used to carry three copies of the same prelude
(flag → override mapping, config load, routing preflight, engine wiring) and
three copies of the same epilogue (report, summary, exit code). The copies had
already drifted in small ways; this module is the single version.

It also owns the one behaviour none of them had: a Ctrl-C *during* a stage
ends with the run summary and exit 130, so the user sees which stage was cut
short and how to resume it — instead of Click's bare "Aborted!" or, inside the
wizard, a message claiming nothing was changed.
"""

from collections.abc import Callable, Iterable
from pathlib import Path

import typer

from ai_orchestrator.cli import render
from ai_orchestrator.config.loader import ConfigError, LoadedConfig, load_config
from ai_orchestrator.context.manager import ContextManager
from ai_orchestrator.core import ledger
from ai_orchestrator.core.engine import PipelineEngine, ResumeError
from ai_orchestrator.core.models import RunState, RunStatus, utcnow
from ai_orchestrator.core.reporter import Report, save_report
from ai_orchestrator.core.routing import (
    ResolvedStage,
    RoutingEngine,
    RoutingError,
    build_stage_specs,
)
from ai_orchestrator.core.run_manager import RunManager
from ai_orchestrator.providers import load_all
from ai_orchestrator.transport.headless import HeadlessTransport

EXIT_STAGE_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130  # the conventional SIGINT exit code


def stage_overrides(
    *, with_designer: bool = False, with_tester: bool = False, with_publisher: bool = False,
    fix_loop: bool = False, health: bool = False, enable: Iterable[str] = (),
) -> dict[str, object]:
    """Map the per-run flags onto config overrides (highest-precedence layer)."""
    overrides: dict[str, object] = {f"roles.{name}.enabled": True for name in enable}
    if with_designer:
        overrides["roles.designer.enabled"] = True
    if with_tester:
        overrides["roles.tester.enabled"] = True
    if with_publisher:
        overrides["roles.publisher.enabled"] = True
    if fix_loop:
        overrides["pipeline.fix_loop"] = True
    if health:
        overrides["context.health"] = True
    return overrides


def _load(project_dir: Path, overrides: dict[str, object]) -> LoadedConfig:
    try:
        return load_config(project_dir, overrides=overrides)
    except ConfigError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=EXIT_USAGE) from exc


def load_config_or_exit(
    project_dir: Path, overrides: dict[str, object], preset: str | None = None
) -> LoadedConfig:
    """Load config; with a preset (ADR-040), a second pass applies its stage
    list and the optional stages it switches on — presets are config too, so
    the first pass is what tells us which presets exist."""
    loaded = _load(project_dir, overrides)
    if preset is None:
        return loaded
    presets = loaded.config.pipeline.presets
    if preset not in presets:
        available = ", ".join(sorted(presets)) or "none configured"
        render.render_error(f"unknown preset {preset!r} (available: {available})")
        raise typer.Exit(code=EXIT_USAGE)
    chosen = presets[preset]
    preset_layer: dict[str, object] = {"pipeline.stages": list(chosen.stages)}
    preset_layer.update({f"roles.{name}.enabled": True for name in chosen.enable})
    return _load(project_dir, {**overrides, **preset_layer})


def state_overrides(state: RunState, project_dir: Path) -> dict[str, object]:
    """What a run was started with, so `resume`/`revise` rebuild the same
    pipeline without the flags being typed again (ADR-039). Runs made before
    0.3.0 recorded nothing and keep the old behaviour (pass the flags).

    Only roles that still exist are re-enabled: a role removed from the config
    since would otherwise come back as an override with no provider and fail
    validation, instead of the clear "pipeline changed" message resume gives."""
    overrides: dict[str, object] = {"pipeline.fix_loop": True} if state.fix_loop else {}
    if state.enabled_stages:
        known = _load(project_dir, {}).config.roles
        overrides.update(
            {f"roles.{name}.enabled": True for name in state.enabled_stages if name in known}
        )
    return overrides


def resolve_pause(
    loaded: LoadedConfig, resolved: list[ResolvedStage], explicit: str | None
) -> str | None:
    """The stage to pause after, if any (ADR-039). An explicit `--pause-after`
    that cannot happen is a usage error; a project default that does not apply
    to this pipeline shape (a preset without that stage, say) is ignored."""
    target = explicit or loaded.config.pipeline.pause_after
    if target is None:
        return None
    enabled = [r.spec.name for r in resolved if r.enabled]
    if target in enabled[:-1]:
        return target
    if explicit is None:
        return None
    if target not in enabled:
        reason = f"is not an enabled stage of this pipeline ({', '.join(enabled)})"
    else:
        reason = "is the last stage — there is nothing to pause before"
    render.render_error(f"--pause-after {target!r} {reason}")
    raise typer.Exit(code=EXIT_USAGE)


def preflight_or_exit(
    loaded: LoadedConfig, transport: HeadlessTransport
) -> list[ResolvedStage]:
    """Resolve every stage and health-check every provider before spending anything."""
    try:
        specs = build_stage_specs(loaded.config)
        return RoutingEngine(loaded.config, load_all()).resolve(specs, transport)
    except RoutingError as exc:
        render.render_error(f"preflight failed: {exc}")
        raise typer.Exit(code=EXIT_USAGE) from exc


def check_same_pipeline(state: RunState, resolved: list[ResolvedStage], verb: str) -> None:
    """`resume`/`revise` need the run's stage list to match today's config."""
    config_names = [r.spec.name for r in resolved]
    run_names = [s.name for s in state.stages]
    if config_names != run_names:
        render.render_error(
            f"cannot {verb}: the pipeline configuration changed since run {state.run_id}.\n"
            f"  run was:    {run_names}\n"
            f"  config now: {config_names}\n"
            "Start a fresh run instead."
        )
        raise typer.Exit(code=EXIT_USAGE)


def build_engine(
    project_dir: Path, loaded: LoadedConfig, transport: HeadlessTransport
) -> tuple[PipelineEngine, RunManager]:
    manager = RunManager(project_dir)
    context = ContextManager(
        project_dir,
        loaded.config.context.project_profile,
        include_health=loaded.config.context.health,
        lessons_relpath=loaded.config.context.lessons,
    )
    progress = render.ProgressRenderer()
    engine = PipelineEngine(
        manager, transport,
        prompt_builder=context.build,
        event_sink=progress.handle,
        session_chaining=loaded.config.pipeline.session_chaining,
    )
    return engine, manager


def drive(
    action: Callable[[], RunState], manager: RunManager, *, run_id_hint: str | None = None
) -> RunState:
    """Execute one engine action with the shared failure handling.

    - `ResumeError` is a usage error (exit 2) with the engine's message.
    - Ctrl-C: the engine has already recorded the interrupted stage as FAILED
      (T34); here the summary is rendered so the user sees it, then exit 130.
    """
    started = utcnow()
    try:
        state = action()
    except ResumeError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=EXIT_USAGE) from exc
    except KeyboardInterrupt as exc:
        run_id = run_id_hint or manager.latest_run_id()
        render.console.print()
        if run_id is not None:
            try:
                state = manager.load_run(run_id)
            except (FileNotFoundError, OSError, ValueError):
                state = None
            if state is not None:
                ledger.record_run(state, since=started)
                save_report(state, manager)
                render.render_run_summary(state, manager.run_dir(run_id), None)
        render.console.print(
            "[yellow]interrupted — the run above was stopped mid-stage; files the coder "
            "already wrote are still in your working tree.[/yellow]"
        )
        raise typer.Exit(code=EXIT_INTERRUPTED) from exc
    # ADR-044: every call this action made, into the cross-project ledger.
    ledger.record_run(state, since=started)
    return state


FIX_LOOP_CORRECTION = (
    "The reviewer returned NEEDS WORK (blocking findings). Address each finding by "
    "its ID. If you are convinced a finding is wrong, do not ignore it: list it under "
    "**Disputed findings** with the ID and your reason — the reviewer will rule on it. "
    "Then stop.\n\n"
)


def fix_loop(
    engine: PipelineEngine,
    state: RunState,
    resolved: list[ResolvedStage],
    manager: RunManager,
    report: Report,
    loaded: LoadedConfig,
) -> tuple[RunState, Report]:
    """ADR-023: one automatic fix pass on a blocking verdict. Exactly one per
    run — counted on the run itself, so a run resumed after its fix pass
    (which then failed, say) never gets a second."""
    if not (
        loaded.config.pipeline.fix_loop
        and state.status is RunStatus.SUCCEEDED
        and report.verdict == "NEEDS WORK"
        and state.fix_passes == 0
    ):
        return state, report
    review = manager.load_artifact(state, "review.md")
    state.fix_passes += 1  # persisted by revise() before anything runs
    render.console.print(
        "[yellow]⟳ reviewer flagged blockers — running one fix pass (--fix-loop)…[/yellow]"
    )
    state = drive(
        lambda: engine.revise(state, resolved, FIX_LOOP_CORRECTION + review), manager,
        run_id_hint=state.run_id,
    )
    report = save_report(state, manager)
    render.render_run_summary(state, manager.run_dir(state.run_id), report)
    return state, report


def exit_code_for(state: RunState) -> int:
    """0 for a finished or deliberately paused run, 1 for a failed one."""
    return 0 if state.status in (RunStatus.SUCCEEDED, RunStatus.PAUSED) else EXIT_STAGE_FAILED


def finish(state: RunState, manager: RunManager) -> None:
    """Report + summary; exit 1 unless the run succeeded (or paused on purpose)."""
    report = save_report(state, manager)
    render.render_run_summary(state, manager.run_dir(state.run_id), report)
    if exit_code_for(state):
        raise typer.Exit(code=exit_code_for(state))
