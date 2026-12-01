"""`batonai eval` records: one request, two arms, a blind verdict (ADR-045).

The protocol in docs/EVALUATION.md, made cheap enough to actually run: the
same request on the same commit, once as a single coding-agent session and
once through the pipeline, each in its own throwaway clone so neither sees the
other's edits and the user's working tree is never touched. The user then
judges the two diffs without knowing which is which. This module holds the
record and the pure helpers; the orchestration lives in cli/commands/eval_cmd.py.
"""

import json
import secrets
import shutil
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

EVALS_SUBDIR = Path(".ai") / "evals"
RECORD_FILE = "eval.json"
ARMS = ("single", "baton")
VERDICTS = ("yes", "edits", "no")  # "would you commit it as-is?"
PREFERENCES = ("X", "Y", "both", "neither")


@dataclass
class ArmResult:
    arm: str  # "single" | "baton"
    ok: bool = False
    error: str | None = None
    provider: str | None = None  # single: the coding agent used
    wall_s: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    cost_unreported: list[str] = field(default_factory=list)  # providers with no $ reported
    files: int | None = None
    added: int | None = None
    removed: int | None = None
    tests: str | None = None  # PASSED / FAILED / None (no test command)
    run_id: str | None = None  # baton: the pipeline run (copied under baton-run/)
    verdict: str | None = None  # baton: its own reviewer; single: --review-single
    findings: dict | None = None
    commit_as_is: str | None = None  # the user's judgement: yes / edits / no


@dataclass
class EvalRecord:
    eval_id: str
    request: str
    base_commit: str
    created_at: str
    arms: dict[str, ArmResult] = field(default_factory=dict)
    blind: dict[str, str] = field(default_factory=dict)  # "X" → arm name
    preferred: str | None = None  # X / Y / both / neither
    judged_at: str | None = None
    notes: str = ""

    def label_of(self, arm: str) -> str:
        return next(label for label, name in self.blind.items() if name == arm)

    def preferred_arms(self) -> list[str]:
        if self.preferred in ("X", "Y"):
            return [self.blind[self.preferred]]
        if self.preferred == "both":
            return list(ARMS)
        return []


def new_eval_id() -> str:
    return f"{datetime.now(UTC).strftime('%Y-%m-%d_%H%M')}_{secrets.token_hex(2)}"


def evals_dir(project_dir: Path) -> Path:
    path = project_dir / EVALS_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.is_file():
        # Self-ignoring, like .ai/guard/: eval output never shows in `git status`.
        ignore.write_text("# batonai eval results — local only\n*\n", encoding="utf-8")
    return path


def blind_labels() -> dict[str, str]:
    """A fair coin for which arm is shown as X."""
    first, second = ARMS if secrets.randbelow(2) == 0 else tuple(reversed(ARMS))
    return {"X": first, "Y": second}


def save_record(directory: Path, record: EvalRecord) -> Path:
    path = directory / RECORD_FILE
    data = asdict(record)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_record(directory: Path) -> EvalRecord:
    data = json.loads((directory / RECORD_FILE).read_text(encoding="utf-8"))
    arms = {name: ArmResult(**arm) for name, arm in data.pop("arms", {}).items()}
    return EvalRecord(arms=arms, **data)


def list_records(project_dir: Path) -> list[EvalRecord]:
    root = project_dir / EVALS_SUBDIR
    if not root.is_dir():
        return []
    records = []
    for directory in sorted(p for p in root.iterdir() if (p / RECORD_FILE).is_file()):
        try:
            records.append(load_record(directory))
        except (ValueError, TypeError, KeyError):
            continue
    return records


# -- isolated clones -----------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=300, shell=False,
    )


def head_commit(project_dir: Path) -> str | None:
    try:
        proc = _git(project_dir, "rev-parse", "--verify", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def make_clone(project_dir: Path, dest: Path, commit: str) -> None:
    """A private checkout of `commit`. Reads the user's repository, never writes
    to it: no worktree is registered, no branch or ref is created there."""
    # --no-hardlinks: a hard-linked object shares its read-only flag with the
    # user's own .git/objects on NTFS, which remove_tree would then clear.
    proc = _git(
        dest.parent, "clone", "--quiet", "--no-checkout", "--no-hardlinks",
        str(project_dir), str(dest),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git clone failed: {proc.stderr.strip()}")
    proc = _git(dest, "checkout", "--quiet", "--detach", commit)
    if proc.returncode != 0:
        raise RuntimeError(f"git checkout {commit[:12]} failed: {proc.stderr.strip()}")


# Files that configure baton itself. They are copied into the pipeline's clone
# (and into the single arm's only after it has finished, for --review-single),
# so both runs use this project's current settings even when they are not
# committed — and the single session never sees them while it works.
BATON_FILES = (".ai/config.yaml", ".ai/project.md", ".ai/prompts")


def copy_baton_files(project_dir: Path, dest: Path, lessons_relpath: str) -> None:
    for rel in (*BATON_FILES, lessons_relpath):
        source = project_dir / rel
        target = dest / rel
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)


def remove_tree(path: Path) -> None:
    """rmtree that also clears read-only files (git objects on Windows)."""

    def force(func, target, _exc) -> None:
        Path(target).chmod(stat.S_IWRITE)
        func(target)

    if path.exists():
        shutil.rmtree(path, onexc=force)
