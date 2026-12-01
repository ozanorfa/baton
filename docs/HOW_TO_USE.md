# How to Use — batonai

*English · [Türkçe](HOW_TO_USE.tr.md)*

A practical, plain-language guide. For the technical design, see [ARCHITECTURE.md](ARCHITECTURE.md) and [DECISIONS.md](DECISIONS.md); for hands-on test commands, see [MANUAL_TESTING.md](MANUAL_TESTING.md).

---

## 1. What is this?

A single command that turns a plain-English request into finished, reviewed code — by routing the work through several AI tools automatically, instead of you copy-pasting between them:

```bash
batonai "Add a dark mode toggle to the settings screen"
```

Behind that one line, four things happen in order: a **Planner** writes an implementation plan, a **Coder** implements it in your actual repository, a **Reviewer** checks the result against the plan, and everything is saved to disk for you to inspect. Each of these is a different AI (Codex, Claude Code) chosen for what it's good at — not one model doing everything.

**This tool never decides anything dynamically.** The order of stages, who does what, is fixed by a config file you can read. No hidden AI "supervisor" makes judgment calls about your workflow.

## 2. Before you start

You need, installed and logged in on your machine:
- `claude` (Claude Code) — the Coder
- `codex` (Codex CLI) — the Planner and the Reviewer

Optional, only if you turn on the matching stage: `agy` (Antigravity CLI, for `--with-designer`), `opencode` (a free client, for `--with-publisher`), `repowise` (for `--health`).

Check everything at once:
```bash
batonai doctor
```
The two required rows must say `✓ healthy`; if one doesn't, fix that provider's login/install before continuing — the orchestrator does not work around a broken provider. Providers whose stages are off are listed as *optional* and never block you.

## 3. Install

```bash
uv tool install git+https://github.com/ozanorfa/baton      # or: pipx install git+https://github.com/ozanorfa/baton
```

(batonai is not on PyPI yet, so install it straight from GitHub as above; once it is published, `uv tool install batonai` will do the same. A specific release: `uv tool install git+https://github.com/ozanorfa/baton@v0.2.0`.)

This installs `batonai` as a command you can run from **any folder**. You need [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/) first — both install Python tools in their own isolated environments, so nothing touches your system Python. Later: `uv tool upgrade batonai` to update, `uv tool uninstall batonai` to remove.

**On Windows:** install Python 3.12+ and `uv` (or `pipx`) the normal way, then the same command works in PowerShell or Windows Terminal — no WSL needed. Your user-level config lives at `%APPDATA%\batonai\config.yaml`. Everything baton itself does is tested on Windows in CI; the provider CLIs are the vendors' own programs, so run `batonai doctor` first and expect Claude Code and Codex (the default pipeline, which send the prompt over stdin) to be the safe choices. The optional Designer (`agy`) and Publisher (`opencode`) pass the prompt as a command-line argument, which on Windows goes through `cmd.exe` quoting — untested there; if a prompt with `%`, `^` or `"` misbehaves, that is why.

Want to work on baton itself?
```bash
git clone https://github.com/ozanorfa/baton && cd baton && uv tool install --editable .   # hacking on it
```

## 4. Your first run

Go to your project and type the command by itself:

```bash
cd your-project              # any real project, ideally a git repo
batonai
```

That's the whole thing. `batonai` on its own opens a short guided session:

```
  baton — AI coding pipeline

  scanning your-project/ …
  ✓ providers  all healthy
  ✓ project    Python (pyproject.toml)
  ✓ git        clean
  ⚠ baton      not set up in this folder yet
  ✓ health     code hotspots found (repowise)
       src/core/engine.py — score 2.4/10, max complexity 26, nesting 4

  Set up baton in this folder? [Y/n]
```

It checks that your AI tools are working, figures out what kind of project this is, offers the one-time setup if it's missing, and only then asks what you want done. You don't need to remember any of the individual commands below — but they all still exist if you prefer typing them (§8).

**What it's telling you:**
- **providers** — your AI CLIs are installed and logged in. If one isn't, the session stops here and says which; nothing is asked or spent.
- **baton** — whether this folder has been set up yet. Answering yes creates `.ai/config.yaml` and `.ai/project.md` for you.
- **health** — the most complex/risky existing files, from a static analysis (no AI, no tokens). Every stage is told about them so it treads carefully there. If you don't have the `repowise` tool installed, this line simply doesn't appear — nothing breaks.

