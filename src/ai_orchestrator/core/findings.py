"""Reviewer findings as data: parse, track across re-reviews, judge (ADR-041).

The Reviewer writes markdown for humans; this module reads the parts that
are meant to be counted — numbered findings with an ID and a severity, the
re-review's verdict on each earlier finding, and the user's own judgement of
which findings were real. Everything is a pure function of the text, so a
reviewer that ignores the format degrades to "no structure found", never to a
crash or a wrong number presented as fact.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

SEVERITIES = ("blocker", "major", "minor")
_SEVERITY = re.compile(r"\b(blocker|major|minor)\b", re.IGNORECASE)

# A finding starts a line: "F3 ·", "**F3**", "1.", "- 2)", "### F1 —" …
_ITEM_START = re.compile(
    r"^\s{0,6}(?:[-*]\s+)?(?:#{1,6}\s*)?(?:\*\*)?\s*(?:(F)(\d+)|(\d+)[.)])(?=[\s*:·—–-]|$)",
    re.IGNORECASE,
)
_HEADING_WORDS = re.compile(r"[#*\d.)\s_:—–-]+")

# Status words a re-review uses for an earlier finding (reviewer.md asks for these).
STATUSES = ("fixed", "still open", "dispute accepted", "dispute rejected")
_STATUS = re.compile(
    r"\b(F\d+)\b[^\n]*?\b(not fixed|fixed|still open|dispute accepted|dispute rejected)\b",
    re.IGNORECASE,
)


def _status(word: str) -> str:
    """'not fixed' is how reviewers often say 'still open'."""
    word = word.lower()
    return "still open" if word == "not fixed" else word


@dataclass
class Finding:
    id: str  # "F1", "F2", … — the reviewer's own ID, or the item's position
    severity: str | None  # blocker / major / minor, or None when unstated
    text: str
    real: bool | None = None  # the user's judgement (`batonai runs judge`)
    note: str = ""


# A line that reads as a heading: markdown `#`, a bold lead (`**Findings**`,
# `3. **Findings**`), or a short plain label (`Suggestions:`).
# A list marker and any indentation are allowed: reviewers write the re-review
# block as "- **Previous findings**" as often as "### Previous findings".
_HEADING_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:#{1,6}\s|\*\*|\d+\.\s*\*\*|[A-Za-z][A-Za-z ]{2,40}:?\s*$)"
)


def _heading_key(line: str) -> str:
    """'3. **Findings**' → 'findings'; '## Suggestions' → 'suggestions'."""
    return _HEADING_WORDS.sub(" ", line).strip().lower()


def _is_heading(line: str, words: tuple[str, ...]) -> bool:
    return bool(_HEADING_LINE.match(line)) and _heading_key(line).startswith(words)


def _section(review: str, name: str, stop_words: tuple[str, ...]) -> list[str] | None:
    """Lines of the section whose heading starts with `name`, up to the next
    heading that starts with one of `stop_words`. None when there is no such heading."""
    lines = review.splitlines()
    start = next((i for i, line in enumerate(lines) if _is_heading(line, (name,))), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1:]:
        if _is_heading(line, stop_words):
            break
        body.append(line)
    return body


def parse_findings(review: str) -> list[Finding]:
    """The numbered findings of a review, in order. Empty when there are none
    or the review does not have a recognisable Findings section."""
    body = _section(review, "findings", ("suggestions", "verification performed", "verdict"))
    if body is None:
        return []
    # A "Previous findings" block (re-review status) is not a list of new findings.
    cut = next(
        (i for i, line in enumerate(body) if _is_heading(line, ("previous findings",))), None
    )
    if cut is not None:
        rest = body[cut + 1:]
        resume_at = next(
            (i for i, line in enumerate(rest) if _is_heading(line, ("new findings",))), None
        )
        body = body[:cut] + (rest[resume_at + 1:] if resume_at is not None else [])

    # When the reviewer uses IDs, only `F<n>` lines start a finding: a numbered
    # list *inside* a finding (repro steps, say) must stay part of it.
    explicit = any((m := _ITEM_START.match(line)) and m.group(1) for line in body)
    findings: list[Finding] = []
    current: list[str] | None = None
    current_id: str | None = None
    for line in body:
        match = _ITEM_START.match(line)
        if match and explicit and not match.group(1):
            match = None
        if match:
            if current is not None:
                findings.append(_finding(current_id, current, len(findings)))
            number = match.group(2) or match.group(3)
            current_id = f"F{int(number)}" if match.group(1) else None
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        findings.append(_finding(current_id, current, len(findings)))
    return [f for f in findings if not _is_none_marker(f.text)]


def _finding(explicit_id: str | None, lines: list[str], index: int) -> Finding:
    text = "\n".join(lines).strip()
    severity = _SEVERITY.search(text)
    return Finding(
        id=explicit_id or f"F{index + 1}",
        severity=severity.group(1).lower() if severity else None,
        text=text,
    )


def _is_none_marker(text: str) -> bool:
    return _HEADING_WORDS.sub(" ", text).strip().lower() in ("none", "none.", "")


def count_by_severity(findings: list[Finding]) -> dict[str, int]:
    counts = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        if finding.severity in counts:
            counts[finding.severity] += 1
    return counts


def previous_status(review: str) -> dict[str, str]:
    """Finding ID → status from a re-review's *Previous findings* block."""
    body = _section(review, "previous findings", ("new findings", "suggestions"))
    if body is None:
        # Some reviewers put the block inside Findings without its own heading level.
        body = review.splitlines()
    statuses: dict[str, str] = {}
    for match in _STATUS.finditer("\n".join(body)):
        statuses.setdefault(match.group(1).upper(), _status(match.group(2)))
    return statuses


