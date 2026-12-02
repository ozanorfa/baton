"""SIGTERM mid-stage (found live: `timeout` left two dozen runs "running").

`timeout`, CI cancellation, an IDE's stop button and a closed terminal send
SIGTERM/SIGHUP. baton now treats them like Ctrl-C: the provider tree is
killed, the stage is recorded FAILED, and the CLI exits 130.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

FAKE_DIR = Path(__file__).parent / "fake_provider"


def _planner_status(project: Path) -> str | None:
    runs = project / ".ai" / "runs"
    for run_json in runs.glob("*/run.json") if runs.is_dir() else []:
        try:
            return json.loads(run_json.read_text(encoding="utf-8"))["stages"][0]["status"]
        except (ValueError, KeyError, IndexError, OSError):
            return None  # caught mid-write: try again
    return None


def _alive(marker: str) -> bool:
    out = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
    return bool(out.stdout.strip())


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery; Windows has no SIGTERM to send")
@pytest.mark.skipif(shutil.which("pgrep") is None, reason="needs pgrep to find the provider")
def test_sigterm_mid_stage_kills_the_provider_and_records_the_failure(tmp_path: Path) -> None:
    fake = tmp_path / "fake_sigterm_marker.py"  # a unique path to find the child by
    shutil.copy(FAKE_DIR / "fake_ai.py", fake)
    project = tmp_path / "proj"
    (project / ".ai").mkdir(parents=True)
    (project / ".ai" / "config.yaml").write_text(
        "pipeline:\n  stages: [planner, coder]\n"
        "roles:\n  planner: {provider: fake}\n  coder: {provider: fake}\n"
        f"providers:\n  fake: {{command: {fake}, timeout_s: 60}}\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(FAKE_DIR), os.environ.get(
        "PYTHONPATH", "")]), "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "ai_orchestrator", "run", "go [[sleep:40]]"], cwd=project,
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )

    def give_up(why: str) -> None:
        if proc.poll() is None:
            proc.kill()
        out, _ = proc.communicate(timeout=10)
        pytest.fail(f"{why}\n--- batonai output ---\n{out}")

    try:
        # Deterministic first: the engine records the stage as running right
        # before it launches the provider. A slow CI runner gets a generous
        # deadline; a child that died early fails with its own output.
        deadline = time.time() + 60
        while time.time() < deadline and _planner_status(project) != "running":
            if proc.poll() is not None:
                give_up("batonai exited before the planner started")
            time.sleep(0.2)
        if _planner_status(project) != "running":
            give_up("the planner never reached 'running'")
        deadline = time.time() + 20
        while time.time() < deadline and not _alive(fake.name):
            time.sleep(0.2)
        if not _alive(fake.name):
            give_up("the planner is running but its provider process was not found")
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130, output
    assert "interrupted" in output
    time.sleep(0.5)
    assert not _alive(fake.name), "the provider outlived baton"
    run_json = next((project / ".ai" / "runs").iterdir()) / "run.json"
    state = json.loads(run_json.read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["stages"][0]["status"] == "failed"
