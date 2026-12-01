"""Routing engine (ARCHITECTURE.md §2.3): role → adapter, resolved up front.

Every stage is resolved and every distinct provider health-checked before any
stage runs — a pipeline must never die at stage 3 for something detectable at
stage 0. Pure config-driven; no model ever routes (ADR-004).
"""

from dataclasses import dataclass

from ai_orchestrator.config.schema import AppConfig
from ai_orchestrator.context.contracts import contract_for
from ai_orchestrator.core.models import StageSpec
from ai_orchestrator.providers.base import ProviderAdapter
from ai_orchestrator.providers.registry import ProviderRegistry, UnknownProviderError
from ai_orchestrator.transport.base import Transport


class RoutingError(Exception):
    """Raised before any stage runs; names role, provider, and failing check."""


@dataclass(frozen=True)
class Fallback:
    """A provider to retry a stage on after a quota failure (ADR-043)."""

    provider_name: str
    adapter: ProviderAdapter
    timeout_s: int


@dataclass(frozen=True)
class ResolvedStage:
    spec: StageSpec
    provider_name: str
    adapter: ProviderAdapter
    timeout_s: int
    enabled: bool
    allow_edits: bool
    fallbacks: tuple[Fallback, ...] = ()


def stage_enabled(config: AppConfig, name: str) -> bool:
    """Whether a configured stage runs. One rule beyond the role's own flag:
    the `baseline` test run exists only to be compared with the `tester`'s,
    so it runs only when a tester stage in the same pipeline does (ADR-037)."""
    enabled = config.roles[name].enabled
    if name == "baseline":
        tester = config.roles.get("tester")
        enabled = (
            enabled and tester is not None and tester.enabled
            and "tester" in config.pipeline.stages
        )
    return enabled


def build_stage_specs(config: AppConfig) -> list[StageSpec]:
    """Stage list is data from config, never runtime logic (ADR-004).
    Inputs/outputs come from the role contracts (context/contracts.py)."""
    specs: list[StageSpec] = []
    previous_output: str | None = None
    for name in config.pipeline.stages:
        contract = contract_for(name, previous_output)
        specs.append(
            StageSpec(
                name=name,
                role=name,
                optional=not stage_enabled(config, name),
                inputs=list(contract.inputs),
                output=contract.output,
            )
        )
        previous_output = contract.output
    return specs


class RoutingEngine:
    def __init__(self, config: AppConfig, registry: ProviderRegistry):
        self.config = config
        self.registry = registry

    def resolve(self, specs: list[StageSpec], transport: Transport) -> list[ResolvedStage]:
        adapters: dict[str, ProviderAdapter] = {}  # one instance per provider
        resolved: list[ResolvedStage] = []

        def adapter_for(provider_name: str, stage_name: str) -> ProviderAdapter:
            if provider_name not in adapters:
                provider_cfg = self.config.providers[provider_name]
                try:
                    adapter_cls = self.registry.get(provider_name)
                except UnknownProviderError as exc:
                    raise RoutingError(
                        f"stage {stage_name!r} is bound to provider {provider_name!r}, "
                        f"which has no registered adapter: {exc}"
                    ) from exc
                adapters[provider_name] = adapter_cls.configure(
                    provider_cfg.command, provider_cfg.model, provider_cfg.allow_commands
                )
            return adapters[provider_name]

        for spec in specs:
            role_cfg = self.config.roles[spec.role]  # schema guarantees existence
            provider_cfg = self.config.providers[role_cfg.provider]
            fallbacks = tuple(
                Fallback(
                    provider_name=name,
                    adapter=adapter_for(name, spec.name),
                    timeout_s=self.config.providers[name].timeout_s,
                )
                for name in role_cfg.fallback
                if name != role_cfg.provider
            )
            resolved.append(
                ResolvedStage(
                    spec=spec,
                    provider_name=role_cfg.provider,
                    adapter=adapter_for(role_cfg.provider, spec.name),
                    timeout_s=provider_cfg.timeout_s,
                    enabled=stage_enabled(self.config, spec.name),
                    allow_edits=contract_for(spec.role).allow_edits,
                    fallbacks=fallbacks,
                )
            )

        # Health-check each distinct provider exactly once, only for stages that
        # will run — fallbacks included: a contingency that cannot start is
        # reported now, not at the moment it is needed (ADR-043).
        active: dict[str, ProviderAdapter] = {}
        for r in resolved:
            if r.enabled:
                active.setdefault(r.provider_name, r.adapter)
                for fb in r.fallbacks:
                    active.setdefault(fb.provider_name, fb.adapter)
        for provider_name, adapter in active.items():
            health = adapter.health_check(transport)
            if not health.ok:
                stages = [
                    r.spec.name for r in resolved
                    if r.provider_name == provider_name
                    or any(fb.provider_name == provider_name for fb in r.fallbacks)
                ]
                raise RoutingError(
                    f"provider {provider_name!r} (used by: {', '.join(stages)}) failed its "
                    f"health check: {health.detail or 'unavailable'}"
                )
        return resolved
