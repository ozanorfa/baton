"""`batonai runs` — run history of the current project."""

import json
import sys
from pathlib import Path

import typer
from rich.markup import escape

from ai_orchestrator.cli import render
from ai_orchestrator.cli.opener import open_in_browser
from ai_orchestrator.core.findings import judgeable_findings, load_judgement, save_judgement
from ai_orchestrator.core.html_report import render_html
from ai_orchestrator.core.reporter import SEVERITIES, build_report, diff_stats, review_findings
from ai_orchestrator.core.run_manager import RunManager

runs_app = typer.Typer(help="Browse this project's run history.", no_args_is_help=True)


@runs_app.command("list")
def list_runs() -> None:
    """All runs in this project, oldest first."""
    manager = RunManager(Path.cwd())
    run_ids = manager.list_run_ids()
    if not run_ids:
        render.console.print("no runs yet — try: batonai \"<request>\"")
        return
    rows = []
    for run_id in run_ids:
        state = manager.load_run(run_id)
        rows.append((state, build_report(state, manager)))
    render.render_runs_list(rows)


def _load_or_exit(manager: RunManager, run_id: str | None):
    run_id = run_id or manager.latest_run_id()
    if run_id is None:
        render.render_error('no runs yet — start one with `batonai "<request>"`.')
        raise typer.Exit(code=2)
    try:
        return manager.load_run(run_id)
    except FileNotFoundError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=2) from exc


@runs_app.command("show")
def show_run(
    run_id: str = typer.Argument(..., help="Run id (see `batonai runs list`)."),
    html: bool = typer.Option(
        False, "--html",
        help="Also write a self-contained report.html (plan, diff, review, costs) to share.",
    ),
    open_it: bool = typer.Option(False, "--open", help="Open the HTML report in a browser."),
) -> None:
    """Per-stage detail of one run."""
    manager = RunManager(Path.cwd())
    state = _load_or_exit(manager, run_id)
    report = build_report(state, manager)
    render.console.print(f"[bold]request:[/bold] {escape(state.request)}")
    render.render_run_summary(state, manager.run_dir(state.run_id), report)
    if html or open_it:
        artifacts_dir = manager.artifacts_dir(state.run_id)
        artifacts = {
            p.name: p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(artifacts_dir.iterdir()) if p.is_file()
        } if artifacts_dir.is_dir() else {}
        judgement = load_judgement(manager.run_dir(state.run_id))
        path = manager.run_dir(state.run_id) / "report.html"
        path.write_text(render_html(state, report, artifacts, judgement), encoding="utf-8")
        render.console.print(f"html report: {path}")
        if open_it and not open_in_browser(path):
            render.console.print("[yellow]no browser could be opened — open it yourself.[/yellow]")


@runs_app.command("judge")
def judge_run(
    run_id: str = typer.Argument(None, help="Run id (default: the most recent run)."),
    real: str = typer.Option(None, "--real", help="Finding IDs that were real, e.g. F1,F3."),
    false: str = typer.Option(
        None, "--false", help="Finding IDs that were not real (false positives), e.g. F2."
    ),
) -> None:
    """Mark each reviewer finding as real or not — the number ADR-036 asks for (ADR-041)."""
    manager = RunManager(Path.cwd())
    state = _load_or_exit(manager, run_id)
    review_path = manager.artifacts_dir(state.run_id) / "review.md"
    if not review_path.is_file():
        render.render_error(f"run {state.run_id} has no review.md — nothing to judge.")
        raise typer.Exit(code=2)
    previous_path = manager.artifacts_dir(state.run_id) / "previous_review.md"
    earlier = load_judgement(manager.run_dir(state.run_id))
    # ADR-041: every finding the run's reviews raised — a finding the fix pass
    # fixed is still a catch to count — merged with earlier judgements.
    findings = judgeable_findings(
        review_path.read_text(encoding="utf-8"),
        previous_path.read_text(encoding="utf-8") if previous_path.is_file() else None,
        earlier.findings if earlier else None,
    )
    if not findings:
        render.console.print(
            f"run {state.run_id}: the review lists no findings — nothing to judge."
        )
        return

    def ids(value: str | None) -> set[str]:
        return {v.strip().upper() for v in (value or "").split(",") if v.strip()}

    known = {f.id for f in findings}
    marked_real, marked_false = ids(real), ids(false)
    unknown = (marked_real | marked_false) - known
    if unknown:
        render.render_error(
            f"unknown finding id(s): {', '.join(sorted(unknown))} — this review has "
            f"{', '.join(f.id for f in findings)}"
        )
        raise typer.Exit(code=2)

    if marked_real or marked_false:
        for finding in findings:
            if finding.id in marked_real:
                finding.real = True
            elif finding.id in marked_false:
                finding.real = False
    elif sys.stdin.isatty():
        render.console.print(
            f"[bold]run {state.run_id}[/bold] — {len(findings)} finding(s). For each: was it a "
            "real problem in the code? (y = real · n = not real · s = skip)\n"
        )
        for finding in findings:
            render.console.print(f"[bold]{finding.id}[/bold] [dim]{finding.severity or ''}[/dim]")
            render.console.print(finding.text, markup=False, highlight=False)
            answer = typer.prompt("  real?", default="s").strip().lower()[:1]
            if answer in ("y", "n"):
                finding.real = answer == "y"
                note = typer.prompt("  note (optional)", default="", show_default=False)
                finding.note = note.strip()
            render.console.print()
    else:
        render.render_error("no terminal: pass --real and/or --false with finding IDs.")
        raise typer.Exit(code=2)

    path = save_judgement(manager.run_dir(state.run_id), findings)
    judged = [f for f in findings if f.real is not None]
    real_count = sum(1 for f in judged if f.real)
    render.console.print(
        f"judged {len(judged)} of {len(findings)} finding(s): {real_count} real, "
        f"{len(judged) - real_count} not · saved {path}"
    )



