# Changelog

All notable changes to `batonai` are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). The *why* behind each change lives
in [docs/DECISIONS.md](docs/DECISIONS.md) (ADRs) and the session-by-session
history in [docs/WORKLOG.md](docs/WORKLOG.md).

## [Unreleased]

## [0.3.1] — 2026-12-08

The PyPI project page catches up with the repository: it installs from PyPI,
and its images and links work. No code changes.

### Changed
- **batonai is on PyPI** (from 0.3.0): `uv tool install batonai` or
  `pipx install batonai`. README and both guides install from PyPI again.
- The release workflow can be re-run for a tag at any point: it updates an
  existing GitHub release instead of failing, and skips files PyPI already has
  instead of stopping on "File already exists".
- PyPI classifiers and keywords describe what batonai is — code generation and
  code review, not a build tool.

### Fixed
- On PyPI, the README's logo and demo image did not load and its 25 links led
  nowhere: PyPI renders the README without the repository's files. They now
  point at GitHub, and a test keeps relative links out of the README.

## [0.3.0] — 2026-12-01

The reviewer where you already work (`guard`), a way to test the project's own
premise on your code (`eval`), baton as an MCP server, test-first runs, and a
findings ledger — plus every bug found by two independent reviews, a full read
of the branch, and live runs of each feature with the real CLIs (ADR-037 –
ADR-047).

### Added
- **`batonai guard`** — the Reviewer as a Claude Code Stop hook: work in Claude
  Code as usual; when a turn ends with uncommitted changes, a second model
  reviews the diff, and a NEEDS WORK verdict sends the findings back to Claude.
  Bounded (`guard.max_rounds`, default 1), never reviews the same diff twice,
  never traps a session (ADR-046).
- **`batonai eval run "<request>"`** — the evaluation protocol as one command:
  a single session and the pipeline on the same commit in throwaway clones,
  tests run in both, diffs judged blind; `eval judge`, `eval list` (ADR-045).
- **`batonai mcp`** — baton as a zero-dependency MCP server: `baton_review`,
  `baton_run`, `baton_runs`, `baton_show_run`, `baton_usage` (ADR-047).
- **Tests before and after the Coder** — a zero-LLM `baseline` stage runs the
  project's tests before the Coder whenever the Tester runs, so pre-existing
  failures are never blamed on the change; the summary shows
  `✗ failing before → ✓ passing after` (ADR-037).
- **Test-first mode** — `--preset tdd`: a `test_writer` (Codex by default)
  writes the failing tests, the Coder (Claude) makes them pass (ADR-037).
- **Presets** — `batonai run --preset quick|tdd`, `batonai presets`, your own
  under `pipeline.presets` (ADR-040).
- **Pause after a stage** — `batonai run --pause-after planner`: read or edit
  the plan, then continue (in a terminal it asks right away) (ADR-039).
- **Plan ↔ diff drift** — after the Coder, `drift.md` tells the Reviewer which
  planned files were not touched and which changed files were not planned
  (ADR-038).
- **Findings as data** — reviews number findings `F1 · blocker · …`; a
  re-review marks each earlier one fixed / still open / dispute accepted /
  rejected; the Coder may dispute a finding by ID; `batonai runs judge` records
  which findings were real, and `runs export` reports it (ADR-041).
- **Project lessons** — `batonai learn` keeps a rule (typed, or from findings
  you judged real) in `.ai/lessons.md`; every stage reads it (ADR-042).
- **Quota fallback** — `roles.<role>.fallback: [codex]` retries a stage on
  another provider when, and only when, its own runs out of quota (ADR-043).
- **`batonai usage`** — tokens and API-equivalent cost per provider over the
  last 5 h / 24 h / 7 days, across projects, from a local usage ledger
  (ADR-044).
- **`batonai runs show <id> --html`** — one self-contained HTML page per run
  (plan, diff, review, tests, costs) to attach or share.
- `batonai runs export`: one Markdown or JSON row per run with wall time, tokens,
  cost, verdict, reviewer findings by severity and diff size — the measurement
  side of the evaluation protocol in `docs/EVALUATION.md` (ADR-036); now also
  real-findings and tests-before/after columns.
- `python -m ai_orchestrator` runs the CLI when `batonai` is not on PATH.

### Changed
- `resume` and `revise` rebuild the pipeline the run was started with (its
  preset and optional stages) — no flags to retype; a run started with
  `--fix-loop` keeps its one fix pass across a pause or a failure, and never
  gets a second (ADR-039).
- baton reads stdin as UTF-8 on every platform (the guard hook and the MCP
  server receive JSON there; Windows used the ANSI code page).
- Session chains are kept per provider *and* access level, so a provider used
  both read-only and with edits in one pipeline keeps both chains (ADR-015).
- The default stage list gains `baseline` (off unless the Tester is on). A run
  started on 0.2 with the default list cannot be resumed after upgrading;
  start it again.
- `batonai doctor` labels roles that will not run as `(off)` using the same
  rule as routing, and lists fallback providers.
- `main` now requires a pull request explicitly (branch protection), in
  addition to the three green CI checks.

### Fixed
- Findings counts in `runs export` and `eval` are the findings a run's reviews
  *raised* (including ones a fix pass fixed), so "real" is always measured
  against them; what is still open is the verdict's job.
- A revise that undoes earlier edits (leaving the tree clean) is no longer
  failed as "no workspace changes", and the earlier pass's diff is no longer
  shown to the Reviewer (both predate 0.3).
