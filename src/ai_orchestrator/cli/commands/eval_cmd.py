"""`batonai eval` — does the pipeline beat a single session, on your code? (ADR-045)

    batonai eval run "<request>"      both arms in throwaway clones, then a blind judgement
    batonai eval judge <id>           judge (or re-judge) an eval later
    batonai eval list                 every eval so far, as a table for docs/EVALUATION.md

Arm **single**: the Coder's provider (Claude Code by default) gets the request
verbatim, alone, with command access — a plain single session, as you would
run it yourself headless. Arm **baton**: the configured pipeline on the same
request, with command access and one fix pass, exactly as EVALUATION.md
prescribes. Both start from HEAD in their own clone; your working tree is
never touched. Afterwards the project's tests run in both clones, and you see
the two diffs as X and Y without knowing which arm wrote which.
"""

import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.markup import escape

from ai_orchestrator.cli import render
from ai_orchestrator.cli.commands import _shared as shared
from ai_orchestrator.cli.commands.review import ReviewError, perform_review
from ai_orchestrator.cli.opener import split_command
from ai_orchestrator.core import evaluation as ev
from ai_orchestrator.core import ledger
from ai_orchestrator.core.models import AgentRequest
from ai_orchestrator.core.reporter import (
    VERDICT_PATTERN,
    diff_stats,
    review_findings,
    save_report,
    test_result,
)
from ai_orchestrator.core.workspace import snapshot_changes
from ai_orchestrator.providers import load_all
from ai_orchestrator.providers.testrunner import TestRunnerAdapter
from ai_orchestrator.transport.base import Invocation
from ai_orchestrator.transport.headless import HeadlessTransport

eval_app = typer.Typer(
    help="Compare a single coding session with the pipeline on the same request.",
    no_args_is_help=True,
)

SINGLE_REVIEW_FOCUS = (
    "Review the changes a single AI coding session made for the request below. "
    "There is no written plan: judge the diff on its own merits."
)


def _measure(arm: ev.ArmResult, clone: Path) -> str:
    snapshot = snapshot_changes(clone)
    patch = snapshot.patch if snapshot is not None else ""
    arm.files, arm.added, arm.removed = diff_stats(patch)
    return patch


def _run_tests(clone: Path, command: str | None, transport: HeadlessTransport, out: Path) -> str:
    """The project's test command in a clone → PASSED / FAILED (report saved)."""
    adapter = TestRunnerAdapter.configure(command or "auto")
    request = AgentRequest(role="tester", prompt="", workdir=clone, timeout_s=900)
    result = adapter.parse(transport.run(adapter.build_invocation(request)))
    out.write_text(result.text or (result.error or ""), encoding="utf-8")
    return test_result(result.text) if result.success else None


def _run_setup(clone: Path, setup: str, transport: HeadlessTransport) -> None:
    """The user's setup command in a clone, through the transport: resolved on
    PATH (npm/flutter are .cmd shims on Windows) and killed as a tree on timeout."""
    argv = split_command(setup)
    if not argv:
        raise RuntimeError("--setup is empty")
    raw = transport.run(Invocation(argv=argv, stdin="", workdir=clone, timeout_s=1800))
    if not raw.ok:
        tail = (raw.stdout + raw.stderr).strip()[-1500:]
        reason = raw.error or f"exit {raw.exit_code}"
        raise RuntimeError(f"setup command failed in the {clone.name} clone ({reason}):\n{tail}")


