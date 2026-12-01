"""`batonai run "<request>"` — the pipeline. Reachable as bare `batonai "<request>"`
via the argv rewrite in app.main()."""

import os
import shlex
import subprocess
from pathlib import Path

import typer

from ai_orchestrator.cli import render
from ai_orchestrator.cli.commands import _shared as shared
from ai_orchestrator.core.models import RunStatus, StageStatus
from ai_orchestrator.core.reporter import save_report
from ai_orchestrator.core.workspace import EXCLUDE_PATHSPECS
from ai_orchestrator.transport.headless import HeadlessTransport


def _warn_if_dirty_git_tree(project_dir: Path) -> None:
    """ADR-007: a run should start from a clean tree so its diff is unambiguous."""
    try:
        # Same exclusions as the captured diff (ADR-027): baton's own `.ai/` (an
        # uncommitted `batonai init`) and generated files such as __pycache__
        # never reach the reviewer, so they must not make the tree read "dirty".
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", ".", *EXCLUDE_PATHSPECS],
            cwd=project_dir, capture_output=True, text=True, encoding="utf-8",
            timeout=10, shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return
    if status.returncode != 0:
        # Not a git repo: diff capture and silent-failure detection are off (ADR-013).
        render.console.print(
            "[yellow]⚠ not a git repository — diff capture and the no-change safety "
            "check are disabled. Run `git init` first to enable them.[/yellow]"
        )
    elif not _has_commits(project_dir):
        # ADR-029: reported, never fixed — baton creates no commits outside
        # `batonai publish` (ADR-020), so it names the state and the remedy.
        render.console.print(
            "[yellow]⚠ this repository has no commits yet — there is no baseline to "
            "diff against, so the whole project will read as the coder's work.\n"
            "  fix: git add -A && git commit -m \"initial commit\"[/yellow]"
        )
    elif status.stdout.strip():
        render.console.print(
            "[yellow]⚠ git working tree is not clean — the coder's changes will mix "
            "with yours in the reviewer's diff. Consider committing or stashing first.[/yellow]"
        )


def _has_commits(project_dir: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=project_dir, capture_output=True, text=True, encoding="utf-8",
            timeout=10, shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return True  # can't tell → don't cry wolf
    return proc.returncode == 0


def run(
    request: str = typer.Argument(..., help="What you want done."),
    with_designer: bool = typer.Option(
        False, "--with-designer", help="Enable the optional Designer stage for this run."
    ),
    with_tester: bool = typer.Option(
        False, "--with-tester",
        help="Enable the optional Tester stage (runs the project's tests, zero-LLM — ADR-024).",
    ),
    with_publisher: bool = typer.Option(
        False, "--with-publisher",
        help="Enable the optional Publisher stage (drafts commit message + PR description; "
        "never runs git itself — ADR-014).",
    ),
    fix_loop: bool = typer.Option(
        False, "--fix-loop",
        help="On a NEEDS WORK verdict, run one automatic fix pass (re-run the Coder with "
        "the review findings, then re-review) — ADR-023.",
    ),
    health: bool = typer.Option(
        False, "--health",
        help="Inject repowise code-health hotspots into every stage prompt (needs the "
        "`repowise` binary; adds ~4s, writes a temporary .repowise/ index) — ADR-025.",
    ),
    preset: str = typer.Option(
        None, "--preset",
        help="Run a named pipeline shape instead of the configured stage list, e.g. "
        "`quick` (no planner) or `tdd` (tests first) — see `batonai presets` (ADR-040).",
    ),
    pause_after: str = typer.Option(
        None, "--pause-after",
        help="Stop after this stage (e.g. planner) so you can read or edit its artifact; "
        "`batonai resume <id>` continues — ADR-039.",
    ),
) -> None:
    """Run the configured pipeline on a request."""
    project_dir = Path.cwd()
    loaded = shared.load_config_or_exit(
        project_dir,
        shared.stage_overrides(
            with_designer=with_designer, with_tester=with_tester,
            with_publisher=with_publisher, fix_loop=fix_loop, health=health,
        ),
        preset=preset,
    )
    transport = HeadlessTransport()
    resolved = shared.preflight_or_exit(loaded, transport)
    pause = shared.resolve_pause(loaded, resolved, pause_after)

    _warn_if_dirty_git_tree(project_dir)
    render.render_run_header(request, resolved, preset=preset)

    engine, manager = shared.build_engine(project_dir, loaded, transport)
    state = shared.drive(
        lambda: engine.execute(
            request, resolved, preset=preset, pause_after=pause,
            fix_loop=loaded.config.pipeline.fix_loop,
        ),
        manager,
    )
    report = save_report(state, manager)
    render.render_run_summary(state, manager.run_dir(state.run_id), report)

    # ADR-039: in a terminal, a pause is a question, not an exit — read or edit
    # the artifact, then carry on in the same command. Piped/CI: the summary
    # above already printed the `batonai resume` line.
    from ai_orchestrator.cli.wizard import is_interactive  # wizard imports this module

    while state.status is RunStatus.PAUSED and is_interactive():
        state = _paused_prompt(state, engine, resolved, manager)
        if state.status is RunStatus.PAUSED:
            break  # the user chose to stop here
        report = save_report(state, manager)
        render.render_run_summary(state, manager.run_dir(state.run_id), report)

    # fix-loop (ADR-023): one automatic fix pass on a blocking verdict.
    state, report = shared.fix_loop(engine, state, resolved, manager, report, loaded)

    if shared.exit_code_for(state):
        raise typer.Exit(code=shared.exit_code_for(state))


def _edit(path: Path) -> None:
    """$VISUAL / $EDITOR when set (blocking, like git), else the OS default app."""
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if editor:
        # posix=False keeps Windows backslashes but also the quotes around
        # "C:\Program Files\…" — strip those, or the launch fails.
        argv = [part.strip('"') for part in shlex.split(editor, posix=os.name != "nt")]
        try:
            subprocess.run([*argv, str(path)], check=False)
            return
        except OSError as exc:
            render.console.print(
                f"[yellow]could not start the editor {editor!r} ({exc}) — "
                "opening the file with the system default instead[/yellow]"
            )
    typer.launch(str(path))
    typer.prompt("edit and save the file, then press Enter", default="", show_default=False)


def _paused_prompt(state, engine, resolved, manager):
    """Ask what to do with a paused run: edit the artifact, continue, or stop."""
    record = next(s for s in reversed(state.stages) if s.status is StageStatus.SUCCEEDED)
    artifact = manager.artifacts_dir(state.run_id) / (record.artifact or "")
    while True:
        choice = typer.prompt(
            f"paused after {record.name} — [e]dit {artifact.name} · [c]ontinue · [s]top here",
            default="c",
        ).strip().lower()[:1]
        if choice == "e":
            _edit(artifact)
            render.console.print(f"[dim]saved {artifact}[/dim]")
        elif choice == "c":
            return shared.drive(
                lambda: engine.resume(state, resolved), manager, run_id_hint=state.run_id
            )
        elif choice == "s":
            render.console.print(f"continue later with: [bold]batonai resume {state.run_id}[/bold]")
            return state
