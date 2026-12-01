"""The usage ledger: every provider call baton makes, across projects (ADR-044).

Quota pools belong to an account, not to a project — a Claude session limit is
spent by every repository you run baton in. Run directories only know their
own project, and `revise` replaces a stage's record when it re-runs it, so the
per-run files under-count what was really spent. The ledger is an append-only
JSONL file next to the user config that records each finished call once, at
the moment it finishes; `batonai usage` reads it back per provider and window.

Nothing is estimated: a provider that reports no tokens contributes a call
with empty token fields, and the report says how many calls had no numbers.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ai_orchestrator.config.loader import user_config_path
from ai_orchestrator.core.models import AgentResult, RunState, StageStatus

LEDGER_FILE = "usage.jsonl"

# Built-in providers that call no model (ADR-018, ADR-024): they spend no quota,
# so they are not quota pools and never appear in the ledger.
ZERO_TOKEN_PROVIDERS = frozenset({"testrunner", "deterministic"})


@dataclass
class Entry:
    ts: str  # ISO-8601, UTC — when the call finished
    project: str
    provider: str
    kind: str  # pipeline / review / ask / guard / eval
    run_id: str | None = None
    stage: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    duration_s: float | None = None

    @property
    def when(self) -> datetime:
        return datetime.fromisoformat(self.ts)

    @property
    def key(self) -> tuple:
        return (self.run_id, self.stage, self.ts, self.provider)


# `batonai eval` runs the pipeline in a throwaway clone: without this, its
# calls would be filed under a temp path as "pipeline" and vanish from
# `usage --here` (ADR-045).
_ATTRIBUTION: ContextVar[tuple[str, str] | None] = ContextVar("ledger_attribution", default=None)


@contextmanager
def attribute_to(project_dir: Path, kind: str) -> Iterator[None]:
    """Record every call made inside the block under this project and kind."""
    token = _ATTRIBUTION.set((str(project_dir), kind))
    try:
        yield
    finally:
        _ATTRIBUTION.reset(token)


def _attributed(entries: list["Entry"]) -> list["Entry"]:
    override = _ATTRIBUTION.get()
    if override is not None:
        for entry in entries:
            entry.project, entry.kind = override
    return entries


def ledger_path() -> Path:
    return user_config_path().parent / LEDGER_FILE


def _append(entries: list[Entry]) -> None:
    if not entries:
        return
    path = ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps(asdict(entry)) + "\n")
    except OSError:
        # Bookkeeping must never break the work it records (a read-only home,
        # a full disk). The run directory still holds the numbers.
        return


def _stage_entries(state: RunState, since: datetime | None) -> list[Entry]:
    out: list[Entry] = []
    for stage in state.stages:
        if stage.finished_at is None or stage.provider is None:
            continue
        if stage.provider in ZERO_TOKEN_PROVIDERS:
            continue
        if stage.status not in (StageStatus.SUCCEEDED, StageStatus.FAILED):
            continue
        if since is not None and stage.finished_at < since:
            continue
        usage = stage.usage
        out.append(
            Entry(
                ts=stage.finished_at.isoformat(),
                project=str(state.project_dir),
                provider=stage.provider,
                kind="pipeline",
                run_id=state.run_id,
                stage=stage.name,
                input_tokens=usage.input_tokens if usage else None,
                output_tokens=usage.output_tokens if usage else None,
                cost_usd=usage.cost_usd if usage else None,
                duration_s=stage.duration_s,
            )
        )
    return out


def record_run(state: RunState, since: datetime) -> None:
    """Append the stages of `state` that finished at or after `since`."""
    _append(_attributed(_stage_entries(state, since)))


def record_call(
    project_dir: Path, kind: str, provider: str, result: AgentResult,
    duration_s: float | None = None,
) -> None:
    """Append one pipeline-free call (`review`, `ask`, the guard, an eval arm)."""
    usage = result.usage
    _append(_attributed([
        Entry(
            ts=datetime.now(UTC).isoformat(),
            project=str(project_dir),
            provider=provider,
            kind=kind,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            cost_usd=usage.cost_usd if usage else None,
            duration_s=duration_s,
        )
    ]))


def read_ledger(path: Path | None = None) -> list[Entry]:
    path = path or ledger_path()
    if not path.is_file():
        return []
    entries: list[Entry] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entries.append(Entry(**json.loads(line)))
        except (ValueError, TypeError):
            continue  # a torn line from a crash mid-write is skipped, not fatal
    return entries


def with_project_history(entries: list[Entry], states: list[RunState]) -> list[Entry]:
    """Add this project's run history that the ledger does not hold yet (runs
    made before 0.3.0, or while the ledger was unwritable), without doubles."""
    seen = {e.key for e in entries}
    merged = list(entries)
    for state in states:
        for entry in _stage_entries(state, since=None):
            if entry.key not in seen:
                seen.add(entry.key)
                merged.append(entry)
    return merged


@dataclass
class Totals:
    calls: int = 0
    unmeasured: int = 0  # calls whose provider reported no tokens
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    has_cost: bool = False


WINDOWS: tuple[tuple[str, timedelta], ...] = (
    ("last 5 h", timedelta(hours=5)),  # the length of a Claude usage window
    ("last 24 h", timedelta(hours=24)),
    ("last 7 d", timedelta(days=7)),
)


def summarize(
    entries: list[Entry], now: datetime | None = None
) -> dict[str, dict[str, Totals]]:
    """window label → provider → totals."""
    now = now or datetime.now(UTC)
    table: dict[str, dict[str, Totals]] = {}
    for label, span in WINDOWS:
        per_provider: dict[str, Totals] = {}
        for entry in entries:
            if now - entry.when > span or entry.provider in ZERO_TOKEN_PROVIDERS:
                continue  # (zero-token lines written before they were filtered out)
            totals = per_provider.setdefault(entry.provider, Totals())
            totals.calls += 1
            if entry.input_tokens is None and entry.output_tokens is None:
                totals.unmeasured += 1
            totals.input_tokens += entry.input_tokens or 0
            totals.output_tokens += entry.output_tokens or 0
            if entry.cost_usd is not None:
                totals.cost_usd += entry.cost_usd
                totals.has_cost = True
        table[label] = per_provider
    return table