def _single_arm(
    project_dir: Path, clone: Path, request: str, out_dir: Path, transport: HeadlessTransport,
) -> ev.ArmResult:
    arm = ev.ArmResult(arm="single")
    loaded = shared.load_config_or_exit(project_dir, {})
    coder = loaded.config.roles["coder"]
    provider_cfg = loaded.config.providers[coder.provider]
    adapter = load_all().get(coder.provider).configure(
        provider_cfg.command, provider_cfg.model, allow_commands=True
    )
    arm.provider = coder.provider
    invocation = adapter.build_invocation(AgentRequest(
        role="coder", prompt=request, workdir=clone, timeout_s=provider_cfg.timeout_s,
        allow_edits=True,
    ))
    with render.console.status(f"[bold]single session[/bold] ({coder.provider}) working…"):
        raw = transport.run(invocation)
    (out_dir / "single.stdout").write_text(raw.stdout, encoding="utf-8")
    result = adapter.parse(raw)
    ledger.record_call(project_dir, "eval", coder.provider, result, raw.duration_s)
    arm.ok, arm.error, arm.wall_s = result.success, result.error, round(raw.duration_s, 1)
    if result.usage:
        arm.input_tokens = result.usage.input_tokens
        arm.output_tokens = result.usage.output_tokens
        arm.cost_usd = result.usage.cost_usd
    (out_dir / "single.summary.md").write_text(result.text or "", encoding="utf-8")
    mark = "[green]✓[/green]" if result.success else "[red]✗[/red]"
    render.console.print(f"  {mark} single session finished in {arm.wall_s:.0f}s")
    return arm


def _baton_arm(
    project_dir: Path, clone: Path, request: str, out_dir: Path, transport: HeadlessTransport,
    with_tester: bool,
) -> ev.ArmResult:
    arm = ev.ArmResult(arm="baton")
    probe = shared.load_config_or_exit(clone, {})
    coder_provider = probe.config.roles["coder"].provider
    # EVALUATION.md arm B: command access for the coder, one revise on NEEDS WORK.
    overrides = {
        **shared.stage_overrides(with_tester=with_tester, fix_loop=True),
        f"providers.{coder_provider}.allow_commands": True,
    }
    loaded = shared.load_config_or_exit(clone, overrides)
    resolved = shared.preflight_or_exit(loaded, transport)
    render.render_run_header(request, resolved)
    engine, manager = shared.build_engine(clone, loaded, transport)
    started = time.monotonic()
    with ledger.attribute_to(project_dir, "eval"):
        state = shared.drive(lambda: engine.execute(request, resolved, fix_loop=True), manager)
        report = save_report(state, manager)
        state, report = shared.fix_loop(engine, state, resolved, manager, report, loaded)
    arm.wall_s = round(time.monotonic() - started, 1)
    arm.ok = shared.exit_code_for(state) == 0
    arm.run_id = state.run_id
    arm.verdict = report.verdict
    arm.input_tokens = report.total_input_tokens
    arm.output_tokens = report.total_output_tokens
    arm.cost_usd = report.total_cost_usd
    arm.cost_unreported = report.cost_unreported
    review = manager.artifacts_dir(state.run_id) / "review.md"
    previous = manager.artifacts_dir(state.run_id) / "previous_review.md"
    if review.is_file():
        arm.findings = review_findings(
            review.read_text(encoding="utf-8"),
            previous.read_text(encoding="utf-8") if previous.is_file() else None,
        )
    if not arm.ok:
        failed = next((s for s in state.stages if s.error), None)
        arm.error = failed.error if failed else state.status.value
    shutil.copytree(manager.run_dir(state.run_id), out_dir / "baton-run", dirs_exist_ok=True)
    return arm


def _cell(value) -> str:
    return "—" if value is None else str(value)


def _arm_cells(arm: ev.ArmResult) -> list[str]:
    diff = f"{arm.files} files +{arm.added}/-{arm.removed}" if arm.files is not None else "—"
    tokens = (
        f"{arm.input_tokens:,}/{arm.output_tokens or 0:,}" if arm.input_tokens is not None else "—"
    )
    cost = f"${arm.cost_usd:.2f}" if arm.cost_usd is not None else "—"
    if arm.cost_unreported:  # e.g. codex reports tokens but no $: not comparable as-is
        cost += f" + {'/'.join(arm.cost_unreported)} (no $)"
    wall = f"{arm.wall_s:.0f}s" if arm.wall_s is not None else "—"
    findings = (
        "/".join(str(arm.findings.get(k, 0)) for k in ("blocker", "major", "minor"))
        if arm.findings else "—"
    )
    return [
        arm.arm, "ok" if arm.ok else f"failed: {arm.error or '?'}"[:40], _cell(arm.tests), diff,
        tokens, cost, wall, _cell(arm.verdict), findings, _cell(arm.commit_as_is),
    ]


