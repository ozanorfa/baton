"""`batonai presets` — the named pipeline shapes `--preset` accepts (ADR-040)."""

from pathlib import Path

import typer
from rich.markup import escape
from rich.table import Table

from ai_orchestrator.cli import render
from ai_orchestrator.config.loader import ConfigError, load_config


def presets() -> None:
    """List the pipeline presets for `batonai run --preset <name>`."""
    try:
        loaded = load_config(Path.cwd())
    except ConfigError as exc:
        render.render_error(str(exc))
        raise typer.Exit(code=2) from exc
    available = loaded.config.pipeline.presets
    if not available:
        render.console.print("no presets configured (add them under pipeline.presets).")
        return
    table = Table(title="pipeline presets", header_style="bold")
    for column in ("preset", "stages", "switches on", "for"):
        table.add_column(column)
    for name, preset in available.items():
        table.add_row(
            escape(name), escape(" → ".join(preset.stages)),
            escape(", ".join(preset.enable)) or "—", escape(preset.description) or "—",
        )
    render.console.print(table)
    render.console.print(
        "[dim]default stages: " + " → ".join(loaded.config.pipeline.stages)
        + " · use: batonai run --preset <name> \"<request>\"[/dim]"
    )
