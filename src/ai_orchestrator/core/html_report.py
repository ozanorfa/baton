"""One run as a single self-contained HTML page (`batonai runs show --html`).

No dependencies, no network, no script: every artifact is escaped and laid
out with inline CSS, so the file can be attached to a PR, mailed, or opened
from disk years later. The markdown handling is deliberately small — headings,
lists, emphasis, code — because the artifacts are model-written markdown and a
faithful-enough reading beats a dependency.
"""

import html
import re

from ai_orchestrator.core.findings import Judgement
from ai_orchestrator.core.models import RunState, StageStatus
from ai_orchestrator.core.reporter import COST_NOTE, Report

# Artifacts in reading order, with the section title each gets.
SECTIONS: tuple[tuple[str, str], ...] = (
    ("plan.md", "Plan"),
    ("design.md", "Design"),
    ("tests.md", "Tests written first"),
    ("test_baseline.md", "Tests before the change"),
    ("changes.md", "What the coder changed"),
    ("test_report.md", "Tests after the change"),
    ("drift.md", "Plan ↔ diff drift"),
    ("previous_review.md", "Previous review"),
    ("review.md", "Review"),
    ("commit_message.md", "Drafted commit message"),
)

_CSS = """
:root{--bg:#fff;--fg:#1f2328;--mute:#656d76;--line:#d0d7de;--card:#f6f8fa;
--ok:#1a7f37;--bad:#cf222e;--warn:#9a6700;--add:#dafbe1;--del:#ffebe9;--accent:#0969da}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--mute:#8d96a0;
--line:#30363d;--card:#161b22;--ok:#3fb950;--bad:#f85149;--warn:#d29922;
--add:#12261e;--del:#25171c;--accent:#4493f8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
main{max-width:980px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:36px 0 10px;
padding-bottom:6px;border-bottom:1px solid var(--line)}h3,h4{font-size:15px;margin:18px 0 6px}
.req{color:var(--mute);margin:0 0 16px;white-space:pre-wrap}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.chip{border:1px solid var(--line);border-radius:999px;padding:2px 10px;font-size:13px}
.ok{color:var(--ok);border-color:var(--ok)}.bad{color:var(--bad);border-color:var(--bad)}
.warn{color:var(--warn);border-color:var(--warn)}
table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line)}
th{color:var(--mute);font-weight:600}
.md{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:4px 18px}
code{font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
background:var(--card);padding:1px 4px;border-radius:4px}
pre{overflow-x:auto;background:var(--card);border-radius:6px;padding:10px 12px}
pre code{padding:0;background:none}
.diff{border:1px solid var(--line);border-radius:8px;overflow-x:auto;
font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.diff div{white-space:pre;padding:0 12px}.diff .f{background:var(--card);font-weight:600;
padding:6px 12px;border-top:1px solid var(--line)}.diff .a{background:var(--add)}
.diff .d{background:var(--del)}.diff .h{color:var(--accent)}
.judged{margin:6px 0;padding:8px 12px;border-left:3px solid var(--line);background:var(--card)}
.judged.real{border-color:var(--ok)}.judged.false{border-color:var(--bad)}
footer{margin-top:40px;color:var(--mute);font-size:12.5px}
"""


def _inline(text: str) -> str:
    """Escape, then the inline markdown that model output actually uses."""
    out = html.escape(text)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", out)
    return out