def has_previous_block(review: str) -> bool:
    """Is this a re-review (does it carry a *Previous findings* block)?"""
    return _section(review, "previous findings", ("new findings", "suggestions")) is not None


OPEN_STATUSES = ("still open", "dispute rejected")


def current_findings(review: str, previous_review: str | None = None) -> list[Finding]:
    """What a review says is wrong *now*: its new findings, plus — on a
    re-review — every earlier finding it marks still open or whose dispute it
    rejected. A fixed finding or an accepted dispute is not counted. The
    severity of an earlier finding comes from its status line when stated
    there, else from the previous review itself."""
    findings = parse_findings(review)
    if not has_previous_block(review):
        return findings
    block = _section(review, "previous findings", ("new findings", "suggestions")) or []
    earlier = {f.id: f for f in parse_findings(previous_review or "")}
    known = {f.id for f in findings}
    for line in block:
        match = _STATUS.search(line)
        if not match or _status(match.group(2)) not in OPEN_STATUSES:
            continue
        finding_id = match.group(1).upper()
        if finding_id in known:
            continue
        known.add(finding_id)
        severity = _SEVERITY.search(line)
        findings.append(Finding(
            id=finding_id,
            severity=severity.group(1).lower() if severity
            else getattr(earlier.get(finding_id), "severity", None),
            text=line.strip(),
        ))
    return findings


def _id_number(finding: Finding) -> int:
    digits = finding.id[1:]
    return int(digits) if digits.isdigit() else 10**6


def judgeable_findings(
    review: str, previous_review: str | None = None, judged: list[Finding] | None = None
) -> list[Finding]:
    """Every finding this run's reviews have raised — not only the ones still
    open. A finding the fix pass fixed was still a real catch (or a false
    alarm), and that is exactly what ADR-036 counts. Earlier judgements of
    findings from older reviews are kept, so re-judging never erases them."""
    by_id: dict[str, Finding] = {f.id: f for f in judged or []}
    for finding in parse_findings(previous_review or ""):
        by_id[finding.id] = finding
    for finding in parse_findings(review):  # new findings of the latest review
        by_id[finding.id] = finding
    for finding in current_findings(review, previous_review):
        by_id.setdefault(finding.id, finding)  # still open, known only by status line
    earlier = {f.id: f for f in judged or []}
    result = []
    for finding in sorted(by_id.values(), key=_id_number):
        if finding.id in earlier:
            finding.real, finding.note = earlier[finding.id].real, earlier[finding.id].note
        result.append(finding)
    return result


def status_counts(statuses: dict[str, str]) -> dict[str, int]:
    counts = dict.fromkeys(STATUSES, 0)
    for status in statuses.values():
        counts[status] = counts.get(status, 0) + 1
    return counts


# -- the user's judgement (`batonai runs judge`) --------------------------------

JUDGEMENT_FILE = "judgement.json"


@dataclass
class Judgement:
    findings: list[Finding] = field(default_factory=list)
    judged_at: str = ""

    @property
    def real(self) -> int:
        return sum(1 for f in self.findings if f.real is True)

    @property
    def judged(self) -> int:
        return sum(1 for f in self.findings if f.real is not None)


def save_judgement(run_dir: Path, findings: list[Finding]) -> Path:
    path = run_dir / JUDGEMENT_FILE
    payload = {
        "judged_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "findings": [asdict(f) for f in findings],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def load_judgement(run_dir: Path) -> Judgement | None:
    path = run_dir / JUDGEMENT_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        findings = [Finding(**item) for item in data.get("findings", [])]
    except (ValueError, TypeError):
        return None
    return Judgement(findings=findings, judged_at=data.get("judged_at", ""))