HEADER = ("arm", "status", "tests", "diff", "tokens in/out", "cost", "time", "verdict",
          "findings b/m/m", "commit as-is")


def _print_comparison(record: ev.EvalRecord) -> None:
    from rich.table import Table

    table = Table(title=f"eval {record.eval_id}", header_style="bold")
    for column in HEADER:
        table.add_column(column)
    for name in ev.ARMS:
        if name in record.arms:
            table.add_row(*_arm_cells(record.arms[name]))
    render.console.print(table)
    if record.preferred:
        chosen = record.preferred_arms()
        render.console.print(
            "you preferred: " + (", ".join(chosen) if chosen else "neither")
            + f" [dim](X was {record.blind['X']}, Y was {record.blind['Y']})[/dim]"
        )


def _view(path: Path) -> None:
    pager = shutil.which("less") or shutil.which("more")
    if pager and sys.stdout.isatty():
        subprocess.run([pager, *(["-R"] if pager.endswith("less") else []), str(path)],
                       check=False)
    else:
        render.console.print(path.read_text(encoding="utf-8"), markup=False, highlight=False)


def _ask(prompt: str, choices: tuple[str, ...]) -> str:
    lowered = {c.lower(): c for c in choices}
    while True:
        answer = typer.prompt(f"{prompt} ({' / '.join(choices)})").strip()
        if answer.lower() in lowered:
            return lowered[answer.lower()]
        render.console.print(f"[yellow]please answer one of: {', '.join(choices)}[/yellow]")


def _judge(directory: Path, record: ev.EvalRecord, prefer: str | None,
           x: str | None, y: str | None) -> None:
    """Blind: only the diffs and their test results are shown before the choice."""
    if prefer is None and not sys.stdin.isatty():
        render.console.print(
            f"[dim]judge later: batonai eval judge {record.eval_id}[/dim]"
        )
        return
    if prefer is None:
        render.console.print(f"\n[bold]Blind judgement[/bold] — {escape(record.request)}")
        for label in ("X", "Y"):
            arm = record.arms[record.blind[label]]
            diff = f"{arm.files} files, +{arm.added}/-{arm.removed}" if arm.files is not None \
                else "no diff"
            render.console.print(f"  {label}: {diff}, tests {arm.tests or 'not run'} · "
                                 f"{directory / f'{label}.patch'}")
        while True:
            choice = typer.prompt("view [x] · view [y] · [j]udge now", default="j").lower()[:1]
            if choice in ("x", "y"):
                _view(directory / f"{choice.upper()}.patch")
            elif choice == "j":
                break
        x = _ask("X — commit as-is?", ev.VERDICTS)
        y = _ask("Y — commit as-is?", ev.VERDICTS)
        prefer = _ask("Which one would you rather commit?", ev.PREFERENCES)
    record.arms[record.blind["X"]].commit_as_is = x
    record.arms[record.blind["Y"]].commit_as_is = y
    record.preferred = prefer
    record.judged_at = datetime.now(UTC).isoformat(timespec="seconds")
    ev.save_record(directory, record)


