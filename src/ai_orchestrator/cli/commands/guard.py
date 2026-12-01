"""`batonai guard` — the Reviewer as a Claude Code Stop hook (ADR-046).

The pipeline hands work from model to model. The guard turns that around:
you work in Claude Code as you always do, and each time Claude finishes a
turn, a different model (the configured Reviewer — Codex by default) reviews
the uncommitted diff. A NEEDS WORK verdict sends Claude back to work with the
findings; anything else lets the session stop, with a one-line note.

Bounded by design: at most `guard.max_rounds` (default 1) automatic returns
per request, an unchanged diff is never reviewed twice, and every failure of
baton itself lets the session stop — the guard may cost a review, it may
never trap a session.
"""

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer

from ai_orchestrator.cli import render
from ai_orchestrator.cli.commands.review import ReviewError, perform_review
from ai_orchestrator.config.loader import ConfigError, load_config
from ai_orchestrator.core.reporter import VERDICT_PATTERN
from ai_orchestrator.core.workspace import snapshot_changes
from ai_orchestrator.transport.headless import ACTIVE_ENV

guard_app = typer.Typer(
    help="Review every Claude Code turn with a second model (a Stop hook).",
    no_args_is_help=True,
)

HOOK_MARKER = "guard hook"  # how baton recognises its own entry in a settings file
HOOK_TIMEOUT_S = 900  # a review takes minutes; Claude Code's default hook timeout is 60 s
GUARD_DIR = Path(".ai") / "guard"

REVIEW_FOCUS = (
    "Review the uncommitted changes an AI coding assistant just made in an "
    "interactive session. There is no written plan: judge the diff on its own "
    "merits — correctness, safety, and the project's conventions."
)
BLOCK_REASON = (
    "baton guard — a second model ({provider}) reviewed your uncommitted changes and "
    "returned NEEDS WORK. Address each blocking finding below. If you are convinced a "
    "finding is wrong, say so explicitly — the finding ID and your reason — instead of "
    "changing the code. Then finish your turn.\n\n{review}"
)


def _settings_file(project_dir: Path, shared: bool) -> Path:
    name = "settings.json" if shared else "settings.local.json"
    return project_dir / ".claude" / name


def _shown(path: Path, project_dir: Path) -> str:
    """Project-relative, so the line fits a terminal instead of wrapping mid-path."""
    try:
        return path.relative_to(project_dir).as_posix()
    except ValueError:
        return str(path)


def _read_settings(path: Path) -> dict:
    """The settings file as a dict. A file baton cannot parse is never
    overwritten: the user's other settings live there too."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as exc:
        render.render_error(f"{path} is not valid JSON — fix it first ({exc})")
        raise typer.Exit(code=2) from exc
    if not isinstance(data, dict):
        render.render_error(f"{path}: top level must be a JSON object")
        raise typer.Exit(code=2)
    return data


def _is_ours(hook: dict) -> bool:
    return isinstance(hook, dict) and HOOK_MARKER in str(hook.get("command", ""))


def _installed(settings: dict) -> bool:
    for group in settings.get("hooks", {}).get("Stop", []) or []:
        if any(_is_ours(h) for h in (group or {}).get("hooks", []) or []):
            return True
    return False


def _hook_command() -> str:
    """`batonai guard hook` when baton is on PATH (the portable form a team can
    commit); otherwise this interpreter, so a dev checkout still works."""
    if shutil.which("batonai"):
        return "batonai guard hook"
    if os.name == "nt":
        # shlex.quote's single quotes mean nothing to cmd.exe or PowerShell;
        # double quotes around a forward-slash path work in all three shells.
        return f'"{Path(sys.executable).as_posix()}" -m ai_orchestrator guard hook'
    return f"{shlex.quote(sys.executable)} -m ai_orchestrator guard hook"


def _ensure_guard_dir(project_dir: Path) -> Path:
    """`.ai/guard/` ignores itself, so its state never shows in `git status`
    — whatever the project's own .gitignore says (ADR-027)."""
    guard_dir = project_dir / GUARD_DIR
    (guard_dir / "reviews").mkdir(parents=True, exist_ok=True)
    ignore = guard_dir / ".gitignore"
    if not ignore.is_file():
        ignore.write_text("# baton guard state — local only\n*\n", encoding="utf-8")
    return guard_dir