- Text that looks like Rich markup (`[/]`) in a request, an error message, a
  lesson or a preset description no longer crashes or vanishes — `runs list`
  crashed on such a request (predates 0.3).
- **SIGTERM / SIGHUP** (`timeout`, a cancelled CI job, an IDE's stop button, a
  closed terminal) now take the same path as Ctrl-C: the provider process tree
  is killed and the stage is recorded as failed. Before, baton died on the spot
  while the provider CLIs kept running and the run stayed "running".
- Windows: opening a file (`--pause-after` → edit, `runs show --open`) used
  `start`, which is not a program — it silently did nothing; `$EDITOR`,
  `eval run --setup` and the guard's fallback hook command now resolve and
  quote commands the Windows way; files meant to be committed
  (`.ai/lessons.md`, `.claude/settings*.json`) are written with LF endings;
  eval clones no longer hard-link the user's git objects.
- `resume` runs a run's unused fix pass even when it restarts *after* the
  reviewer; `revise` refuses a paused run (use `resume`); re-reviews written as
  `- **Previous findings**` or saying "not fixed" are read correctly;
  `runs judge` offers every finding a run raised, including ones its fix pass
  fixed, and keeps earlier judgements; request text that looks like Rich markup
  no longer crashes `resume`, `revise`, `runs show` or `eval`; eval's pipeline
  calls count toward `usage --here`.
- Found in live runs: a red test suite after the change is now always a
  blocking review finding, even when the request caused it, and the summary no
  longer claims two failing runs failed "the same way" (a test-first run's
  regression read as "already failing before the change").
- The "working tree is not clean" warning ignores baton's own `.ai/` and
  generated files such as `__pycache__/`, exactly as the reviewed diff does —
  it fired on every run after an uncommitted `batonai init`.
- A stage that fell back to another provider says so in `runs show` and the
  HTML report (`fallback from claude`); run and eval cost totals name the
  providers that report tokens but no cost (`$0.35 + codex`).
- `batonai usage` no longer lists the zero-token test runner as a quota pool;
  guard messages use project-relative paths.
- The run header now shows which provider runs each stage
  (`planner[codex] → coder[claude] …`): Rich had been reading `[codex]` as a
  style tag and dropping it since 0.1.

## [0.2.0] — 2026-10-21

### Added
- **Windows support** (ADR-035): portable process-tree control (`taskkill` on
  Windows, `killpg` on POSIX), npm `.cmd` shims found via `PATHEXT`, untracked
  file diffs generated in Python instead of via `/dev/null`, explicit UTF-8 for
  every file and subprocess, `%APPDATA%\batonai\config.yaml` for the user
  config, and the full test suite running on `windows-latest` in CI.

### Changed
- `batonai doctor` distinguishes **required** providers (bound to an enabled
  stage) from **optional** ones; optional providers that are missing are shown
  as `○ optional` and no longer fail the command (docs pass, 2026-10-21).
- `main` is protected: changes land by pull request with green CI on Ubuntu,
  macOS and Windows.

## [0.1.0] — 2026-10-21

First public release. Everything below was built between 2026-07-11 and
2026-10-21; see the ADR numbers for the reasoning.

### Added
- Deterministic pipeline over AI coding CLIs: Planner → Designer (optional) →
  Coder → Tester (optional, zero-LLM) → Reviewer → Publisher (optional),
  routed purely from YAML config — no supervisor model (ADR-004).
- Provider adapters for Claude Code, Codex CLI, Antigravity CLI, opencode, a
  zero-LLM `deterministic` commit-message floor and a zero-LLM `testrunner`
  (ADR-003, ADR-012, ADR-017, ADR-018, ADR-024). Third-party adapters plug in
  via the `ai_orchestrator.providers` entry-point group (ADR-009).
- Every run persisted under `.ai/runs/<run-id>/` with prompts, artifacts, raw
  logs and a JSONL event stream; `batonai resume` continues a failed run from
  the failed stage (ADR-005).
- `batonai revise` continues the last run with a correction, the Coder
  resuming its own session (ADR-019); `batonai review` sends the working-tree
  diff to the Reviewer (ADR-022); `batonai publish --commit/--push` is the one
  user-invoked git step (ADR-020). No pipeline stage ever runs git (ADR-014).
- Same-provider session chaining (ADR-015), per-stage context contracts and a
  four-layer prompt system (ADR-006, ADR-013), opt-in repowise code-health
  hotspots (ADR-025, ADR-028), live progress notes from the provider's own
  event stream (ADR-030).
- Interactive front door: bare `batonai` scans the workspace, offers the
  missing setup and asks what you want (ADR-026). `batonai init` and
  `batonai setup` choose providers and models per project (ADR-031, ADR-032).
- Hardening pass (ADR-034): no silent states — crashes recorded instead of
  leaving a run "running", change detection against a pre-stage baseline,
  provider process trees killed on timeout/Ctrl-C, untracked files with
  spaces captured, stale commit drafts not reused, and an opt-in
  `allow_commands` so the Coder can run tests with git history/remotes
  mechanically blocked.

### Notes
- macOS is the tested platform; Linux is expected to work but is unverified.
- Requires the provider CLIs (`claude`, `codex`, optionally `agy`,
  `opencode`) to be installed and authenticated separately.

[Unreleased]: https://github.com/ozanorfa/baton/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/ozanorfa/baton/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/ozanorfa/baton/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/ozanorfa/baton/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/ozanorfa/baton/releases/tag/v0.1.0