@eval_app.command("run")
def run_eval(
    request: str = typer.Argument(..., help="The task, worded exactly as you would give it."),
    setup: str = typer.Option(
        None, "--setup",
        help="Command run in each fresh clone first, e.g. 'uv sync' or 'npm ci' "
        "(clones start without installed dependencies).",
    ),
    with_tester: bool = typer.Option(
        False, "--with-tester", help="Give the pipeline arm its tester stage as well."
    ),
    tests: bool = typer.Option(
        True, "--tests/--no-tests",
        help="Run the project's test command in both clones afterwards.",
    ),
    review_single: bool = typer.Option(
        False, "--review-single",
        help="Also have the Reviewer review the single session's diff (one extra call): "
        "would a second model have caught something the single session shipped?",
    ),
    keep: bool = typer.Option(False, "--keep", help="Keep the two clones (paths printed)."),
) -> None:
    """Run both arms on the same commit, measure them, then judge blind."""
    project_dir = Path.cwd()
    commit = ev.head_commit(project_dir)
    if commit is None:
        render.render_error("eval needs a git repository with at least one commit.")
        raise typer.Exit(code=shared.EXIT_USAGE)
    snapshot = snapshot_changes(project_dir)
    if snapshot is not None and snapshot.changed:
        render.console.print(
            "[yellow]⚠ uncommitted changes are not part of the eval — both arms start from "
            f"HEAD {commit[:12]}.[/yellow]"
        )
    loaded = shared.load_config_or_exit(project_dir, {})
    transport = HeadlessTransport()
    # Fail before spending anything: the pipeline's providers must be healthy.
    shared.preflight_or_exit(loaded, transport)

    record = ev.EvalRecord(
        eval_id=ev.new_eval_id(), request=request, base_commit=commit,
        created_at=datetime.now(UTC).isoformat(timespec="seconds"), blind=ev.blind_labels(),
    )
    out_dir = ev.evals_dir(project_dir) / record.eval_id
    out_dir.mkdir()
    workspace = Path(tempfile.mkdtemp(prefix=f"batonai-eval-{record.eval_id}-"))
    clones = {name: workspace / name for name in ev.ARMS}
    render.console.print(
        f"[bold]eval {record.eval_id}[/bold] · base {commit[:12]} · {escape(request)}"
    )
    try:
        for name, clone in clones.items():
            ev.make_clone(project_dir, clone, commit)
            if name == "baton":
                ev.copy_baton_files(project_dir, clone, loaded.config.context.lessons)
            if setup:
                render.console.print(f"[dim]setup in {name} clone: {setup}[/dim]")
                _run_setup(clone, setup, transport)

        render.console.print("\n[bold]arm 1/2 — single session[/bold]")
        record.arms["single"] = _single_arm(
            project_dir, clones["single"], request, out_dir, transport
        )
        render.console.print("\n[bold]arm 2/2 — baton pipeline[/bold]")
        record.arms["baton"] = _baton_arm(
            project_dir, clones["baton"], request, out_dir, transport, with_tester
        )

        test_command = loaded.config.providers.get("testrunner")
        for name, clone in clones.items():
            arm = record.arms[name]
            patch = _measure(arm, clone)
            label = record.label_of(name)
            (out_dir / f"{label}.patch").write_text(patch, encoding="utf-8")
            if tests:
                with render.console.status(f"running the project's tests in the {label} clone…"):
                    arm.tests = _run_tests(
                        clone, test_command.command if test_command else None, transport,
                        out_dir / f"{label}.tests.md",
                    )

        if review_single:
            ev.copy_baton_files(project_dir, clones["single"], loaded.config.context.lessons)
            single = record.arms["single"]
            patch = (out_dir / f"{record.label_of('single')}.patch").read_text(encoding="utf-8")
            if patch.strip():
                try:
                    with render.console.status(
                        "reviewer reading the single session's diff…"
                    ), ledger.attribute_to(project_dir, "eval"):
                        outcome = perform_review(
                            clones["single"], f"{SINGLE_REVIEW_FOCUS}\n\n{request}",
                            kind="eval", patch=patch,
                        )
                    (out_dir / "single.review.md").write_text(outcome.result.text,
                                                              encoding="utf-8")
                    match = VERDICT_PATTERN.search(outcome.result.text)
                    single.verdict = match.group(1).upper() if match else None
                    single.findings = review_findings(outcome.result.text)
                except ReviewError as exc:
                    render.console.print(f"[yellow]single-arm review skipped: {exc}[/yellow]")

        ev.save_record(out_dir, record)
    except (RuntimeError, OSError) as exc:  # a clone or the setup command failed
        render.render_error(f"eval {record.eval_id} stopped: {exc}")
        raise typer.Exit(code=shared.EXIT_USAGE) from exc
    finally:
        if keep:
            render.console.print(f"[dim]clones kept: {workspace}[/dim]")
        else:
            try:
                ev.remove_tree(workspace)
            except OSError as exc:
                # e.g. a file still held open on Windows — never hide the result for it
                render.console.print(
                    f"[yellow]could not remove the temporary clones ({exc}); "
                    f"delete {workspace} by hand[/yellow]"
                )

    _judge(out_dir, record, None, None, None)
    if record.preferred:
        _print_comparison(record)
    render.console.print(f"[dim]eval saved: {out_dir}[/dim]")