Press Ctrl-C at any question to back out; nothing is created or changed.

**One file worth your time afterward:** open `.ai/project.md` and add a few honest lines about your conventions — "we use Riverpod, not setState," "tests live in test/," anything an AI assistant tends to get wrong. Every stage reads it on every run, so a few good lines here pay off repeatedly.

*(Piping or running in CI? `batonai` with no arguments prints help instead of prompting, so scripts never hang.)*

## 5. What you'll see while it runs

```
run: your request here
planner → designer (off) → coder → reviewer → publisher (off)
  ✓ planner → plan.md in 20s
  ○ designer skipped (disabled)
  ✓ coder → changes.md in 45s
  ✓ reviewer → review.md in 15s
                    run 2026-...
┏━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━┓
┃ stage    ┃ provider ┃ duration ┃ tokens in/out ┃ status ┃
┗━━━━━━━━━━┻━━━━━━━━━━┻━━━━━━━━━━┻━━━━━━━━━━━━━━━┻━━━━━━━━┛
reviewer verdict: APPROVE
run succeeded · artifacts: .ai/runs/<run-id>/artifacts
```

A run typically takes 1–5 minutes and touches real files in your repository — the Coder stage genuinely edits code, the same as if you'd asked it directly.

## 6. What's left behind afterward

- **The actual code changes**, sitting uncommitted in your working tree — review them with `git diff`, same as any change you'd made yourself.
- **`.ai/runs/<run-id>/`** — everything about that run:
  - `artifacts/plan.md`, `changes.md`, `review.md` — what each stage produced, in plain English
  - `artifacts/diff.patch` — exactly what the Coder changed
  - `report.json` — the same summary as the terminal, as data
  - `prompts/` — the *exact* text each AI was given (useful if a result seems off)
  - `logs/` — raw output per stage, for debugging

**No pipeline run ever commits or pushes** — reviewing stays your job. Committing is too, unless you explicitly run `batonai publish --commit`/`--push` yourself (§8.1). See §9.

## 7. Understanding the cost/quota number

After a run you'll see something like:
```
totals: tokens 400,123/8,500 · measured cost $0.85*
* cost = provider-reported API-equivalent value; on subscription plans it consumes plan quota — no per-run charge
```

**If you're on a subscription** (Claude Pro/Max, ChatGPT Plus) — that dollar figure is **not a bill**. It's the API-equivalent value of the work, shown for reference; what actually happens is your plan's included usage quota goes down a bit, the same as any other conversation with that tool. You only pay real money if you're specifically using pay-per-token API keys.

A full run typically "costs" $0.20–1.50 of quota-equivalent — mostly fixed overhead (each AI re-familiarizing itself with your project), which barely grows with how big the actual task is. So this tool is not the right hammer for one-line changes — use `batonai ask` instead (§8) for anything trivial.

### The Publisher runs on a free client — a caveat

