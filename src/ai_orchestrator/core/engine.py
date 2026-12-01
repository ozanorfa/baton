"""The pipeline engine (ARCHITECTURE.md §2.2) — deliberately boring.

A sequential interpreter over a static stage list. MVP semantics: no retries,
no escalation, no parallelism, no reordering (ADR-004, ADR-008). Every state
transition is persisted before the next action (ADR-005), so a crash at any
point leaves an inspectable, resumable run directory.

Session chaining (ADR-015): when two stages share a provider (e.g. Planner
and Reviewer both Codex by default), the later one resumes the earlier one's
session instead of cold-starting, cutting redundant repo re-exploration.
Never crosses providers — that's a hard vendor boundary, not a choice.

Three bounded additions since (all decided by config, never by a model):
a run may stop on purpose after a named stage (ADR-039), a stage may move to
a fallback provider when its own runs out of quota (ADR-043), and after an
edit-stage the plan's named files are compared with the diff (ADR-038).
"""

from collections.abc import Callable

from ai_orchestrator.core.drift import drift_report
from ai_orchestrator.core.models import (
    AgentRequest,
    RunState,
    RunStatus,
    StageResult,
    StageSpec,
    StageStatus,
    utcnow,
)
from ai_orchestrator.core.routing import ResolvedStage
from ai_orchestrator.core.run_manager import RunManager
from ai_orchestrator.core.workspace import snapshot_changes
from ai_orchestrator.observability import events as ev
from ai_orchestrator.observability.events import EventLog
from ai_orchestrator.transport.base import Transport

PromptBuilder = Callable[[StageSpec, str, dict[str, str]], str]

# ADR-021: a legitimate no-op. An edit-stage that makes no workspace change AND
# emits this marker in its summary is a valid "nothing needed" outcome, not the
# silent permission-block failure. Absent marker + zero change still fails — so
# this only ever relaxes a false negative, never masks a real block.
NO_CHANGES_MARKER = "CHANGE_STATUS: no_changes_needed"

# ADR-043: said to an edit-stage's fallback provider, which inherits whatever
# the quota-stopped attempt had already written.
FALLBACK_NOTE = (
    "\n\n## Note from the orchestrator\n\n"
    "A previous attempt at this stage, by another AI provider, stopped early "
    "because that provider ran out of quota. Any files it had already changed are "
    "still in the working tree: inspect the current changes (e.g. `git status`, "
    "`git diff`) before you start, keep what is right, and finish the job.\n"
)

# A session is reusable only by a stage of the same provider AND the same write
# access (ADR-015): keyed by both, so a provider used at two access levels in
# one pipeline (e.g. codex as read-only planner and as test writer) keeps one
# chain per level instead of the later one silently replacing the earlier.
SessionKey = tuple[str, bool]


class ResumeError(Exception):
    """Resume is impossible or ambiguous; message says why."""


def naive_prompt_builder(spec: StageSpec, request: str, artifacts: dict[str, str]) -> str:
    """Bare-bones fallback (used by unit tests). Production wiring passes
    ContextManager.build (context/manager.py) — the layered system."""
    parts = [f"You are the {spec.role}.", "", f"## Request\n{request}"]
    for name in spec.inputs:
        if name in artifacts:
            parts.append(f"## Input: {name}\n{artifacts[name]}")
    return "\n\n".join(parts)


