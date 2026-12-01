# Architecture — AI Coding Orchestrator

**Status:** Living · updated 2026-12-01 · fully implemented, M0–M5 + post-MVP (ADR-017–047: opencode/deterministic/testrunner providers, `batonai revise`/`publish`/`review`, repowise code-health context, the `batonai` interactive front door and `setup` command, live progress notes, the ADR-034 hardening pass, Windows, and the 0.3 set — baseline/test-first, drift, pause, presets, findings ledger, lessons, quota fallback, usage ledger, `eval`, `guard`, `mcp`) — adapter table below reflects *verified* CLI behavior, not assumptions
**Related docs:** [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) · [DECISIONS.md](DECISIONS.md) · [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) · [TASKS.md](TASKS.md) · [MVP.md](MVP.md)

---

## 1. Overall Architecture

Four layers with strict downward-only dependencies. Every AI-CLI-specific detail is confined to the provider layer; every process-mechanics detail is confined to the transport layer.

```
┌─────────────────────────────────────────────────────────────┐
│  CLI Layer (Typer + Rich)                                   │
│  batonai (no args → interactive wizard, ADR-026) · run ·    │
│  init · setup · doctor · health · runs · resume · revise ·  │
│  review · publish · config · ask                            │
├─────────────────────────────────────────────────────────────┤
│  Orchestration Core                                         │
│  PipelineEngine · RoutingEngine · ContextManager ·          │
│  RunManager · Reporter                                      │
├─────────────────────────────────────────────────────────────┤
│  Provider Layer                                             │
│  ProviderRegistry → ProviderAdapter (ABC)                   │
│  ├─ ClaudeCodeAdapter    (claude -p --output-format json)   │
│  ├─ CodexAdapter         (codex exec --json; streams        │
│  │                        progress notes, ADR-030)          │
│  ├─ AntigravityAdapter   (agy -p)                            │
│  ├─ OpencodeAdapter      (free-tier Publisher only, ADR-017)│
│  ├─ DeterministicAdapter (zero-LLM Publisher floor, ADR-018)│
│  └─ TestRunnerAdapter    (zero-LLM Tester, ADR-024)          │
├─────────────────────────────────────────────────────────────┤
│  Transport Layer                                             │
│  HeadlessTransport: Popen in its own session/process group  │
│  (timeouts and Ctrl-C kill the whole tree on POSIX and      │
│  Windows alike, ADR-034/035); explicit UTF-8; buffered      │
│  communicate() by default, an opt-in line-read streaming    │
│  path for progress notes (ADR-030) · [post-MVP] TmuxTransport│
└─────────────────────────────────────────────────────────────┘
                            │
                            ▼
              Disk state: .ai/runs/<run-id>/
              (artifacts, prompts, logs, report)
```

**Rules that keep the architecture honest:**

- The core never imports a concrete adapter; it talks to `ProviderAdapter` only.
- Adapters never spawn processes themselves; they build an `Invocation` (argv, stdin, env, timeout) and hand it to a transport.
- No component holds run state in memory only — every state transition is persisted to the run directory first (crash-safe, resumable, inspectable).
- No LLM ever makes a routing decision.

## 2. Components

### 2.1 CLI Layer

Typer application, Rich for output. Thin by design: parses arguments, loads config, delegates to the core, renders results. No business logic.