The optional Publisher stage (and `batonai ask --role publisher`) is wired to **opencode**, a free command-line client, to keep this shallow "draft a commit message from the diff" work off your paid plans entirely. opencode is a free *client*, but the model still comes from somewhere — you point it at a free tier (an [OpenRouter](https://openrouter.ai) `:free` model, a Google AI Studio free-tier key, or an opencode promo model) via opencode's own `opencode auth`. Two things to know:

- Free tiers are **rate-limited** and typically **may train on the data you send them**. That's fine for a commit message; it's why the Publisher only ever sees the *diff and the plan*, never gets pointed at your whole codebase — and why the code-reading stages (Coder, Reviewer) are never routed here.
- If you'd rather not use a free tier at all, override the Publisher's provider per project (e.g. `roles: {publisher: {provider: codex}}` in `.ai/config.yaml`).

## 8. Everyday commands

| Command | What it does |
|---|---|
| `batonai` | **The guided way in** (§4): scans the project, offers the setup it finds missing, asks what you want, runs it. Everything below, without having to know it |
| `batonai "<request>"` | Run the full pipeline |
| `batonai --with-designer "<request>"` | Also run the Designer stage (UI/UX planning) for this one run |
| `batonai --with-tester "<request>"` | Also run your project's tests after the Coder (zero tokens) and hand the result to the Reviewer — set the command with `providers: {testrunner: {command: "..."}}`, or let it auto-detect |
| `batonai --with-publisher "<request>"` | Also draft a commit message + PR description (never runs git itself — see §9) |
| `batonai --health "<request>"` | Tell every stage which existing files are code-health hotspots (complexity/nesting), so they tread carefully there. Needs the `repowise` tool installed; adds ~4s and a temporary index — off by default (ADR-025) |
| `batonai ask --role coder "<question>"` | One cheap, one-shot call to a single AI — no pipeline, no artifacts. Good for small questions or tiny edits |
| `batonai health` | Show which files baton considers code-health hotspots (the same text every stage receives). Free, no run needed — needs `repowise` installed |
| `batonai doctor` | Check that your providers are installed and logged in. Providers of stages that are off show as *optional* and don't count as failures |
| `batonai init` | Set up `.ai/` in a project (safe to run again; never overwrites your edits). Asks which model each provider should use — press Enter to keep whatever your CLIs already do; `--no-models` skips the question (ADR-031) |
| `batonai setup` | Change which AI does which job (Coder on Claude, Planner on Codex…) and which model each one runs. Ask any time; Enter keeps what you have (ADR-032) |
| `batonai config show` | See the full effective configuration and where every value came from |
| `batonai runs list` | See every past run in this project: status, cost, verdict |
| `batonai runs show <run-id>` | See one run's detail |
| `batonai runs export [ids…]` | One Markdown row per run (`--format json` for data): time, tokens, cost, verdict, reviewer findings by severity, files and lines changed — for [EVALUATION.md](EVALUATION.md) |
| `batonai resume <run-id>` | Continue a failed run from where it stopped — earlier successful stages are never redone or repaid |
| `batonai revise "<correction>"` | Iterate on the **last** run without starting over — the Coder picks up its own session and applies your correction, then the Reviewer re-checks (see §8.1) |
| `batonai review` | Send your current uncommitted changes to the Reviewer for a second opinion — no pipeline, changes nothing. `-m "focus on X"` to steer it |
| `batonai publish` | Show a drafted commit message (no git). Add `--commit` to commit, `--push` to commit + push — the only command that touches git, and only when you ask (see §8.1) |
| `batonai --preset quick "<request>"` | Run a named pipeline shape: `quick` skips planning (code → review), `tdd` writes failing tests first. `batonai presets` lists them (§8.2) |
| `batonai --pause-after planner "<request>"` | Stop after the plan so you can read or edit it, then continue (§8.2) |
| `batonai guard install` | Make the Reviewer a Claude Code hook: every turn you finish in Claude Code gets a second model's review (§8.3) |
| `batonai eval run "<request>"` | Does the pipeline beat a single session *on your code*? Runs both on the same commit and lets you judge blind (§8.4) |
| `batonai runs judge` | Mark each finding of the last review as real or not — the number that tells you whether the Reviewer earns its cost |
| `batonai learn` | Keep a rule from a review ("validate input at the boundary"); every stage reads it from then on |
| `batonai usage` | How much each quota pool (Claude, Codex, …) has spent in the last 5 h / 24 h / 7 days, across projects |
| `batonai runs show <id> --html` | One run as a single HTML page — plan, diff, review, tests, costs — to share or attach |
| `batonai mcp` | Serve baton as MCP tools so Claude Code or Codex can call it (§8.5) |

## 8.1 The "correct it, then ship it" flow

The pipeline runs once and stops — but you rarely get everything right on the first pass. Two commands close that loop so you can work conversationally:

```bash
batonai "add a settings screen"          # 1. run it
git diff                            # 2. review what the Coder did
batonai revise "make the header sticky"  # 3. not quite right? correct it — same run, no restart
                                    #    (the Coder remembers its own work; --from planner re-plans)
batonai publish --push                   # 4. happy? commit everything and push (asks you to confirm first)
```

`batonai revise` continues the **last** run: it reuses the plan and re-runs from the Coder, which resumes its own session and treats your correction as the next turn — then the Reviewer looks again. Repeat as many times as you like. When you're satisfied, `batonai publish` drafts the commit message and — only with `--commit`/`--push`, and only after you confirm — actually commits (`git add -A`) and pushes.

**Want that first correction to happen automatically?** Add `--fix-loop` to the run: if the Reviewer's verdict comes back `NEEDS WORK` (a blocking problem), the tool runs **one** automatic fix pass — the same "re-run the Coder with the findings" that `batonai revise` does by hand — then stops. It's off by default (that extra pass costs quota); turn it on per run with `batonai --fix-loop "..."`, or per project with `pipeline: {fix_loop: true}` in `.ai/config.yaml`.

## 8.2 Shaping a run: presets, pauses, tests before and after

- **Presets** pick the stages for one run. `batonai --preset quick "rename the flag"` skips the Planner — code, then review — for changes too small to plan. `batonai --preset tdd "add a password strength meter"` runs test-first: a *test writer* (Codex) turns the plan's acceptance criteria into failing tests, your project's tests run to prove they fail, the Coder (Claude) makes them pass without weakening them, the tests run again, and the Reviewer checks it all. Add your own under `pipeline.presets` in `.ai/config.yaml`; `batonai presets` shows what you have.
- **Pause after the plan.** `batonai --pause-after planner "<request>"` stops once the plan is written. In a terminal it asks right away — `e` opens the plan in your editor (`$EDITOR`), `c` continues, `s` stops; otherwise run `batonai resume <run-id>` when you're ready. Whatever the plan file says at that point is the plan the Coder gets.
- **Tests before and after.** With `--with-tester`, your tests now run twice: once *before* the Coder (the baseline) and once after. The Reviewer compares the two reports, so a failure that was already there is not blamed on the change — while a suite that is red afterwards is always reported as a blocking finding, even when your own request caused it. The summary says what happened: `tests: ✗ failing before → ✓ passing after`.
- **Plan vs. what changed.** After the Coder, the Reviewer gets a short `drift.md`: files the plan named that were never touched, and files that changed without being in the plan. A pointer, not a verdict.
- **Disagreeing is allowed.** Findings are numbered (`F1 · blocker · …`). On a fix pass the Coder may *dispute* a finding by its ID instead of blindly complying, and the re-review rules on each one: fixed, still open, dispute accepted, dispute rejected.
- **When a quota runs out.** Add `fallback: [codex]` to a role (`roles: {coder: {provider: claude, fallback: [codex]}}`): if Claude reports a usage limit mid-run, that stage moves to Codex instead of failing the run. Only quota/rate-limit errors trigger it.
- **Resume remembers.** `batonai resume` and `batonai revise` rebuild the run exactly as it was started — its preset and optional stages — no flags to retype.

## 8.3 The guard: a second opinion on every Claude Code turn

If you mostly work in Claude Code directly, you don't need the pipeline to get baton's strongest feature — a *different* model reviewing what was just written:

```bash
cd your-project
batonai guard install        # adds a Stop hook to .claude/settings.local.json (personal)
claude                       # work as usual
```

The first time Claude Code opens the folder with the hook in place it may ask whether you trust the folder, warning that it *configures hooks that can run commands* — that hook is the guard. The highlighted default there is **No, exit**; choose **Yes, I trust this folder**. While the review runs, Claude Code shows *running Stop hook*; the verdict appears as a line starting `Stop says: baton guard: …`.

Each time Claude finishes a turn with uncommitted changes, the guard sends the diff to your Reviewer (Codex by default). If the verdict is **NEEDS WORK**, Claude receives the findings and keeps going — told to fix them, or to say clearly why a finding is wrong. Anything else lets Claude stop, with a one-line note. It sends Claude back at most `guard.max_rounds` times per request (default 1), never reviews the same diff twice, and if anything on baton's side fails it simply lets the session stop. `batonai guard status` shows what it last said; reviews are kept in `.ai/guard/reviews/`. `--shared` installs it for the whole team (`.claude/settings.json`); `batonai guard uninstall` removes it.

## 8.4 Measuring it on your own code

The whole idea — two models in a pipeline beat one model alone — is a claim. `batonai eval` lets you test it on your project in one command:

```bash
batonai eval run --setup "npm ci" "add a dark-mode toggle that persists"
```

It clones your last commit twice (your working tree is never touched), gives the request to a **single** Claude session in one clone and to the **baton** pipeline in the other, runs your tests in both, then shows you the two diffs as **X** and **Y** — you judge which you'd commit without knowing which is which. `--review-single` also asks the Reviewer about the single session's diff: would a second model have caught something it shipped? `batonai eval list` prints the results table for [EVALUATION.md](EVALUATION.md). After an ordinary run, `batonai runs judge` records which of the Reviewer's findings were real — and `batonai learn` keeps the ones worth remembering as project rules.

## 8.5 Calling baton from Claude Code or Codex (MCP)

```bash
claude mcp add baton -- batonai mcp
```

Then, inside Claude Code: *"use baton_review to get a second opinion on my changes"*, or *"run baton_run with the quick preset on …"*. Tools: `baton_review`, `baton_run`, `baton_runs`, `baton_show_run`, `baton_usage`. Any MCP client that can start a stdio server works the same way (`command: batonai`, `args: ["mcp"]`).

## 9. What this tool will never do (read this once)

- **No pipeline stage ever runs git.** The pipeline never commits, pushes, or touches GitHub on its own — not by default, not with any flag. Even the optional Publisher stage only *writes a text draft*. The **one** way git gets run is when **you** type `batonai publish --commit`/`--push` yourself — a separate, explicit command that shows you exactly what it will commit and asks you to confirm first (§8.1). Nothing reaches your history without you asking for it, each time.
- **The Coder stage edits your files without asking permission each time** (that's the whole point — otherwise you'd have to approve every change by hand). The safety net: start from a clean `git status` (the tool warns you if you don't), review the diff before committing, and let the Reviewer stage's findings guide you.
- If that trust level doesn't fit a particular project, use `batonai ask` instead — it only answers, it never edits anything.

## 10. Making it fit your project

Everything below goes in that project's own `.ai/config.yaml` — never requires touching this tool's code.

**Turn on the optional stages permanently** (instead of typing the flag every time):
```yaml
roles:
  designer: {enabled: true}
  publisher: {enabled: true}
```

**Use a smaller/cheaper Claude model** (for lower-stakes projects):
```yaml
providers:
  claude: {model: haiku}
```

**Skip stages you don't want** (e.g. no review step):
```yaml
pipeline:
  stages: [planner, coder]
```

**Change which AI does a job** — every role's provider is independent:
```yaml
roles:
  coder: {provider: codex}     # e.g. if you'd rather not use Claude for this project
```

**Let the Coder run your tests to check its own work** (off by default):
```yaml
providers:
  claude: {allow_commands: true}
```
Headless Claude Code refuses every shell command unless told otherwise, so without this the Coder can edit files but cannot run anything — it will say so under *How to verify* in its summary. Turning it on grants shell access **except** git history/remote commands (`git commit/push/reset/checkout/…`, `gh`), which stay blocked by an explicit deny list — see §9. Codex's sandbox already allows commands (and blocks the network), so for a Codex coder this setting changes nothing.

## 11. When something fails

The run stops at the failed stage — nothing after it runs, nothing already done is lost. You'll see the cause and a suggested next step:
```
next steps: batonai resume <run-id> · batonai doctor
```
Run `batonai resume <run-id>` and it picks up exactly where it stopped, re-using everything that already succeeded — you never pay twice for the same work.

**Pressing Ctrl-C during a run** stops the current stage, prints the same summary (the interrupted stage is marked ✗ with a resume hint) and exits with code 130. Files the Coder already wrote stay in your working tree — check `git status`.

**A run shown as "unfinished"** in `batonai runs list` means baton was killed outright (or another baton is mid-run in this project right now). It is not a success; `batonai resume <run-id>` continues it.

**On `revise`, "no workspace changes were detected"** means the Coder's *second* pass changed nothing compared to the tree as it was right before that pass — your earlier changes are untouched. Either the correction was already satisfied (the Coder should then have said `CHANGE_STATUS: no_changes_needed`) or it hit a permission block; the artifact and raw logs tell which.

## 12. Getting good results

- Fill in `.ai/project.md` honestly — it's the single highest-leverage file for both quality and cost.
- Start every run from a clean `git status`.
- For small tasks, use `batonai ask`, not the full pipeline.
- Read `review.md` — it sometimes catches real bugs the Coder itself missed (that's the whole point of using two different models).
- If a run's plan or code looks confused, check `.ai/runs/<id>/prompts/` to see exactly what that stage was told — usually explains why.