@guard_app.command("install")
def install(
    shared: bool = typer.Option(
        False, "--shared",
        help="Write .claude/settings.json (committed, for the whole team) instead of your "
        "personal .claude/settings.local.json.",
    ),
) -> None:
    """Add the guard to this project's Claude Code settings."""
    project_dir = Path.cwd()
    path = _settings_file(project_dir, shared)
    settings = _read_settings(path)
    if _installed(settings):
        render.console.print(f"the guard is already installed in {_shown(path, project_dir)}")
        return
    hooks = settings.setdefault("hooks", {})
    stop = hooks.setdefault("Stop", [])
    stop.append({"hooks": [{"type": "command", "command": _hook_command(),
                            "timeout": HOOK_TIMEOUT_S}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n")
    _ensure_guard_dir(project_dir)
    render.console.print(f"[green]guard installed[/green] → {_shown(path, project_dir)}")
    render.console.print(
        "From the next Claude Code session in this project, each finished turn with "
        "uncommitted changes is reviewed by your configured Reviewer. On NEEDS WORK, Claude "
        "gets the findings and keeps going (at most guard.max_rounds times per request)."
    )
    render.console.print(
        "[yellow]Note:[/yellow] the first time Claude Code opens this folder with the hook in "
        "place, it may ask whether you trust the folder and warn that it configures hooks — "
        "that hook is the guard. The highlighted default there is [bold]No, exit[/bold]; "
        "choose [bold]Yes, I trust this folder[/bold]."
    )
    render.console.print("[dim]remove with: batonai guard uninstall[/dim]")


@guard_app.command("uninstall")
def uninstall() -> None:
    """Remove the guard from both Claude Code settings files of this project."""
    project_dir = Path.cwd()
    removed = []
    for shared in (False, True):
        path = _settings_file(project_dir, shared)
        settings = _read_settings(path)
        if not _installed(settings):
            continue
        groups = []
        for group in settings["hooks"]["Stop"]:
            kept = [h for h in (group or {}).get("hooks", []) if not _is_ours(h)]
            if kept:
                groups.append({**group, "hooks": kept})
        if groups:
            settings["hooks"]["Stop"] = groups
        else:
            del settings["hooks"]["Stop"]
            if not settings["hooks"]:
                del settings["hooks"]
        path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8", newline="\n")
        removed.append(_shown(path, project_dir))
    if removed:
        render.console.print("[green]guard removed[/green] from " + ", ".join(removed))
    else:
        render.console.print("the guard is not installed in this project.")


@guard_app.command("status")
def status() -> None:
    """Where the guard is installed, and what it last said."""
    project_dir = Path.cwd()
    where = [
        _shown(_settings_file(project_dir, shared), project_dir) for shared in (False, True)
        if _installed(_read_settings(_settings_file(project_dir, shared)))
    ]
    render.console.print(
        "installed: " + (", ".join(where) if where else "no — `batonai guard install`")
    )
    try:
        rounds = load_config(project_dir).config.guard.max_rounds
        render.console.print(f"max rounds per request: {rounds}")
    except ConfigError:
        pass
    state = _load_state(project_dir)
    if state.get("last_review"):
        render.console.print(
            f"last review: {state.get('last_verdict') or 'no verdict'} · {state['last_review']}"
        )


# -- the hook itself ---------------------------------------------------------------


def _load_state(project_dir: Path) -> dict:
    path = project_dir / GUARD_DIR / "state.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(project_dir: Path, state: dict) -> None:
    guard_dir = _ensure_guard_dir(project_dir)
    (guard_dir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")


def _project_root(event: dict) -> Path:
    """Where the session works: Claude Code's project dir when it says so,
    else the event's cwd. `decide` then lifts it to the repository root."""
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or Path.cwd())


def _repo_root(base: Path) -> Path:
    """The repository the session works in — not the shell's current directory,
    which follows Claude's `cd`s. Config, the round count and the reviewed diff
    must all belong to the project, or a turn spent in a subdirectory would
    get a fresh round budget and a partial diff."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=base, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10, shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return base
    top = proc.stdout.strip()
    return Path(top) if proc.returncode == 0 and top else base


def _emit(payload: dict | None) -> None:
    """Claude Code reads the hook's stdout as JSON; nothing at all means 'allow'."""
    if payload:
        sys.stdout.write(json.dumps(payload) + "\n")


def decide(project_dir: Path, event: dict) -> dict | None:
    """The hook's whole decision, as data — `None` lets the session stop silently,
    `{"decision": "block", ...}` sends Claude back to work, `{"systemMessage": ...}`
    lets it stop with a note. Never raises for baton's own problems."""
    if os.environ.get(ACTIVE_ENV):
        return None  # a provider baton itself launched (a pipeline stage) — not a user session
    project_dir = _repo_root(project_dir)
    snapshot = snapshot_changes(project_dir)
    if snapshot is None or not snapshot.changed:
        return None  # not a git repo, or nothing to review

    try:
        max_rounds = load_config(project_dir).config.guard.max_rounds
    except ConfigError as exc:
        return {"systemMessage": f"baton guard: config error, not reviewing — {exc}"}

    state = _load_state(project_dir)
    session = str(event.get("session_id") or "default")
    rounds: dict = state.setdefault("rounds", {})
    if not event.get("stop_hook_active"):
        rounds.pop(session, None)
        rounds[session] = 0  # a fresh stop after the user's own turn
        for old in list(rounds)[:-50]:
            del rounds[old]  # keep the state file small
    if rounds.get(session, 0) >= max_rounds:
        _save_state(project_dir, state)
        return {
            "systemMessage": f"baton guard: {max_rounds} automatic round(s) used for this "
            f"request — stopping here. Last review: {state.get('last_review', '—')}"
        }

    digest = hashlib.sha256(snapshot.patch.encode("utf-8")).hexdigest()
    if digest == state.get("last_patch"):
        return None  # this exact diff was already reviewed

    try:
        # The reviewer must finish inside the hook's own timeout, or Claude Code
        # kills the hook and the reviewer's process tree is orphaned.
        outcome = perform_review(
            project_dir, REVIEW_FOCUS, kind="guard", patch=snapshot.patch,
            timeout_cap=HOOK_TIMEOUT_S - 60,
        )
    except ReviewError as exc:
        return {"systemMessage": f"baton guard: could not review — {exc}"}
    result = outcome.result
    if not result.success:
        return {
            "systemMessage": f"baton guard: the reviewer ({outcome.provider}) failed — "
            f"{result.error or 'unknown error'}; not blocking."
        }

    guard_dir = _ensure_guard_dir(project_dir)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
    review_path = guard_dir / "reviews" / f"{stamp}.md"
    review_path.write_text(result.text, encoding="utf-8")
    match = VERDICT_PATTERN.search(result.text)
    verdict = match.group(1).upper() if match else None
    # Relative to the project: Claude Code shows this line in the session, and an
    # absolute temp-dir path wraps across three lines of the TUI.
    shown_path = review_path.relative_to(project_dir).as_posix()
    state.update(last_patch=digest, last_review=shown_path, last_verdict=verdict)

    if verdict == "NEEDS WORK":
        rounds[session] = rounds.get(session, 0) + 1
        _save_state(project_dir, state)
        return {
            "decision": "block",
            "reason": BLOCK_REASON.format(provider=outcome.provider, review=result.text),
        }
    _save_state(project_dir, state)
    return {
        "systemMessage": f"baton guard: {outcome.provider} reviewed the diff — "
        f"{verdict or 'no verdict line'}. Review: {shown_path}"
    }


@guard_app.command("hook", hidden=True)
def hook() -> None:
    """Entry point Claude Code calls on Stop (reads the event JSON on stdin)."""
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        event = json.loads(raw) if raw.strip() else {}
    except ValueError:
        event = {}
    project_dir = _project_root(event)
    # Claude Code parses this process's stdout as the decision. Anything else
    # baton might print while deciding (a config warning, say) goes to stderr,
    # or a stray line would turn a "block" into unparseable text.
    protocol_out, sys.stdout = sys.stdout, sys.stderr
    try:
        decision = decide(project_dir, event)
    except Exception as exc:  # noqa: BLE001 — the guard must never trap a session
        decision = {"systemMessage": f"baton guard: internal error, not blocking — {exc}"}
    finally:
        sys.stdout = protocol_out
    _emit(decision)
