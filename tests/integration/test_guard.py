"""ADR-046: `batonai guard` — the Reviewer as a Claude Code Stop hook."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ai_orchestrator.cli.app import app

FAKE_CLI = Path(__file__).parent / "fake_provider" / "fake_ai.py"
runner = CliRunner()

NEEDS_WORK = "[[output@reviewer:**Verdict** — NEEDS WORK\n\n**Findings**\nF1 · blocker · x]]"
APPROVE = "[[output@reviewer:**Verdict** — APPROVE]]"


def make_project(tmp_path: Path, monkeypatch, max_rounds: int = 1) -> Path:
    proj = tmp_path / "proj"
    (proj / ".ai").mkdir(parents=True)
    (proj / ".ai" / "config.yaml").write_text(
        "roles:\n  reviewer: {provider: fake}\n"
        f"providers:\n  fake: {{command: {FAKE_CLI}, timeout_s: 30}}\n"
        f"guard: {{max_rounds: {max_rounds}}}\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
                   cwd=proj, check=True)
    monkeypatch.chdir(proj)
    return proj


def hook(project: Path, **event) -> dict | None:
    payload = {"session_id": "s1", "cwd": str(project), "hook_event_name": "Stop", **event}
    result = runner.invoke(app, ["guard", "hook"], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    return json.loads(result.output) if result.output.strip() else None


def test_install_is_idempotent_preserves_settings_and_uninstalls(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}), encoding="utf-8")

    assert runner.invoke(app, ["guard", "install"]).exit_code == 0
    assert "already installed" in runner.invoke(app, ["guard", "install"]).output
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["permissions"] == {"allow": ["Bash(ls)"]}
    stop = data["hooks"]["Stop"]
    assert len(stop) == 1 and "guard hook" in stop[0]["hooks"][0]["command"]
    assert stop[0]["hooks"][0]["timeout"] >= 600
    assert (project / ".ai" / "guard" / ".gitignore").read_text(encoding="utf-8").endswith("*\n")
    assert "settings.local.json" in runner.invoke(app, ["guard", "status"]).output

    assert runner.invoke(app, ["guard", "uninstall"]).exit_code == 0
    assert json.loads(settings.read_text(encoding="utf-8")) == {
        "permissions": {"allow": ["Bash(ls)"]}
    }


def test_install_refuses_to_overwrite_unparseable_settings(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    settings = project / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{ not json", encoding="utf-8")
    result = runner.invoke(app, ["guard", "install", "--shared"])
    assert result.exit_code == 2
    assert settings.read_text(encoding="utf-8") == "{ not json"


def test_needs_work_blocks_once_then_lets_the_session_stop(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch, max_rounds=1)
    assert hook(project) is None  # clean tree: nothing to review, silent

    (project / "feature.py").write_text(f"# {NEEDS_WORK}\n", encoding="utf-8")
    blocked = hook(project, stop_hook_active=False)
    assert blocked["decision"] == "block"
    assert "NEEDS WORK" in blocked["reason"] and "F1" in blocked["reason"]
    assert "fake" in blocked["reason"]  # names the reviewing provider

    # Claude worked on it (the diff changed) and stops again: the round is used up
    (project / "feature.py").write_text(f"# still {NEEDS_WORK}\n", encoding="utf-8")
    after = hook(project, stop_hook_active=True)
    assert "decision" not in after and "round" in after["systemMessage"]

    reviews = list((project / ".ai" / "guard" / "reviews").glob("*.md"))
    assert len(reviews) == 1


def test_unchanged_diff_is_not_reviewed_twice_and_approve_only_notes(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    (project / "feature.py").write_text(f"# {APPROVE}\n", encoding="utf-8")
    first = hook(project)
    assert "decision" not in first and "APPROVE" in first["systemMessage"]
    assert hook(project) is None  # same diff → no second review


def test_the_guard_stands_down_inside_baton_launched_processes(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    (project / "feature.py").write_text(f"# {NEEDS_WORK}\n", encoding="utf-8")
    monkeypatch.setenv("BATONAI_ACTIVE", "1")
    assert hook(project) is None


def test_a_failing_reviewer_never_blocks(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    (project / "feature.py").write_text("# [[fail@reviewer:exploded]]\n", encoding="utf-8")
    result = hook(project)
    assert "decision" not in result and "failed" in result["systemMessage"]


def test_hook_stdout_stays_pure_json_even_when_config_warns(tmp_path, monkeypatch) -> None:
    """The real entry point, as Claude Code runs it: a config warning (an unknown
    key) must go to stderr, or the block decision would be unparseable."""
    import os
    import sys

    project = make_project(tmp_path, monkeypatch)
    config = project / ".ai" / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "telemetry: true\n", encoding="utf-8")
    (project / "feature.py").write_text(f"# {NEEDS_WORK}\n", encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(FAKE_CLI.parent), os.environ.get("PYTHONPATH", "")])}
    proc = subprocess.run(
        [sys.executable, "-m", "ai_orchestrator", "guard", "hook"], cwd=project, env=env,
        input=json.dumps({"session_id": "s", "cwd": str(project)}), capture_output=True,
        text=True, encoding="utf-8", timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["decision"] == "block"
    assert "unknown config keys" in proc.stderr


def test_the_guard_works_from_the_repo_root_whatever_the_sessions_cwd(
    tmp_path, monkeypatch, fake_registry
) -> None:
    """Review finding: a session cwd in a subdirectory got its own config, its
    own round budget and only that subdirectory's diff."""
    project = make_project(tmp_path, monkeypatch, max_rounds=1)
    (project / "pkg").mkdir()
    (project / "top.py").write_text(f"# {NEEDS_WORK}\n", encoding="utf-8")  # outside pkg/
    first = hook(project / "pkg")
    assert first["decision"] == "block"  # the root-level change was seen from pkg/
    (project / "top.py").write_text(f"# changed {NEEDS_WORK}\n", encoding="utf-8")
    second = hook(project / "pkg", stop_hook_active=True)
    assert "decision" not in second  # the project's max_rounds held
    assert (project / ".ai" / "guard" / "state.json").is_file()
    assert not (project / "pkg" / ".ai").exists()
