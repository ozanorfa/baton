"""ADR-045: `batonai eval` — single session vs pipeline, in throwaway clones."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ai_orchestrator.cli.app import app
from ai_orchestrator.core import evaluation as ev

FAKE_CLI = Path(__file__).parent / "fake_provider" / "fake_ai.py"
runner = CliRunner()
WIDE = {"COLUMNS": "220"}

# The single arm gets the request verbatim; the fake CLI scopes `@coder`
# directives by the first "# Role:" heading it sees, so the request carries one
# for the single arm (in the pipeline, the template's own heading comes first).
REQUEST = ("# Role: Coder\nadd a [[write@coder:feature.py:done = True]] "
           "[[output@reviewer:**Verdict** — APPROVE\n\n**Findings**\nNone]]")


def make_project(tmp_path: Path, monkeypatch) -> Path:
    proj = tmp_path / "proj"
    (proj / ".ai").mkdir(parents=True)
    (proj / ".ai" / "config.yaml").write_text(
        "pipeline:\n  stages: [planner, coder, reviewer]\n"
        "roles:\n  planner: {provider: fake}\n  coder: {provider: fake}\n"
        "  reviewer: {provider: fake}\n"
        f"providers:\n  fake: {{command: {FAKE_CLI}, timeout_s: 30}}\n"
        '  testrunner: {command: "true", timeout_s: 30}\n', encoding="utf-8")
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=proj, check=True)  # .ai/ stays uncommitted
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
                   cwd=proj, check=True)
    monkeypatch.chdir(proj)
    return proj


def test_eval_runs_both_arms_isolated_then_judges_blind(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["eval", "run", "--review-single", REQUEST], env=WIDE)
    assert result.exit_code == 0, result.output
    assert "judge later" in result.output  # no terminal → judging deferred

    # the user's own tree was never touched
    assert not (project / "feature.py").exists()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=project, capture_output=True,
                            text=True, check=True).stdout
    assert status.strip() == "?? .ai/"  # only baton's own (self-ignored) state

    (record,) = ev.list_records(project)
    single, baton = record.arms["single"], record.arms["baton"]
    assert single.ok and baton.ok
    assert (single.files, baton.files) == (1, 1)  # each arm wrote feature.py in its clone
    assert single.tests == "PASSED" and baton.tests == "PASSED"
    assert baton.verdict == "APPROVE" and baton.run_id
    assert single.verdict == "APPROVE"  # --review-single
    out = project / ".ai" / "evals" / record.eval_id
    assert (out / "X.patch").is_file() and (out / "Y.patch").is_file()
    assert (out / "baton-run" / "run.json").is_file()
    assert sorted(record.blind.values()) == ["baton", "single"]

    judged = runner.invoke(
        app, ["eval", "judge", "--prefer", "X", "--x", "yes", "--y", "edits"], env=WIDE
    )
    assert judged.exit_code == 0, judged.output
    (record,) = ev.list_records(project)
    assert record.arms[record.blind["X"]].commit_as_is == "yes"
    assert record.preferred_arms() == [record.blind["X"]]
    assert f"X was {record.blind['X']}" in judged.output

    table = runner.invoke(app, ["eval", "list"])
    rows = [line for line in table.output.splitlines() if line.startswith(f"| {record.eval_id}")]
    assert len(rows) == 2 and sum("✓" in row for row in rows) == 1
    data = json.loads(runner.invoke(app, ["eval", "list", "--format", "json"]).output)
    assert data[0]["preferred"] == "X"


def test_eval_needs_a_commit(tmp_path, monkeypatch, fake_registry) -> None:
    proj = tmp_path / "empty"
    proj.mkdir()
    monkeypatch.chdir(proj)
    result = runner.invoke(app, ["eval", "run", "x"])
    assert result.exit_code == 2 and "at least one commit" in result.output


def test_judge_flags_must_come_together(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    directory = ev.evals_dir(project) / "e1"
    directory.mkdir()
    ev.save_record(directory, ev.EvalRecord(
        eval_id="e1", request="r", base_commit="abc", created_at="now",
        arms={"single": ev.ArmResult(arm="single"), "baton": ev.ArmResult(arm="baton")},
        blind={"X": "single", "Y": "baton"},
    ))
    partial = runner.invoke(app, ["eval", "judge", "e1", "--prefer", "X"])
    assert partial.exit_code == 2
    bad = runner.invoke(app, ["eval", "judge", "e1", "--prefer", "Z", "--x", "yes", "--y", "no"])
    assert bad.exit_code == 2
