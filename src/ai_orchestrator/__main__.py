"""`python -m ai_orchestrator` — the same CLI as `batonai`, for when the console
script is not on PATH (the guard hook in a dev checkout, the MCP server's
subprocesses)."""

from ai_orchestrator.cli.app import main

if __name__ == "__main__":
    main()