def markdown(text: str) -> str:
    """A small, safe markdown subset → HTML (headings, lists, fences, paragraphs)."""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    code: list[str] | None = None  # lines of an open ``` fence
    list_tag: str | None = None
    paragraph: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            out.append("<p>" + "<br>".join(_inline(p) for p in paragraph) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for line in lines:
        if line.strip().startswith("```"):
            flush_paragraph()
            close_list()
            if code is None:
                code = []
            else:
                out.append("<pre><code>" + "\n".join(code) + "</code></pre>")
                code = None
            continue
        if code is not None:
            code.append(html.escape(line))
            continue
        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        bullet = re.match(r"^[-*+]\s+(.*)$", stripped)
        numbered = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if not stripped:
            flush_paragraph()
            close_list()
        elif heading:
            flush_paragraph()
            close_list()
            level = min(len(heading.group(1)) + 2, 6)
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
        elif bullet or numbered:
            flush_paragraph()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                close_list()
                out.append(f"<{tag}>")
                list_tag = tag
            out.append(f"<li>{_inline((bullet or numbered).group(1))}</li>")
        else:
            close_list()
            paragraph.append(stripped)
    flush_paragraph()
    close_list()
    if code is not None:  # an unclosed fence still renders as code
        out.append("<pre><code>" + "\n".join(code) + "</code></pre>")
    return "\n".join(out)


def diff_html(patch: str) -> str:
    rows: list[str] = []
    for line in patch.splitlines():
        esc = html.escape(line) or " "
        if line.startswith("diff --git "):
            path = line.split(" b/", 1)[-1]
            rows.append(f'<div class="f">{html.escape(path)}</div>')
        elif line.startswith(("+++", "---", "index ", "new file mode", "deleted file mode")):
            continue
        elif line.startswith("@@"):
            rows.append(f'<div class="h">{esc}</div>')
        elif line.startswith("+"):
            rows.append(f'<div class="a">{esc}</div>')
        elif line.startswith("-"):
            rows.append(f'<div class="d">{esc}</div>')
        else:
            rows.append(f"<div>{esc}</div>")
    return '<div class="diff">' + "\n".join(rows) + "</div>"


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def _chips(state: RunState, report: Report) -> str:
    chips = []
    status_class = {"succeeded": "ok", "failed": "bad"}.get(state.status.value, "warn")
    chips.append(f'<span class="chip {status_class}">{html.escape(state.status.value)}</span>')
    if report.verdict:
        cls = "ok" if report.verdict.startswith("APPROVE") else "warn"
        chips.append(f'<span class="chip {cls}">verdict: {html.escape(report.verdict)}</span>')
    if report.tests_after:
        cls = "ok" if report.tests_after == "PASSED" else "bad"
        before = f"{report.tests_before.lower()} → " if report.tests_before else ""
        chips.append(f'<span class="chip {cls}">tests: {before}{report.tests_after.lower()}</span>')
    if report.wall_duration_s is not None:
        chips.append(f'<span class="chip">{_duration(report.wall_duration_s)}</span>')
    if report.total_input_tokens is not None:
        chips.append(
            f'<span class="chip">{report.total_input_tokens:,} / '
            f"{report.total_output_tokens or 0:,} tokens</span>"
        )
    if report.total_cost_usd is not None:
        extra = (
            f" + {html.escape('/'.join(report.cost_unreported))} (no $ reported)"
            if report.cost_unreported else ""
        )
        chips.append(
            f'<span class="chip">${report.total_cost_usd:.2f} API-equivalent*{extra}</span>'
        )
    return '<div class="chips">' + "".join(chips) + "</div>"


def _stage_table(state: RunState) -> str:
    glyph = {
        StageStatus.SUCCEEDED: "✓", StageStatus.FAILED: "✗", StageStatus.SKIPPED: "○ skipped",
        StageStatus.PENDING: "· pending", StageStatus.RUNNING: "… running",
    }
    rows = []
    for s in state.stages:
        tokens = "—"
        if s.usage and s.usage.input_tokens is not None:
            tokens = f"{s.usage.input_tokens:,} / {s.usage.output_tokens or 0:,}"
        rows.append(
            f"<tr><td>{html.escape(s.name)}</td><td>{html.escape(s.provider or '—')}"
            + (f" <small>(fallback from {html.escape(s.fallback_from)})</small>"
               if s.fallback_from else "")
            + "</td>"
            f"<td>{_duration(s.duration_s)}</td><td>{tokens}</td>"
            f"<td>{html.escape(glyph.get(s.status, str(s.status)))}</td></tr>"
        )
    return (
        "<table><thead><tr><th>stage</th><th>provider</th><th>duration</th>"
        "<th>tokens in / out</th><th>status</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table>"
    )


def _judgement_html(judgement: Judgement) -> str:
    blocks = []
    for f in judgement.findings:
        if f.real is None:
            continue
        cls, label = ("real", "real") if f.real else ("false", "not real")
        note = f" — {_inline(f.note)}" if f.note else ""
        blocks.append(
            f'<div class="judged {cls}"><strong>{html.escape(f.id)}</strong> '
            f"judged <strong>{label}</strong>{note}</div>"
        )
    if not blocks:
        return ""
    return "<h3>Your judgement of the findings</h3>" + "".join(blocks)


def render_html(
    state: RunState, report: Report, artifacts: dict[str, str], judgement: Judgement | None = None
) -> str:
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>baton run {html.escape(state.run_id)}</title><style>{_CSS}</style></head>",
        "<body><main>",
        f"<h1>baton run {html.escape(state.run_id)}</h1>",
        f'<p class="req">{html.escape(state.request)}</p>',
        _chips(state, report),
        "<h2>Stages</h2>",
        _stage_table(state),
    ]
    for name, title in SECTIONS:
        if name not in artifacts or not artifacts[name].strip():
            continue
        parts.append(f"<h2>{html.escape(title)} <code>{html.escape(name)}</code></h2>")
        parts.append(f'<div class="md">{markdown(artifacts[name])}</div>')
        if name == "review.md" and judgement is not None:
            parts.append(_judgement_html(judgement))
    if artifacts.get("diff.patch", "").strip():
        parts.append("<h2>Diff <code>diff.patch</code></h2>")
        parts.append(diff_html(artifacts["diff.patch"]))
    parts.append(
        f"<footer>Generated by batonai from .ai/runs/{html.escape(state.run_id)}/ · "
        f"* {html.escape(COST_NOTE)}</footer></main></body></html>"
    )
    return "\n".join(parts)
