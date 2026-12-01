"""ADR-047 end to end: `batonai mcp` as a real stdio process, and `baton_run`
driving a real pipeline in a child `batonai` process."""

import json
import os
import subprocess
import sys
from pathlib import Path

from ai_orchestrator import mcp_server

FAKE_DIR = Path(__file__).parent / "fake_provider"
FAKE_CLI = FAKE_DIR / "fake_ai.py"


def make_project(tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    (proj / ".ai").mkdir(parents=True)
    (proj / ".ai" / "config.yaml").write_text(
        "pipeline:\n  stages: [planner, coder, reviewer]\n"
        "roles:\n  planner: {provider: fake}\n  coder: {provider: fake}\n"
        "  reviewer: {provider: fake}\n"
        f"providers:\n  fake: {{command: {FAKE_CLI}, timeout_s: 30}}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
                   cwd=proj, check=True)
    return proj


def test_stdio_server_speaks_only_protocol_on_stdout(tmp_path: Path) -> None:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "ai_orchestrator", "mcp"], cwd=tmp_path,
        input="".join(json.dumps(m) + "\n" for m in messages), capture_output=True,
        text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()]  # every line is JSON
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[0]["result"]["serverInfo"]["name"] == "batonai"
    assert len(replies[1]["result"]["tools"]) == 5


def test_baton_run_tool_runs_the_pipeline_and_returns_the_review(
    tmp_path: Path, monkeypatch
) -> None:
    project = make_project(tmp_path)
    # the child `batonai` process must discover the fake provider plugin too
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(
        [str(FAKE_DIR), os.environ.get("PYTHONPATH", "")]
    ))
    text = mcp_server.call_tool("baton_run", {
        "request": "go [[write@coder:a.py:x]] [[output@reviewer:**Verdict** — APPROVE]]",
        "project_dir": str(project),
    }, tmp_path)
    assert "run succeeded" in text
    assert "verdict: APPROVE" in text and "## review.md" in text
    assert (project / "a.py").is_file()
