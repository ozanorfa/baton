"""`batonai usage` — what each quota pool has spent, across projects (ADR-044)."""

import json
import os
from pathlib import Path

import typer
from rich.table import Table

from ai_orchestrator.cli import render
from ai_orchestrator.core import ledger
from ai_orchestrator.core.reporter import COST_NOTE
from ai_orchestrator.core.run_manager import RunManager


def _project_states(project_dir: Path) -> list:
    manager = RunManager(project_dir)
    states = []
    for run_id in manager.list_run_ids():
        try:
            states.append(manager.load_run(run_id))
        except (OSError, ValueError):
            continue
    return states


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def usage(
    here: bool = typer.Option(False, "--here", help="Only calls made in this project."),
    fmt: str = typer.Option("table", "--format", help="table or json."),
) -> None:
    """Tokens and API-equivalent cost per provider: last 5 h, 24 h and 7 days."""
    project_dir = Path.cwd()
    entries = ledger.with_project_history(ledger.read_ledger(), _project_states(project_dir))
    if here:
        # The guard records the root git reports; a pipeline records the cwd as
        # typed — on Windows those differ in case and short (8.3) names.
        here_key = _path_key(project_dir)
        entries = [e for e in entries if _path_key(Path(e.project)) == here_key]
    summary = ledger.summarize(entries)

    if fmt == "json":
        typer.echo(json.dumps({
            window: {
                provider: {
                    "calls": t.calls, "unmeasured_calls": t.unmeasured,
                    "input_tokens": t.input_tokens, "output_tokens": t.output_tokens,
                    "cost_usd": round(t.cost_usd, 4) if t.has_cost else None,
                }
                for provider, t in per_provider.items()
            }
            for window, per_provider in summary.items()
        }, indent=2))
        return
    if fmt != "table":
        render.render_error(f"unknown format {fmt!r}; use table or json")
        raise typer.Exit(code=2)

    if not any(summary.values()):
        scope = "this project" if here else "any project"
        render.console.print(
            f"no provider calls recorded for {scope} in the last 7 days. "
            f"[dim](ledger: {ledger.ledger_path()})[/dim]"
        )
        return

    table = Table(title="usage by quota pool" + (" — this project" if here else ""),
                  header_style="bold")
    for column in ("window", "provider", "calls", "tokens in", "tokens out", "share", "cost"):
        numeric = column not in ("window", "provider")
        table.add_column(column, justify="right" if numeric else "left")
    for window, per_provider in summary.items():
        total = sum(t.input_tokens + t.output_tokens for t in per_provider.values()) or 1
        first = True
        for provider, t in sorted(per_provider.items(), key=lambda kv: -kv[1].input_tokens):
            measured = t.calls - t.unmeasured
            tokens_known = measured > 0
            share = f"{(t.input_tokens + t.output_tokens) / total:.0%}" if tokens_known else "—"
            calls = f"{t.calls}" + (f" ({t.unmeasured} unmeasured)" if t.unmeasured else "")
            table.add_row(
                window if first else "",
                provider,
                calls,
                f"{t.input_tokens:,}" if tokens_known else "—",
                f"{t.output_tokens:,}" if tokens_known else "—",
                share,
                f"${t.cost_usd:.2f}" if t.has_cost else "—",
            )
            first = False
        table.add_section()
    render.console.print(table)
    render.console.print(
        "share = this provider's tokens / all measured tokens in the window — the quota "
        "spread ADR-016 aims for. unmeasured = the provider reports no usage.",
        style="dim",
    )
    render.console.print(COST_NOTE, style="dim")