@eval_app.command("judge")
def judge_eval(
    eval_id: str = typer.Argument(None, help="Eval id (default: the most recent)."),
    prefer: str = typer.Option(None, "--prefer", help="X, Y, both or neither."),
    x: str = typer.Option(None, "--x", help="Commit X as-is? yes / edits / no."),
    y: str = typer.Option(None, "--y", help="Commit Y as-is? yes / edits / no."),
) -> None:
    """Judge an eval's two diffs blind (or redo the judgement)."""
    project_dir = Path.cwd()
    records = ev.list_records(project_dir)
    if not records:
        render.render_error('no evals yet — start one with `batonai eval run "<request>"`.')
        raise typer.Exit(code=shared.EXIT_USAGE)
    record = next((r for r in records if r.eval_id == eval_id), None) if eval_id else records[-1]
    if record is None:
        render.render_error(f"no eval {eval_id!r} under {project_dir / ev.EVALS_SUBDIR}")
        raise typer.Exit(code=shared.EXIT_USAGE)
    flags = (prefer, x, y)
    if any(flags) and not all(flags):
        render.render_error("pass all of --prefer, --x and --y (or none, to be asked).")
        raise typer.Exit(code=shared.EXIT_USAGE)
    if prefer is not None:
        bad = [v for v, allowed in ((prefer, ev.PREFERENCES), (x, ev.VERDICTS), (y, ev.VERDICTS))
               if v not in allowed]
        if bad:
            render.render_error(f"invalid value(s): {', '.join(bad)}")
            raise typer.Exit(code=shared.EXIT_USAGE)
    directory = project_dir / ev.EVALS_SUBDIR / record.eval_id
    _judge(directory, record, prefer, x, y)
    if record.preferred:
        _print_comparison(record)


@eval_app.command("list")
def list_evals(
    fmt: str = typer.Option("md", "--format", help="md (for docs/EVALUATION.md) or json."),
) -> None:
    """Every eval in this project — one row per arm."""
    records = ev.list_records(Path.cwd())
    if not records:
        render.console.print('no evals yet — try: batonai eval run "<request>"')
        return
    if fmt == "json":
        typer.echo(__import__("json").dumps([asdict(r) for r in records], indent=2))
        return
    if fmt != "md":
        render.render_error(f"unknown format {fmt!r}; use md or json")
        raise typer.Exit(code=shared.EXIT_USAGE)
    typer.echo("| eval | request | " + " | ".join(HEADER) + " | preferred |")
    typer.echo("|---" * (len(HEADER) + 3) + "|")
    for record in records:
        preferred = record.preferred_arms() if record.preferred else None
        for name in ev.ARMS:
            if name not in record.arms:
                continue
            mark = "—" if preferred is None else ("✓" if name in preferred else "")
            typer.echo(
                f"| {record.eval_id} | {record.request.splitlines()[0][:60]} | "
                + " | ".join(_arm_cells(record.arms[name])) + f" | {mark} |"
            )
