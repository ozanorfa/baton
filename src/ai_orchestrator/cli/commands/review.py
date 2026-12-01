"""`batonai review` — send the current working-tree diff to the Reviewer (ADR-022).

A one-shot, pipeline-free review: capture the uncommitted changes (yours or a
prior run's), assemble the Reviewer's normal context around them, and print the
verdict. Like `batonai ask --role reviewer`, but it auto-captures the diff and builds
the proper reviewer context. The Reviewer never edits anything (allow_edits=False).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import typer

from ai_orchestrator.cli import render
from ai_orchestrator.config.loader import ConfigError, load_config
from ai_orchestrator.context.manager import ContextManager
from ai_orchestrator.core import ledger
from ai_orchestrator.core.models import AgentRequest, AgentResult, StageSpec
from ai_orchestrator.core.workspace import snapshot_changes
from ai_orchestrator.providers import load_all
from ai_orchestrator.providers.base import invoke
from ai_orchestrator.providers.registry import UnknownProviderError
from ai_orchestrator.transport.headless import HeadlessTransport


class ReviewError(Exception):
    """A review that cannot start (no git, nothing to review, bad config)."""

    def __init__(self, message: str, *, clean: bool = False):
        super().__init__(message)
        self.clean = clean  # True: nothing to review — not a failure


@dataclass
class ReviewOutcome:
    result: AgentResult
    provider: str
    command: str
    patch: str


def perform_review(
    project_dir: Path, message: str | None = None, *, kind: str = "review",
    patch: str | None = None, on_start: Callable[[str, str, int], None] | None = None,
    timeout_cap: int | None = None,
) -> ReviewOutcome:
    """The Reviewer over a diff — the working tree's by default — in the
    Reviewer's normal context. Shared by `batonai review`, the guard hook
    (ADR-046), the MCP server (ADR-047) and `batonai eval` (ADR-045)."""
    if patch is None:
        snapshot = snapshot_changes(project_dir)
        if snapshot is None:
            raise ReviewError("not a git repository (or git unavailable) — nothing to diff.")
        if not snapshot.changed:
            raise ReviewError("nothing to review — working tree is clean.", clean=True)
        patch = snapshot.patch

    try:
        loaded = load_config(project_dir)
    except ConfigError as exc:
        raise ReviewError(str(exc)) from exc

    role_cfg = loaded.config.roles.get("reviewer")
    if role_cfg is None:
        raise ReviewError(
            f"no 'reviewer' role configured; configured roles: {sorted(loaded.config.roles)}"
        )
    provider_cfg = loaded.config.providers[role_cfg.provider]
    try:
        adapter_cls = load_all().get(role_cfg.provider)
    except UnknownProviderError as exc:
        raise ReviewError(str(exc)) from exc

    # Assemble the Reviewer's normal context (reviewer.md template + layers),
    # feeding the captured diff as its one admitted input.
    context = ContextManager(
        project_dir,
        loaded.config.context.project_profile,
        include_health=loaded.config.context.health,
        lessons_relpath=loaded.config.context.lessons,
    )
    spec = StageSpec(name="reviewer", role="reviewer", inputs=["diff.patch"], output="review.md")
    request = message or "Review the current working-tree changes."
    prompt = context.build(spec, request, {"diff.patch": patch})

    adapter = adapter_cls.configure(
        provider_cfg.command, provider_cfg.model, provider_cfg.allow_commands
    )
    timeout_s = provider_cfg.timeout_s
    if timeout_cap is not None:
        timeout_s = min(timeout_s, timeout_cap)
    agent_request = AgentRequest(
        role="reviewer", prompt=prompt, workdir=project_dir,
        timeout_s=timeout_s, allow_edits=False,
    )
    if on_start is not None:
        on_start(role_cfg.provider, provider_cfg.command, timeout_s)
    started = time.monotonic()
    result = invoke(adapter, HeadlessTransport(), agent_request)
    ledger.record_call(
        project_dir, kind, role_cfg.provider, result, round(time.monotonic() - started, 1)
    )
    return ReviewOutcome(
        result=result, provider=role_cfg.provider, command=provider_cfg.command, patch=patch
    )


def review(
    message: str = typer.Option(
        None, "-m", "--message", help="Extra instruction for the reviewer (e.g. focus on security)."
    ),
) -> None:
    """Review the current working-tree changes with the Reviewer's model."""
    project_dir = Path.cwd()

    def announce(provider: str, command: str, timeout_s: int) -> None:
        render.console.print(f"[dim]reviewer → {provider} ({command}), timeout {timeout_s}s…[/dim]")

    try:
        outcome = perform_review(project_dir, message, on_start=announce)
    except ReviewError as exc:
        if exc.clean:
            render.console.print(f"[yellow]{exc}[/yellow]")
            raise typer.Exit(code=0) from exc
        render.render_error(str(exc))
        raise typer.Exit(code=2) from exc

    result = outcome.result
    if not result.success:
        render.render_error(
            f"provider {outcome.provider} failed: {result.error or 'unknown error'}"
        )
        if result.text:
            render.console.print(result.text)
        raise typer.Exit(code=1)

    render.console.print(result.text)
    render.render_usage_line(result)
