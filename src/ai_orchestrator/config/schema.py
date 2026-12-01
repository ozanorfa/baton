"""Typed configuration (ARCHITECTURE.md §4).

Unknown keys are tolerated with a warning (forward compatibility); invalid
values fail fast. The loader (loader.py) attaches file/source information to
validation errors.
"""

import warnings

from pydantic import BaseModel, ConfigDict, Field, model_validator

_LENIENT = ConfigDict(extra="allow")


class PresetConfig(BaseModel):
    """A named pipeline shape (ADR-040): which stages, and which of them to
    switch on, for one kind of work — `batonai run --preset <name>`."""

    model_config = _LENIENT

    stages: list[str] = Field(min_length=1)
    enable: list[str] = Field(default_factory=list)  # optional stages this preset turns on
    description: str = ""


class PipelineConfig(BaseModel):
    model_config = _LENIENT

    stages: list[str] = Field(min_length=1)
    # ADR-015: when two stages share a provider (default: planner/reviewer/
    # publisher are all Codex), the later one resumes the earlier one's
    # session instead of cold-starting. Cuts redundant repo re-exploration.
    # Trade-off: the resumed stage inherits the earlier stage's transcript,
    # a deliberate exception to ADR-006 for same-provider stages only.
    # Per-project opt-out: pipeline: {session_chaining: false}
    session_chaining: bool = True
    # ADR-023: when the Reviewer returns NEEDS WORK (a blocking finding), run
    # exactly one automatic fix pass — re-run the Coder with the review findings,
    # then re-review, then stop. Off by default (an extra Coder+Reviewer turn
    # costs quota); opt in per project or with `batonai run --fix-loop`.
    fix_loop: bool = False
    # ADR-039: stop after this stage succeeds (e.g. `planner`) so a human can
    # read/edit its artifact; `batonai resume <id>` continues. Usually set per
    # run with `--pause-after`; a project may make it the default.
    pause_after: str | None = None
    # ADR-040: named stage lists, selected with `--preset <name>`.
    presets: dict[str, PresetConfig] = Field(default_factory=dict)


class RoleConfig(BaseModel):
    model_config = _LENIENT

    provider: str
    enabled: bool = True
    # ADR-043: providers to try, in order, when this role's provider fails with
    # a quota / rate-limit error. Never used for any other kind of failure.
    fallback: list[str] = Field(default_factory=list)


class ProviderConfig(BaseModel):
    model_config = _LENIENT

    command: str
    model: str | None = None
    timeout_s: int = Field(default=600, gt=0)
    # ADR-034: let an edit-stage on this provider run shell commands (tests,
    # linters, the app itself) so it can verify its own work. Off by default:
    # the Coder's prompt asks it to verify, but headless `claude -p` denies
    # every Bash call unless told otherwise, so without this the step silently
    # fails. Turning it on never grants git history or remote operations —
    # the adapter blocks those explicitly (see providers/claude.py).
    allow_commands: bool = False


class ContextConfig(BaseModel):
    model_config = _LENIENT

    project_profile: str = ".ai/project.md"
    # Opt-in repowise code-health hotspots in every stage prompt (ADR-025).
    # Off by default: adds ~4s and writes a temporary .repowise/ index; needs
    # the `repowise` binary (absent → silently skipped, never a hard dependency).
    health: bool = False
    # ADR-042: lessons the user kept from past reviews; every stage reads them
    # as part of the project layer. Written by `batonai learn`; commit it.
    lessons: str = ".ai/lessons.md"


class GuardConfig(BaseModel):
    """`batonai guard` — the reviewer as a Claude Code Stop hook (ADR-046)."""

    model_config = _LENIENT

    # How many times in a row the hook may send Claude back to work on one
    # request before it lets the session stop regardless. Bounded by design.
    max_rounds: int = Field(default=1, ge=1, le=5)


class AppConfig(BaseModel):
    model_config = _LENIENT

    pipeline: PipelineConfig
    roles: dict[str, RoleConfig]
    providers: dict[str, ProviderConfig]
    context: ContextConfig = Field(default_factory=ContextConfig)
    guard: GuardConfig = Field(default_factory=GuardConfig)

    @model_validator(mode="after")
    def _cross_check(self) -> "AppConfig":
        for stage in self.pipeline.stages:
            if stage not in self.roles:
                raise ValueError(
                    f"pipeline stage {stage!r} has no entry under 'roles' "
                    f"(defined roles: {sorted(self.roles)})"
                )
        for role_name, role in self.roles.items():
            if role.provider not in self.providers:
                raise ValueError(
                    f"role {role_name!r} is bound to unknown provider {role.provider!r} "
                    f"(defined providers: {sorted(self.providers)})"
                )
            for fallback in role.fallback:
                if fallback not in self.providers:
                    raise ValueError(
                        f"role {role_name!r} lists unknown fallback provider {fallback!r} "
                        f"(defined providers: {sorted(self.providers)})"
                    )
        for name, preset in self.pipeline.presets.items():
            for stage in preset.stages:
                if stage not in self.roles:
                    raise ValueError(
                        f"preset {name!r} names stage {stage!r}, which has no entry under "
                        f"'roles' (defined roles: {sorted(self.roles)})"
                    )
            for stage in preset.enable:
                if stage not in preset.stages:
                    raise ValueError(
                        f"preset {name!r} enables {stage!r}, which is not one of its stages "
                        f"{preset.stages}"
                    )
        pause = self.pipeline.pause_after
        if pause is not None and pause not in self.roles:
            raise ValueError(
                f"pipeline.pause_after names {pause!r}, which has no entry under 'roles' "
                f"(defined roles: {sorted(self.roles)})"
            )
        return self


def warn_unknown_keys(model: BaseModel, source: str, path: str = "") -> list[str]:
    """Recursively warn about keys not defined in the schema. Returns the paths found."""
    found: list[str] = []
    extra = model.model_extra or {}
    for key in extra:
        found.append(f"{path}{key}")
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, dict):
            # keep the mapping key in the path: `roles.coder.bogus`, not `roles.bogus`
            children = [(f"{key}.", child) for key, child in value.items()]
        elif isinstance(value, list):
            children = [("", child) for child in value]
        else:
            children = [("", value)]
        for sub, child in children:
            if isinstance(child, BaseModel):
                found.extend(warn_unknown_keys(child, source, f"{path}{name}.{sub}"))
    if path == "" and found:
        warnings.warn(
            f"unknown config keys in {source}: {', '.join(sorted(found))}",
            stacklevel=2,
        )
    return found
