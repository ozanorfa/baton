"""Plan ↔ diff drift: which files the plan named vs which files changed (ADR-038).

Zero tokens, pure string work. The Planner is asked to name the files each
step touches; after an edit-stage the engine compares those names with the
paths in the captured diff and hands the Reviewer a short `drift.md`. It is a
pointer, not a verdict — a deviation can be the right call, and the Coder is
asked to explain deviations in its own summary.
"""

import re
from pathlib import Path

# Extensions that make a bare `name.ext` token a file reference rather than
# prose or a dotted identifier (`pipeline.fix_loop`, `os.path`). Paths with a
# slash, paths that exist, and paths that appear in the diff need no such proof.
KNOWN_EXTENSIONS = frozenset({
    "py", "pyi", "js", "mjs", "cjs", "ts", "tsx", "jsx", "dart", "go", "rs", "java", "kt",
    "kts", "swift", "m", "mm", "h", "hpp", "c", "cc", "cpp", "cs", "rb", "php", "ex", "exs",
    "erl", "scala", "clj", "lua", "r", "jl", "sh", "bash", "zsh", "ps1", "bat", "cmd", "sql",
    "graphql", "proto", "md", "mdx", "rst", "txt", "yaml", "yml", "json", "jsonc", "toml",
    "ini", "cfg", "conf", "env", "lock", "xml", "plist", "gradle", "html", "htm", "css",
    "scss", "sass", "less", "vue", "svelte", "astro", "ipynb", "csv", "tf", "hcl",
    "dockerfile",
})

_BACKTICKED = re.compile(r"`([^`\n]+)`")
# A bare token with at least one slash and a file extension, e.g. lib/a/b.dart
_BARE_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,9})(?![\w/-])")
_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)


def _probe(path: Path, kind: str) -> bool:
    """`exists()`/`is_dir()` that treat an unprobeable name as absent. A plan is
    model-written text: a backticked token can be longer than the OS allows
    for a file name (ENAMETOOLONG) or hold a NUL — and drift is advisory, so it
    must never be the thing that fails a run."""
    try:
        return path.is_dir() if kind == "dir" else path.exists()
    except (OSError, ValueError):
        return False


def changed_paths(patch: str) -> list[str]:
    """Paths touched by a unified diff (the new side of each `diff --git`)."""
    return list(dict.fromkeys(m.group(2) for m in _DIFF_HEADER.finditer(patch)))


def _clean(token: str) -> str | None:
    token = token.strip().strip("\"'").rstrip(":,;.)").lstrip("(")
    if token.startswith("./"):
        token = token[2:]
    if not token or " " in token or token.startswith(("http:", "https:", "-", "$", "~")):
        return None
    if any(ch in token for ch in "()=<>{}*|,;"):
        return None
    return token


def _extension(token: str) -> str:
    name = token.rstrip("/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def planned_paths(plan: str, project_dir: Path | None = None, changed: list[str] = ()) -> list[str]:
    """File/directory paths the plan names, in first-mention order.

    A candidate counts when it appears in the diff, exists in the project, ends
    in `/` (a directory), or has a recognisable file extension — enough to keep
    `config.fix_loop` or `e.g.` out while keeping `lib/new_file.dart` in.
    """
    changed_set = set(changed)
    candidates = [m.group(1) for m in _BACKTICKED.finditer(plan)]
    candidates += [m.group(1) for m in _BARE_PATH.finditer(plan)]
    found: list[str] = []
    for raw in candidates:
        token = _clean(raw)
        if token is None:
            continue
        exists = project_dir is not None and _probe(project_dir / token, "exists")
        if (
            token in changed_set
            or exists
            or token.endswith("/")
            or _extension(token) in KNOWN_EXTENSIONS
            or token.rsplit("/", 1)[-1].lower() in ("dockerfile", "makefile")
        ):
            found.append(token)
    return list(dict.fromkeys(found))


def _matches(changed: str, planned: str, project_dir: Path | None) -> bool:
    if changed == planned or changed.endswith("/" + planned):
        return True
    is_dir = planned.endswith("/") or (
        project_dir is not None and _probe(project_dir / planned, "dir")
    )
    return is_dir and changed.startswith(planned.rstrip("/") + "/")


def drift_report(plan: str, patch: str, project_dir: Path | None = None) -> str:
    """The Reviewer's `drift.md`: planned-but-untouched and touched-but-unplanned."""
    changed = changed_paths(patch)
    planned = planned_paths(plan, project_dir, changed)
    header = (
        "# Plan ↔ diff drift (mechanical check)\n\n"
        "The file paths named in plan.md, compared with the files actually changed. "
        "This is a pointer, not a verdict: a deviation can be justified — check the "
        "Coder's *Deviations from the plan* before calling it a problem.\n"
    )
    if not planned:
        return header + "\nplan.md names no file paths, so there is nothing to compare.\n"

    untouched = [p for p in planned if not any(_matches(c, p, project_dir) for c in changed)]
    unplanned = [c for c in changed if not any(_matches(c, p, project_dir) for p in planned)]
    covered = len(planned) - len(untouched)

    def listing(paths: list[str]) -> str:
        return "\n".join(f"  - `{p}`" for p in paths)

    lines = [header, f"- planned paths changed: {covered} of {len(planned)}"]
    if untouched:
        lines.append(f"- **planned but not changed** ({len(untouched)}):\n{listing(untouched)}")
    if unplanned:
        lines.append(f"- **changed but not in the plan** ({len(unplanned)}):\n{listing(unplanned)}")
    if not untouched and not unplanned:
        lines.append("- no drift: every planned path changed, and nothing else did.")
    return "\n".join(lines) + "\n"


def drift_counts(drift_md: str) -> tuple[int, int] | None:
    """(planned-but-untouched, unplanned) parsed back from a drift.md, or None."""
    if "nothing to compare" in drift_md:
        return None
    untouched = re.search(r"planned but not changed\*\* \((\d+)\)", drift_md)
    unplanned = re.search(r"changed but not in the plan\*\* \((\d+)\)", drift_md)
    if "planned paths changed" not in drift_md:
        return None
    return (
        int(untouched.group(1)) if untouched else 0,
        int(unplanned.group(1)) if unplanned else 0,
    )