class PipelineEngine:
    def __init__(
        self,
        run_manager: RunManager,
        transport: Transport,
        prompt_builder: PromptBuilder = naive_prompt_builder,
        event_sink: Callable[[dict], None] | None = None,
        session_chaining: bool = True,
    ):
        self.run_manager = run_manager
        self.transport = transport
        self.prompt_builder = prompt_builder
        self.event_sink = event_sink
        self.session_chaining = session_chaining

    def execute(
        self,
        request: str,
        resolved: list[ResolvedStage],
        *,
        preset: str | None = None,
        pause_after: str | None = None,
        fix_loop: bool = False,
    ) -> RunState:
        state = self.run_manager.create_run(
            request,
            [r.spec for r in resolved],
            preset=preset,
            enabled_stages=[r.spec.name for r in resolved if r.enabled],
            fix_loop=fix_loop,
        )
        log = EventLog(self.run_manager.logs_dir(state.run_id), sink=self.event_sink)
        log.emit(ev.RUN_STARTED, run_id=state.run_id, request=request)
        return self._run(state, resolved, artifacts={}, start=0, log=log, pause_after=pause_after)

    def resume(
        self,
        state: RunState,
        resolved: list[ResolvedStage],
        from_stage: str | None = None,
        pause_after: str | None = None,
    ) -> RunState:
        """Continue a run from its failed stage (or `from_stage`), reusing all
        artifacts already on disk (ADR-005: resume falls out of the file layout)."""
        names = [r.spec.name for r in resolved]
        if from_stage is not None:
            if from_stage not in names:
                raise ResumeError(f"unknown stage {from_stage!r}; stages: {names}")
            start = names.index(from_stage)
        else:
            start = next(
                (
                    i
                    for i, s in enumerate(state.stages)
                    if s.status not in (StageStatus.SUCCEEDED, StageStatus.SKIPPED)
                ),
                None,
            )
            if start is None:
                raise ResumeError(
                    f"run {state.run_id} completed successfully — nothing to resume "
                    "(use --from <stage> to deliberately redo a stage)"
                )

        for i in range(start, len(state.stages)):
            old = state.stages[i]
            state.stages[i] = StageResult(name=old.name, role=old.role)
        state.status = RunStatus.RUNNING
        self.run_manager.save(state)

        artifacts: dict[str, str] = {}
        artifacts_dir = self.run_manager.artifacts_dir(state.run_id)
        for path in sorted(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else []:
            if path.is_file():
                artifacts[path.name] = path.read_text(encoding="utf-8")

        log = EventLog(self.run_manager.logs_dir(state.run_id), sink=self.event_sink)
        log.emit(
            ev.RUN_RESUMED,
            run_id=state.run_id,
            from_stage=state.stages[start].name,
            reused_artifacts=sorted(artifacts),
        )
        return self._run(
            state, resolved, artifacts=artifacts, start=start, log=log, pause_after=pause_after
        )

    def revise(
        self,
        state: RunState,
        resolved: list[ResolvedStage],
        correction: str,
        from_stage: str | None = None,
    ) -> RunState:
        """Continue a COMPLETED run with a correction, without starting over (ADR-019).

        The correction is appended to the run's request so it reaches every
        re-run stage (the Coder does not see review.md by contract, so the
        request layer is the reliable channel). Sessions from the prior run are
        carried forward per provider, so same-provider stages — including the
        re-run Coder — resume rather than cold-start: the Coder remembers its
        own prior work and treats the correction as the next turn.
        """
        names = [r.spec.name for r in resolved]
        if from_stage is not None:
            if from_stage not in names:
                raise ResumeError(f"unknown stage {from_stage!r}; stages: {names}")
            start = names.index(from_stage)
        else:
            # Default: redo from the Coder — keep the plan, re-implement + re-review.
            start = next((i for i, r in enumerate(resolved) if r.spec.role == "coder"), 0)

        # Capture prior sessions from ALL succeeded stages BEFORE the tail reset,
        # so a re-run stage can resume its own session (see docstring).
        specs_by_name = {r.spec.name: r for r in resolved}
        carried: dict[SessionKey, str] = {}
        for rec in state.stages:
            rstage = specs_by_name.get(rec.name)
            if rec.status is StageStatus.SUCCEEDED and rec.provider and rec.session_id and rstage:
                carried[(rec.provider, rstage.allow_edits)] = rec.session_id

        # ADR-041: the re-run Reviewer sees its own last review, so it can say
        # which findings were fixed, which are still open, and rule on any the
        # Coder disputed — instead of reviewing from scratch.
        review_path = self.run_manager.artifacts_dir(state.run_id) / "review.md"
        if review_path.is_file():
            self.run_manager.save_artifact(
                state, "previous_review.md", review_path.read_text(encoding="utf-8")
            )

        state.request = f"{state.request}\n\n## Correction (revise)\n{correction}"

        for i in range(start, len(state.stages)):
            old = state.stages[i]
            state.stages[i] = StageResult(name=old.name, role=old.role)
        state.status = RunStatus.RUNNING
        self.run_manager.save(state)

        artifacts: dict[str, str] = {}
        artifacts_dir = self.run_manager.artifacts_dir(state.run_id)
        for path in sorted(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else []:
            if path.is_file():
                artifacts[path.name] = path.read_text(encoding="utf-8")

        log = EventLog(self.run_manager.logs_dir(state.run_id), sink=self.event_sink)
        log.emit(
            ev.RUN_REVISED,
            run_id=state.run_id,
            from_stage=state.stages[start].name,
            correction=correction,
            reused_artifacts=sorted(artifacts),
        )
        return self._run(
            state, resolved, artifacts=artifacts, start=start, log=log, carry_sessions=carried,
        )

    def _run(
        self,
        state: RunState,
        resolved: list[ResolvedStage],
        artifacts: dict[str, str],
        start: int,
        log: EventLog,
        carry_sessions: dict[SessionKey, str] | None = None,
        pause_after: str | None = None,
    ) -> RunState:
        request = state.request
        failed = False

        # Seed the per-provider session chain from stages already completed
        # in a prior attempt (resume), keyed by the provider each historically
        # used — not by stage adjacency, so Planner -> Coder -> Reviewer still
        # chains Reviewer to Planner's session when both are the same provider.
        #
        # Each entry also records the allow_edits it was created with: some
        # providers fix sandbox/write-access at session-creation time and
        # reject changing it on resume (verified: `codex exec resume` errors
        # on `-s/--sandbox`). Chaining into a stage with different write
        # needs would silently keep the OLD access level, so we only chain
        # when allow_edits matches — never a silent capability change.
        # `revise` carries the whole prior run's sessions forward (not just the
        # stages before `start`), so a re-run stage can resume its OWN session —
        # e.g. the Coder picks up its prior Claude session and treats the
        # correction as the next turn. The [:start] loop below may still refine
        # these from the untouched head stages.
        provider_sessions: dict[SessionKey, str] = dict(carry_sessions or {})
        specs_by_name = {r.spec.name: r for r in resolved}
        for record_i in state.stages[:start]:
            succeeded = record_i.status is StageStatus.SUCCEEDED
            historical_stage = specs_by_name.get(record_i.name)
            if succeeded and record_i.provider and record_i.session_id and historical_stage:
                # On revise the carried map already holds each provider's LATEST
                # session (e.g. the Reviewer's own), which must win over an
                # earlier head stage's (the Planner's): a re-run Reviewer that
                # resumes its own transcript remembers what it flagged last time.
                provider_sessions.setdefault(
                    (record_i.provider, historical_stage.allow_edits), record_i.session_id
                )

        for position, stage in enumerate(resolved, start=1):
            if position <= start:
                continue  # already succeeded/skipped in a previous attempt
            record = state.stage(stage.spec.name)

            if not stage.enabled:
                record.status = StageStatus.SKIPPED
                self.run_manager.save(state)
                log.emit(ev.STAGE_SKIPPED, stage=stage.spec.name, reason="disabled")
                continue

            # ADR-037: the baseline measures the tree *before* this run's changes.
            # Once an edit-stage has changed it (`diff.patch` exists), re-running
            # the baseline — on `revise --from planner`, `resume --from …` — would
            # measure the run's own edits and call its regressions pre-existing.
            # Keep the original measurement instead.
            if (
                stage.spec.role == "baseline"
                and stage.spec.output in artifacts
                and "diff.patch" in artifacts
            ):
                record.status = StageStatus.SUCCEEDED
                record.artifact = stage.spec.output
                self.run_manager.save(state)
                log.emit(ev.STAGE_REUSED, stage=stage.spec.name, artifact=stage.spec.output)
                continue

            record.status = StageStatus.RUNNING
            record.provider = stage.provider_name
            record.started_at = utcnow()
            self.run_manager.save(state)
            log.emit(ev.STAGE_STARTED, stage=stage.spec.name, provider=stage.provider_name)

            prompt = self.prompt_builder(stage.spec, request, artifacts)
            self.run_manager.save_prompt(state, position, stage.spec.name, prompt)

            # ADR-034: the "did the coder change anything?" check compares
            # against the tree as it was *right before this stage*, not against
            # HEAD. On `revise`/fix-loop the tree is already dirty with the
            # previous pass's edits, so a HEAD-relative check would always say
            # "changed" and the silent-permission-block detector would be blind.
            # Taken once, before the first attempt: a fallback provider (ADR-043)
            # is judged against the same starting point as the stage as a whole.
            baseline = snapshot_changes(self.run_manager.project_dir) if stage.allow_edits else None

            # The stage's own provider first, then its quota fallbacks (ADR-043).
            # Only a failure the adapter classifies as quota/rate-limit moves on
            # to the next candidate; any other failure is fail-stop as always.
            candidates = [(stage.provider_name, stage.adapter, stage.timeout_s)] + [
                (fb.provider_name, fb.adapter, fb.timeout_s) for fb in stage.fallbacks
            ]
            for attempt, (provider_name, adapter, timeout_s) in enumerate(candidates):
                record.provider = provider_name
                record.fallback_from = stage.provider_name if attempt > 0 else None
                attempt_prompt = prompt
                if attempt > 0 and stage.allow_edits:
                    attempt_prompt = prompt + FALLBACK_NOTE

                resume_session_id = None
                if self.session_chaining and adapter.capabilities.supports_resume:
                    resume_session_id = provider_sessions.get((provider_name, stage.allow_edits))

                agent_request = AgentRequest(
                    role=stage.spec.role,
                    prompt=attempt_prompt,
                    workdir=self.run_manager.project_dir,
                    timeout_s=timeout_s,
                    allow_edits=stage.allow_edits,
                    session_id=resume_session_id,
                )
                log.emit(
                    ev.PROVIDER_INVOKED,
                    stage=stage.spec.name,
                    provider=provider_name,
                    timeout_s=timeout_s,
                    allow_edits=stage.allow_edits,
                    resumed_session=resume_session_id,
                )

                # ADR-030: a note per streamed line, emitted as an ordinary event so
                # the renderer stays the only thing that knows about terminals.
                def _sink(line: str, _stage=stage, _adapter=adapter) -> None:
                    # Straight to the live listener, never to the durable event log:
                    # a note is ephemeral UI, and a long stage would otherwise bloat
                    # orchestrator.jsonl with hundreds of them.
                    if self.event_sink is None:
                        return
                    if note := _adapter.progress_note(line):
                        self.event_sink(
                            {"event": "stage_progress", "stage": _stage.spec.name, "note": note}
                        )

                try:
                    raw = self.transport.run(adapter.build_invocation(agent_request), on_line=_sink)
                    # Persist raw output before evaluating anything (ARCHITECTURE §2.2).
                    # A fallback attempt keeps its own files next to the first one's.
                    logs_dir = self.run_manager.logs_dir(state.run_id)
                    suffix = "" if attempt == 0 else f".{provider_name}"
                    stdout_path = logs_dir / f"{position:02d}-{stage.spec.name}{suffix}.stdout"
                    stdout_path.write_text(raw.stdout, encoding="utf-8")
                    stderr_path = logs_dir / f"{position:02d}-{stage.spec.name}{suffix}.stderr"
                    stderr_path.write_text(raw.stderr, encoding="utf-8")
                    result = adapter.parse(raw)
                except KeyboardInterrupt:
                    # Ctrl-C — or SIGTERM/SIGHUP, which the CLI maps to it — must
                    # leave a resumable run, not a corrupt one (T34, ADR-034).
                    self._abort_stage(
                        state, record, log,
                        "interrupted (Ctrl-C or a stop signal); continue with: "
                        f"batonai resume {state.run_id}",
                    )
                    raise
                except Exception as exc:  # noqa: BLE001 — persist, then propagate
                    # ADR-034: an unexpected error (a transport bug, a crashing
                    # plugin adapter) must not leave run.json saying "running"
                    # forever — that state is unrecoverable from the CLI and renders
                    # as a success in `runs show`. Record it, then let it surface.
                    self._abort_stage(
                        state, record, log,
                        f"unexpected error in stage: {type(exc).__name__}: {exc}; "
                        f"continue with: batonai resume {state.run_id}",
                    )
                    raise

                if (
                    not result.success
                    and attempt + 1 < len(candidates)
                    and adapter.quota_exhausted(raw, result)
                ):
                    log.emit(
                        ev.STAGE_FALLBACK,
                        stage=stage.spec.name,
                        from_provider=provider_name,
                        to_provider=candidates[attempt + 1][0],
                        error=result.error,
                    )
                    continue
                break

            record.finished_at = utcnow()
            record.session_id = result.session_id
            record.usage = result.usage
            if result.success and result.session_id:
                provider_sessions[(record.provider, stage.allow_edits)] = result.session_id

            if not result.success:
                record.status = StageStatus.FAILED
                record.error = result.error or "unknown failure"
                state.status = RunStatus.FAILED
                self.run_manager.save(state)
                log.emit(
                    ev.STAGE_FAILED,
                    stage=stage.spec.name,
                    error=record.error,
                    raw_stdout=str(stdout_path),
                    duration_s=record.duration_s,
                )
                failed = True
                break  # fail-stop: log, preserve, halt (ADR-008)

            self.run_manager.save_artifact(state, stage.spec.output, result.text)
            artifacts[stage.spec.output] = result.text
            record.artifact = stage.spec.output

            if stage.allow_edits:
                snapshot = snapshot_changes(self.run_manager.project_dir)
                # "Unchanged" = the working tree's diff is byte-identical to the
                # pre-stage baseline (see above). A missing baseline (git
                # unavailable) disables the check, exactly as before.
                # Compared with the baseline whenever there is one: a pass that
                # reverts an earlier pass's edits leaves a *clean* tree, and that
                # is a change, not the silent permission block (found in the
                # 0.3 final read — it failed such a revise as "no changes").
                if baseline is not None and snapshot is not None:
                    stage_changed = snapshot.patch != baseline.patch
                else:
                    stage_changed = snapshot is not None and snapshot.changed
                if snapshot is not None and not stage_changed:
                    if NO_CHANGES_MARKER in result.text:
                        # A declared no-op (ADR-021): the stage explicitly said no
                        # change was needed. Distinct from the silent permission
                        # block below, which produces zero changes WITHOUT the
                        # marker. Falls through to SUCCEEDED with an empty diff.
                        log.emit(ev.STAGE_NO_CHANGES, stage=stage.spec.name)
                    else:
                        # Protocol said success but nothing changed — the silent
                        # permission-block signature (ADR-007; claude fixture
                        # permission_block.json). Only the workspace can tell.
                        record.status = StageStatus.FAILED
                        record.error = (
                            f"{stage.spec.name!r} reported success but no workspace changes "
                            "were detected. Likely causes: a permission block inside the "
                            "provider, or the stage decided no changes were needed (in "
                            f"which case it should emit '{NO_CHANGES_MARKER}'). Inspect "
                            f"its output artifact ({stage.spec.output}) and raw logs."
                        )
                        state.status = RunStatus.FAILED
                        self.run_manager.save(state)
                        log.emit(ev.STAGE_FAILED, stage=stage.spec.name, error=record.error)
                        failed = True
                        break
                if snapshot is not None and snapshot.patch:
                    self.run_manager.save_artifact(state, "diff.patch", snapshot.patch)
                    artifacts["diff.patch"] = snapshot.patch
                    # ADR-038: which planned files changed, which did not, and
                    # what changed without being planned — zero tokens.
                    if "plan.md" in artifacts:
                        try:
                            drift = drift_report(
                                artifacts["plan.md"], snapshot.patch,
                                self.run_manager.project_dir,
                            )
                        except Exception as exc:  # noqa: BLE001 — advisory, never fatal
                            log.emit("drift_failed", stage=stage.spec.name, error=str(exc))
                        else:
                            self.run_manager.save_artifact(state, "drift.md", drift)
                            artifacts["drift.md"] = drift
                elif snapshot is not None:
                    # The tree is back to clean (a revise that undid everything):
                    # an earlier pass's diff and drift must not reach the Reviewer
                    # as if they described the tree now.
                    for name in ("diff.patch", "drift.md"):
                        artifacts.pop(name, None)
                        (self.run_manager.artifacts_dir(state.run_id) / name).unlink(
                            missing_ok=True
                        )

            record.status = StageStatus.SUCCEEDED
            self.run_manager.save(state)
            log.emit(
                ev.STAGE_SUCCEEDED,
                stage=stage.spec.name,
                artifact=stage.spec.output,
                duration_s=record.duration_s,
            )

            # ADR-039: a deliberate stop so a human can read or edit this stage's
            # artifact. Only when something is left to run — pausing after the
            # last stage would be a finished run with a misleading status.
            if pause_after == stage.spec.name and position < len(resolved):
                state.status = RunStatus.PAUSED
                self.run_manager.save(state)
                log.emit(
                    ev.RUN_PAUSED, run_id=state.run_id, after=stage.spec.name,
                    artifact=stage.spec.output,
                )
                return state

        if not failed:
            state.status = RunStatus.SUCCEEDED
            self.run_manager.save(state)
        log.emit(ev.RUN_FINISHED, run_id=state.run_id, status=state.status)
        return state

    def _abort_stage(
        self, state: RunState, record: StageResult, log: EventLog, error: str
    ) -> None:
        """Mark the running stage and the run FAILED and persist — the one thing
        every abnormal exit (Ctrl-C, crash) must do before propagating, so the
        run stays inspectable and `batonai resume` has a true starting point."""
        record.status = StageStatus.FAILED
        record.finished_at = utcnow()
        record.error = error
        state.status = RunStatus.FAILED
        self.run_manager.save(state)
        log.emit(ev.STAGE_FAILED, stage=record.name, error=error)
        log.emit(ev.RUN_FINISHED, run_id=state.run_id, status=state.status)
