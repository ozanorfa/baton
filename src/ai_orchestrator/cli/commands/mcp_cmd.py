"""`batonai mcp` — serve baton's tools over MCP on stdio (ADR-047)."""

from pathlib import Path

import typer


def mcp(
    project_dir: str = typer.Option(
        None, "--project", help="Default project for tools that take one (default: cwd)."
    ),
) -> None:
    """Run baton as an MCP server (stdio) for Claude Code, Codex or any MCP client.

    Register it, e.g.: claude mcp add baton -- batonai mcp
    """
    from ai_orchestrator.mcp_server import main

    main(Path(project_dir).resolve() if project_dir else None)