def measure_run(manager: RunManager, run_id: str) -> dict:
    """One run as numbers (ADR-036): what it cost, what it changed, what the
    Reviewer found. Everything is read from the run directory; nothing is
    estimated — a missing artifact is reported as missing, not as zero."""
    state = manager.load_run(run_id)
    report = build_report(state, manager)
    artifacts = manager.artifacts_dir(run_id)
    patch_file = artifacts / "diff.patch"
    review_file = artifacts / "review.md"
    files = added = removed = None
    if patch_file.is_file():
        files, added, removed = diff_stats(patch_file.read_text(encoding="utf-8"))
    previous_file = artifacts / "previous_review.md"
    previous = previous_file.read_text(encoding="utf-8") if previous_file.is_file() else None
    findings = (
        review_findings(review_file.read_text(encoding="utf-8"), previous)
        if review_file.is_file() else None
    )
    judgement = load_judgement(manager.run_dir(run_id))
    stages = [s for s in state.stages if s.status.value in ("succeeded", "failed")]
    return {
        "run_id": run_id,
        "request": state.request.splitlines()[0][:80],
        "status": state.status.value,
        "stages": [s.name for s in stages],
        "wall_s": round(report.wall_duration_s) if report.wall_duration_s is not None else None,
        "input_tokens": report.total_input_tokens,
        "output_tokens": report.total_output_tokens,
        "cost_usd": report.total_cost_usd,
        "cost_excludes": report.cost_unreported,  # providers that reported no $
        "verdict": report.verdict,
        "findings": findings,
        # ADR-041: the user's own count of findings that were real
        "findings_real": judgement.real if judgement else None,
        "findings_judged": judgement.judged if judgement else None,
        # ADR-037: the project's tests before/after the coder
        "tests_before": report.tests_before,
        "tests_after": report.tests_after,
        "files_changed": files,
        "lines_added": added,
        "lines_removed": removed,
    }


def _cell(value) -> str:
    return "—" if value is None else str(value)


@runs_app.command("export")
def export_runs(
    run_ids: list[str] | None = typer.Argument(  # noqa: B008 — Typer idiom
        None, help="Run ids (default: every run)."
    ),
    fmt: str = typer.Option("md", "--format", help="md (a Markdown table) or json."),
) -> None:
    """Measurements per run, ready to paste into an evaluation table (ADR-036)."""
    manager = RunManager(Path.cwd())
    ids = run_ids or manager.list_run_ids()
    if not ids:
        render.console.print("no runs yet — try: batonai \"<request>\"")
        return
    try:
        rows = [measure_run(manager, run_id) for run_id in ids]
    except FileNotFoundError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=2) from exc

    if fmt == "json":
        typer.echo(json.dumps(rows, indent=2))
        return
    if fmt != "md":
        render.render_error(f"unknown format {fmt!r}; use md or json")
        raise typer.Exit(code=2)

    sev = " / ".join(SEVERITIES)
    typer.echo(
        "| run | request | status | wall s | tokens in/out | cost $ | verdict | "
        f"findings raised ({sev}) | real | tests | files | +/- |"
    )
    typer.echo("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        tokens = (
            f"{r['input_tokens']:,}/{r['output_tokens'] or 0:,}"
            if r["input_tokens"] is not None else "—"
        )
        cost = f"{r['cost_usd']:.2f}" if r["cost_usd"] is not None else "—"
        if r["cost_excludes"]:
            cost += f" + {'/'.join(r['cost_excludes'])}"
        found = (
            " / ".join(str(r["findings"][s]) for s in SEVERITIES) if r["findings"] else "—"
        )
        plus_minus = (
            f"+{r['lines_added']}/-{r['lines_removed']}" if r["files_changed"] is not None else "—"
        )
        real = (
            f"{r['findings_real']}/{r['findings_judged']}"
            if r["findings_judged"] is not None else "—"
        )
        typer.echo(
            f"| {r['run_id']} | {r['request']} | {r['status']} | {_cell(r['wall_s'])} | "
            f"{tokens} | {cost} | {_cell(r['verdict'])} | {found} | {real} | "
            f"{_tests_cell(r['tests_before'], r['tests_after'])} | "
            f"{_cell(r['files_changed'])} | {plus_minus} |"
        )


def _tests_cell(before: str | None, after: str | None) -> str:
    if after is None:
        return "—"
    mark = {"PASSED": "pass", "FAILED": "fail"}
    return f"{mark[before]}→{mark[after]}" if before else mark[after]