| Command | Purpose |
|---|---|
| `batonai` (no arguments) | Interactive front door (ADR-026): scans the workspace, offers the setup it finds missing, runs code-health analysis, then asks what to do — hands off to the same `run`/`revise`/`review`/`publish` code below. Prints help instead if stdin/stdout isn't a terminal, so scripts and CI are unaffected |
| `batonai "<request>"` | Run the configured pipeline on a request |
| `batonai init` | Bootstrap `.ai/` in a project (config + project profile; the profile's Stack section is pre-filled by auto-detecting marker files — pubspec.yaml, package.json, pyproject.toml, go.mod, …). Also offers a model choice per provider (ADR-031) |
| `batonai setup` | Change which provider handles each role and which model each provider runs, at any time — merges into `.ai/config.yaml` without disturbing other settings (ADR-032) |
| `batonai doctor` | Verify every configured provider: binary found, version, authenticated |
| `batonai health` | Print the repowise code-health hotspot slice every stage prompt would receive, zero tokens — served from the per-project cache when fresh (`--refresh` to force, ADR-028) |
| `batonai runs list` / `batonai runs show <id>` | Run history and inspection |
| `batonai resume <run-id>` | Continue a failed run from its failed stage (`--with-designer`/`--with-publisher` to keep optional stages enabled) |
| `batonai revise "<correction>"` | Continue the **last** run without starting over — the Coder resumes its own session (ADR-019) |
| `batonai review` | Send the current working-tree diff to the Reviewer, read-only and pipeline-free (ADR-022) |
| `batonai publish` | Draft a commit message; `--commit`/`--push` to actually commit/push — the **only** command that ever runs git, and only on an explicit flag (ADR-020) |
| `batonai config show` | Print merged effective configuration and its sources |
| `batonai ask --role <role> "<prompt>"` | One-shot single-role invocation (debugging/utility) |
| `batonai presets` / `--preset <name>` | Named stage lists per run — `quick`, `tdd`, or the project's own (ADR-040) |
| `--pause-after <stage>` | Stop after a stage with the run PAUSED; `resume` continues from the (possibly edited) artifact (ADR-039) |
| `batonai runs judge` / `runs show --html` | Record which review findings were real (ADR-041); a self-contained HTML page per run |
| `batonai learn` | Keep a rule in `.ai/lessons.md`, read by every stage (ADR-042) |
| `batonai usage` | Cross-project usage per provider from the local ledger (ADR-044) |
| `batonai eval run/judge/list` | Single session vs pipeline on the same commit in throwaway clones, judged blind (ADR-045) |
| `batonai guard install/uninstall/status` | The Reviewer as a Claude Code Stop hook (ADR-046) |
| `batonai mcp` | baton as an MCP server on stdio (ADR-047) |

### 2.2 Pipeline Engine

The heart of the system, and deliberately boring: a sequential interpreter over a static stage list.

```python
@dataclass(frozen=True)
class StageSpec:
    name: str            # "planner", "designer", "coder", "tester", "reviewer", "publisher"
    role: str            # role key → prompt template + input contract
    optional: bool       # e.g. designer: skipped unless enabled
    inputs: list[str]    # artifact names consumed, e.g. ["plan"]
    output: str          # artifact name produced, e.g. "code_changes"
```

Execution loop (pseudocode):

```
for stage in pipeline.stages:                 # order comes from config, never runtime logic
    if stage.optional and not enabled(stage): # explicit config/flag, not inference
        record_skipped(stage); continue
    adapter  = routing.resolve(stage.role)    # role → provider binding
    context  = context_mgr.assemble(stage)    # minimal layered context
    prompt   = templates.render(stage.role, context, inputs)
    result   = adapter.invoke(Invocation(prompt, workdir, timeout))
    persist(stage, prompt, result)            # before anything else
    if result.failed:
        report.fail(stage, result); STOP      # fail-stop: log, preserve, halt
    artifacts[stage.output] = result.artifact
```

MVP semantics: **no retries, no escalation, no parallelism, no reordering.** A failed stage stops the run; the report tells the user exactly what to inspect and how to resume.

**Bounded additions since the MVP — each decided by config, never by a model:**
- *Pause* (ADR-039): `pause_after` ends the loop after the named stage succeeds, with the run `PAUSED`; `resume` re-enters at the next pending stage and reads artifacts from disk, so an edited artifact is the one that counts.
- *Quota fallback* (ADR-043): a stage's candidates are its provider followed by `roles.<role>.fallback`; only a failure the adapter classifies as quota (`quota_exhausted`) moves to the next candidate. Every other failure is still fail-stop.
- *Drift* (ADR-038): after an edit-stage saves `diff.patch`, the engine writes `drift.md` (plan-named paths vs changed paths) — a derived artifact, like the diff.
- *Previous review* (ADR-041): `revise` saves the last `review.md` as `previous_review.md` before re-running.
- *Session keys* (ADR-015): chains are kept per `(provider, allow_edits)`.
- The one-pass fix-loop (ADR-023) stays outside the engine, in the CLI driver.

*Implementation note:* the engine emits events to an optional live sink consumed by the CLI's progress rendering. Since M3, contracts live in `context/contracts.py` and prompts are assembled by `context/manager.py` as designed in §5.

### 2.3 Routing Engine

Pure function from config: `role → provider adapter instance`. Resolution order:

1. Per-run CLI override (`--provider coder=claude`) — highest
2. Project config (`.ai/config.yaml`)
3. User config (`~/.config/batonai/config.yaml`)
4. Built-in defaults

At run start, the routing engine resolves **all** stages up front and health-checks each distinct provider once — a pipeline never fails at stage 3 because of something `batonai doctor` could have caught before stage 1.

### 2.4 Run Manager

Owns the run directory and the run state machine.

```
.ai/runs/2026-07-11_1432_a3f9/
├── run.json               # state machine: request, stages, statuses, timings
├── report.json            # final execution report (Reporter output)
├── artifacts/
│   ├── plan.md             # Planner output
│   ├── design.md           # Designer output (if stage enabled)
│   ├── changes.md          # Coder summary of edits (code lands in the repo itself)
│   ├── diff.patch          # git diff snapshot of the Coder's edits
│   └── review.md           # Reviewer output
├── prompts/                # exact prompt sent to each stage (audit/debug)
│   ├── 01-planner.md
│   └── ...
└── logs/
    ├── orchestrator.jsonl  # structured event log
    └── 03-coder.stderr     # raw provider stderr per stage
```

Stage statuses: `pending → running → succeeded | failed | skipped`. `run.json` is rewritten atomically on every transition, which is what makes `batonai resume` possible: resume = load `run.json`, keep succeeded artifacts, re-enter the loop at the failed stage.

### 2.5 Reporter

Aggregates per-stage data into `report.json` + a Rich terminal summary: stage, provider, model (when reported), duration, token usage (measured when the CLI reports it — Claude's JSON output does — otherwise `null`, never guessed), status, artifact paths. Cost figures carry a standing note (terminal footnote + `cost_note` field in report.json): they are the provider-reported API-equivalent value — subscription plans consume quota, they are not billed per run.

## 3. Provider Layer

### 3.1 Adapter contract

```python
class ProviderAdapter(ABC):
    name: str                          # "claude", "codex", "antigravity"
    capabilities: Capabilities         # supports_resume, reports_tokens, edits_files

    @abstractmethod
    def health_check(self) -> Health: ...          # binary present, version, auth OK
    @abstractmethod
    def build_invocation(self, req: AgentRequest) -> Invocation: ...
    @abstractmethod
    def parse(self, raw: TransportResult) -> AgentResult: ...
```

`AgentResult` carries: `text` (the payload), `success`, `session_id` (if the CLI returns one — stored for future resume), `usage` (tokens/cost or `None`), `raw_path` (full raw output on disk).

The split between `build_invocation` and `parse` keeps adapters **pure and unit-testable**: feed a recorded fixture of real CLI output into `parse()` — no subprocess needed. This is the primary defense against risk R1 (CLI drift): each adapter ships contract tests against recorded real outputs.

### 3.2 Concrete adapters (verified against real CLIs, 2026-07-11)

| Adapter | Invocation | Output | Tokens | Session | Verified quirks |
|---|---|---|---|---|---|
| **ClaudeCodeAdapter** (claude 2.1.207) | `claude -p --output-format json`, prompt on stdin | Structured JSON: result, `session_id`, usage, cost | ✅ measured + cost | ✅ `session_id` (`--resume`) | Edit-roles get `--permission-mode acceptEdits`; with `allow_commands: true` also `--allowedTools Bash` plus a `--disallowedTools` deny list for git history/remote commands and `gh` (ADR-034). **A permission-blocked run exits 0 with `is_error:false`** — protocol-invisible; only the stage-level diff check catches it (T26) |
| **CodexAdapter** (codex-cli 0.144.1) | `codex exec --json --skip-git-repo-check -s <sandbox> -`, prompt on stdin | JSONL events | ✅ measured (`turn.completed`) | ✅ `thread_id` (`codex exec resume`) | Sandbox maps to role write-access: `read-only` for Planner/Reviewer, `workspace-write` for edit-roles — role separation enforced by the OS sandbox, not just prompts |
| **AntigravityAdapter** (agy 1.1.1) | `agy --print-timeout <t>s -p <prompt>` | Plain text | ❌ none reported | ❌ id not printed in `-p` mode | **No stdin prompt support** → argv exception to ADR-010 (amended). `--sandbox` is incompatible with print mode. `--print-timeout` (default 5m) pinned to request timeout |

Prompt payloads are passed via **stdin, not argv** (shell-escaping and length safety) — except Antigravity, which cannot read stdin (ADR-010 amendment).

### 3.3 Session management

**Cross-provider:** every invocation is one-shot headless. Context continuity between *different-vendor* stages comes from **artifacts, not sessions** — the Coder (Claude) reads `plan.md`, not the Planner's (Codex) conversation. This never changes — it is a hard vendor boundary, not a policy.

**Same-provider (ADR-015, shipped):** when consecutive stages share a provider — by default, Planner and Reviewer are both Codex — the engine resumes the earlier stage's session instead of cold-starting, gated by two safety checks: the adapter must report `supports_resume`, and the prior session's `allow_edits` must match the current stage's (some CLIs fix sandbox/write-access at session creation and reject changing it on resume — verified against `codex exec resume`). Per-project opt-out: `pipeline: {session_chaining: false}`. Live-verified: a real run showed one continuous Codex session id across Planner→Reviewer, with the cached-token ratio rising through the chain (70% → 83%) — each stage's fresh, full-price cost stayed roughly flat instead of re-paying for repo exploration.

**Quota spread by design (ADR-016, refined by ADR-017):** the Designer defaults to Antigravity — a third pool separate from Codex (Planner/Reviewer) and Claude (Coder) — and the Publisher, the shallowest job, defaults to **opencode** (a free client pointed at a free-tier model, ADR-017), with an optional zero-LLM `deterministic` floor that builds the commit message from `git status --porcelain -z` (ADR-018, amended by ADR-034 so new files are seen). These shallow, bounded jobs gain little from chaining and now sit off the paid pools entirely. Same total work; no single subscription absorbs it all.

The seam for post-MVP session persistence exists from day one: adapters record `session_id` in `run.json` when the CLI returns one, and `Capabilities.supports_resume` marks who can use it. Post-MVP, the engine passes the prior `session_id` back (`claude -p --resume <id>`, `codex exec resume`), cutting repeated project context — the largest token win on the roadmap. tmux, when it arrives, is a **TmuxTransport for observability** (watch a live pane); parsing always comes from the headless JSON path, never from scraping panes (see DECISIONS.md ADR-002).

### 3.4 Plugin architecture

Adding a provider must never touch core code (goal G5):

1. **Built-ins** live in `providers/` and self-register with the `ProviderRegistry`.
2. **External plugins** register via the Python entry-point group `ai_orchestrator.providers`; any installed package can contribute an adapter. The registry discovers entry points at startup.
3. Config refers to providers **by name only** — `coder: {provider: claude}`. An unknown name yields an actionable error listing registered providers.

Role prompt templates are equally pluggable: built-in templates in the package, overridable per-project in `.ai/prompts/<role>.md`.

## 4. Configuration System

YAML, merged with clear precedence (highest wins):

```
CLI flags  >  env vars (AI_ORCH_*)  >  ./.ai/config.yaml  >  ~/.config/batonai/config.yaml  >  built-in defaults
```

```yaml
# .ai/config.yaml (project)
pipeline:
  stages: [planner, designer, coder, tester, reviewer, publisher]   # order is normative

roles:
  planner:  { provider: codex }
  designer: { provider: antigravity, enabled: false } # optional stage, off by default
  coder:    { provider: claude }
  reviewer: { provider: codex }

providers:
  claude:      { command: claude, model: null, timeout_s: 900 }
  codex:       { command: codex,  timeout_s: 600 }
  antigravity: { command: agy,    timeout_s: 600 }

context:
  project_profile: .ai/project.md    # written by `batonai init`
```

Validated at load time into typed objects (pydantic): unknown keys warn, invalid values fail fast with the file and key that caused it. `batonai config show` prints the merged result annotated with the source of each value. Changing any provider is a config edit — never a code change (goal G5, principle 6).

## 5. Context Management

Four layers, assembled per stage by the `ContextManager` — the single place where the minimal-context principle is enforced (defense against risk R4):

| Layer | Content | Lifetime | Example |
|---|---|---|---|
| **Global** | Orchestrator conventions: output format rules, artifact expectations | Static | "Write your plan as markdown with numbered steps" |
| **Project** | Tech stack, structure, conventions — from `.ai/project.md` (`batonai init`) — plus the rules the user kept in `.ai/lessons.md` (`batonai learn`, ADR-042) | Per project | "Flutter 3.x app, Riverpod, feature-first layout" · "Validate input at the boundary" |
| **Workspace** (ADR-013) | Deterministic maturity detection: *established* → capped repo map + docs index (README/docs/*.md) + read-first instruction; *greenfield* → propose-structure guidance. Documents are indexed, never inlined | Computed per run | "Project documents (read the relevant ones first): README.md — Habit App…" |
| **Task** | The user request + accumulated stage artifacts *per input contract* | Per run | The request + `plan.md` |
| **Agent** | Role definition and boundaries | Static per role | "You are the Reviewer. Do not rewrite code; report findings." |

**Per-stage input contracts** — each role receives only what its stage consumes:

| Stage | Receives | Does *not* receive |
|---|---|---|
| Planner | request + Project | — |
| Designer | request + Project + plan | — |
| Test writer (ADR-037, `tdd` preset) | plan (+ design) + Project | — |
| Baseline (ADR-037) | nothing — zero-LLM, runs the test command before the Coder | — |
| Coder | plan (+ design) (+ the test writer's `tests.md`) (+ `test_baseline.md`) + Project; explores the repo itself via its own tools | Planner transcript, request restatement |
| Tester | — (zero-LLM, runs the test command after the Coder) | — |
| Reviewer | plan + `tests.md` + coder's change summary + `git diff` of the run + `drift.md` + test baseline and report + `previous_review.md` on a re-review | design detail, full file contents already in the diff |

Two structural token savers: the Coder is the only stage that touches the codebase directly (Claude Code explores with its own tools — the orchestrator never inlines source files into prompts), and downstream stages get **artifacts, not transcripts**.

## 6. Logging & Observability

- **Structured event log** — `logs/orchestrator.jsonl` per run: one JSON line per event (`stage_started`, `provider_invoked`, `stage_failed`, …) with timestamps and durations. Machine-readable for future tooling.
- **Human console** — Rich: live stage progress during the run, summary table at the end.
- **Raw provider output** — stdout/stderr per stage preserved verbatim in `logs/`; when parsing fails, the raw material is always on disk.
- **Prompt audit** — the exact rendered prompt per stage in `prompts/`. Answers "why did the Coder do that?" and makes token spending inspectable.
- Global (cross-run) logging stays out of MVP; the per-run directory is the unit of observability.

## 7. MCP Integration

Two directions, both compatible with this architecture:

1. **Orchestrator as MCP server** — *implemented 2026-12-01 (ADR-047)*: `batonai mcp` serves `baton_review`, `baton_run`, `baton_runs`, `baton_show_run` and `baton_usage` over stdio, with no new dependency. It sits beside the Typer CLI as a second thin entry layer — no core changes; `baton_run` runs a child `batonai` process so pipeline output can never reach the protocol stream.
2. **MCP as context source** — the ContextManager gains MCP-backed context providers (issue trackers, docs) feeding the Project/Task layers. A new context source, not a new architecture.

## 8. Memory System

*First form implemented 2026-12-01 (ADR-042):* `.ai/lessons.md`, a user-curated list of rules kept from reviews (`batonai learn`), read by every stage as part of the Project layer. The broader design below remains future work.

Per-project persistent knowledge in `.ai/memory/`: decisions made in past runs, learned conventions, past review findings. Feeds the **Project** context layer (bounded, curated, summarized — never raw transcripts). Also enables "the Reviewer flagged this pattern before" continuity. Deliberately unimplemented until real usage shows which memories earn their token cost.

## 9. What This Architecture Deliberately Avoids

| Avoided | Because |
|---|---|
| Supervisor/orchestrator agent (CAO's model) | Routing via LLM costs tokens and determinism — the two things this project exists to protect |
| Message bus / event-driven core | Sequential pipeline needs a for-loop, not an event system |
| Server process + DB (FastAPI/SQLite) | Local-first single command; the filesystem is the database, the run directory is the schema |
| tmux pane-scraping as transport | Heuristic completion detection is the flakiest part of CAO; headless JSON is deterministic |
| Streaming stage-to-stage piping | Artifacts on disk are inspectable, resumable, and debuggable; streaming buys nothing in a sequential pipeline. *(Distinct from ADR-030's streaming: that reads one stage's own stdout live for a progress note while still capturing and writing the full output to disk exactly as before — no artifact ever travels stage-to-stage as a stream.)* |
