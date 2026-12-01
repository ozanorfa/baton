"""0.3 features end to end through the CLI, on the fake provider."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from ai_orchestrator.cli.app import app

FAKE_CLI = Path(__file__).parent / "fake_provider" / "fake_ai.py"
runner = CliRunner()
WIDE = {"COLUMNS": "220"}

APPROVE = "[[output@reviewer:**Verdict** — APPROVE WITH NOTES\n\n**Findings**\n" \
          "F1 · minor · a.py — naming\nF2 · major · a.py — no input check\n\n**Suggestions**\n]]"


def make_project(tmp_path: Path, monkeypatch, extra_roles: str = "", extra: str = "",
                 stages: str = "[planner, baseline, coder, tester, reviewer]") -> Path:
    proj = tmp_path / "proj"
    (proj / ".ai").mkdir(parents=True)
    (proj / ".ai" / "config.yaml").write_text(
        f"pipeline:\n  stages: {stages}\n"
        "roles:\n"
        "  planner: {provider: fake}\n"
        "  test_writer: {provider: fake_alt, enabled: false}\n"
        "  baseline: {provider: testrunner}\n"
        "  coder: {provider: fake}\n"
        "  tester: {provider: testrunner, enabled: false}\n"
        "  reviewer: {provider: fake}\n"
        f"{extra_roles}"
        "providers:\n"
        f"  fake: {{command: {FAKE_CLI}, timeout_s: 30}}\n"
        f"  fake_alt: {{command: {FAKE_CLI}, timeout_s: 30}}\n"
        '  testrunner: {command: "true", timeout_s: 30}\n'
        f"{extra}", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
                   cwd=proj, check=True)
    monkeypatch.chdir(proj)
    return proj


def run_dir(project: Path) -> Path:
    return sorted((project / ".ai" / "runs").iterdir())[-1]


def state_of(project: Path) -> dict:
    return json.loads((run_dir(project) / "run.json").read_text(encoding="utf-8"))


# -- ADR-037: tests before and after the coder ---------------------------------------


def test_baseline_runs_with_the_tester_and_reaches_coder_and_reviewer(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["run", "--with-tester", f"go [[write@coder:a.py:x]] {APPROVE}"],
                           env=WIDE)
    assert result.exit_code == 0, result.output
    names = [(s["name"], s["status"]) for s in state_of(project)["stages"]]
    assert names[:3] == [("planner", "succeeded"), ("baseline", "succeeded"),
                         ("coder", "succeeded")]
    artifacts = run_dir(project) / "artifacts"
    assert "PASSED" in (artifacts / "test_baseline.md").read_text(encoding="utf-8")
    prompts = run_dir(project) / "prompts"
    assert "test_baseline.md" in (prompts / "03-coder.md").read_text(encoding="utf-8")
    reviewer_prompt = (prompts / "05-reviewer.md").read_text(encoding="utf-8")
    assert "test_baseline.md" in reviewer_prompt and "test_report.md" in reviewer_prompt
    assert "tests: ✓ passing before → ✓ passing after" in result.output
    report = json.loads((run_dir(project) / "report.json").read_text(encoding="utf-8"))
    assert (report["tests_before"], report["tests_after"]) == ("PASSED", "PASSED")


def test_baseline_is_skipped_when_the_tester_is_off(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"], env=WIDE)
    assert result.exit_code == 0, result.output
    baseline = next(s for s in state_of(project)["stages"] if s["name"] == "baseline")
    assert baseline["status"] == "skipped"


# -- ADR-040: presets, remembered by resume ---------------------------------------------


def test_preset_tdd_runs_the_test_writer_first_and_resume_keeps_the_preset(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    request = ("go [[write@test_writer:test_a.py:assert 0]] [[append@coder:a.py:x]] "
               f"[[fail_once@coder:boom]] {APPROVE}")
    first = runner.invoke(app, ["run", "--preset", "tdd", request], env=WIDE)
    assert first.exit_code == 1  # coder failed once
    state = state_of(project)
    assert state["preset"] == "tdd"
    assert [s["name"] for s in state["stages"]] == [
        "planner", "test_writer", "baseline", "coder", "tester", "reviewer"
    ]
    assert set(state["enabled_stages"]) >= {"test_writer", "baseline", "tester"}

    resumed = runner.invoke(app, ["resume", state["run_id"]], env=WIDE)  # no flags retyped
    assert resumed.exit_code == 0, resumed.output
    stages = {s["name"]: s["status"] for s in state_of(project)["stages"]}
    assert stages["tester"] == "succeeded" and stages["test_writer"] == "succeeded"
    tests_md = (run_dir(project) / "artifacts" / "tests.md").read_text(encoding="utf-8")
    assert tests_md  # the test writer's summary reached disk


def test_unknown_preset_is_a_usage_error(tmp_path, monkeypatch, fake_registry) -> None:
    make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["run", "--preset", "nope", "x"], env=WIDE)
    assert result.exit_code == 2
    assert "unknown preset 'nope'" in result.output and "quick" in result.output


def test_presets_command_lists_builtins(tmp_path, monkeypatch, fake_registry) -> None:
    make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["presets"], env=WIDE)
    assert result.exit_code == 0
    assert "quick" in result.output and "tdd" in result.output and "test_writer" in result.output


# -- ADR-039: pause after a stage ---------------------------------------------------


def test_pause_after_planner_then_resume_with_edited_plan(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    result = runner.invoke(
        app, ["run", "--pause-after", "planner", f"go [[write@coder:a.py:x]] {APPROVE}"],
        env=WIDE,
    )
    assert result.exit_code == 0, result.output
    assert "run paused after 'planner'" in result.output
    assert "batonai resume" in result.output
    state = state_of(project)
    assert state["status"] == "paused"

    (run_dir(project) / "artifacts" / "plan.md").write_text("MY EDITED PLAN", encoding="utf-8")
    listed = runner.invoke(app, ["runs", "list"], env=WIDE)
    assert "paused" in listed.output
    resumed = runner.invoke(app, ["resume", state["run_id"]], env=WIDE)
    assert resumed.exit_code == 0, resumed.output
    coder_prompt = next((run_dir(project) / "prompts").glob("*-coder.md")).read_text(
        encoding="utf-8")
    assert "MY EDITED PLAN" in coder_prompt


def test_pause_after_a_stage_that_will_not_run_is_refused(
    tmp_path, monkeypatch, fake_registry
) -> None:
    make_project(tmp_path, monkeypatch)
    off = runner.invoke(app, ["run", "--pause-after", "tester", "x"], env=WIDE)
    assert off.exit_code == 2 and "not an enabled stage" in off.output
    last = runner.invoke(app, ["run", "--pause-after", "reviewer", "x"], env=WIDE)
    assert last.exit_code == 2 and "last stage" in last.output


# -- ADR-043: quota fallback ---------------------------------------------------------


def test_coder_out_of_quota_falls_back_to_the_next_provider(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    config = project / ".ai" / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "  coder: {provider: fake}\n", "  coder: {provider: fake, fallback: [fake_alt]}\n"
    ), encoding="utf-8")
    request = (f"go [[fail_once@coder:Claude AI usage limit reached]] [[write@coder:a.py:x]] "
               f"{APPROVE}")
    result = runner.invoke(app, ["run", request], env=WIDE)
    assert result.exit_code == 0, result.output
    assert "fake is out of quota — retrying on fake_alt" in result.output
    coder = next(s for s in state_of(project)["stages"] if s["name"] == "coder")
    assert coder["provider"] == "fake_alt" and coder["status"] == "succeeded"
    assert coder["fallback_from"] == "fake"  # the record says what really happened
    shown = runner.invoke(app, ["runs", "show", state_of(project)["run_id"]], env=WIDE)
    assert "fallback from fake" in shown.output


# -- ADR-041: judge findings; export; html ---------------------------------------------


def test_judge_export_and_html(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    assert runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"]).exit_code == 0

    judged = runner.invoke(app, ["runs", "judge", "--real", "F2", "--false", "f1"], env=WIDE)
    assert judged.exit_code == 0, judged.output
    assert "1 real, 1 not" in judged.output
    bad = runner.invoke(app, ["runs", "judge", "--real", "F9"], env=WIDE)
    assert bad.exit_code == 2 and "F9" in bad.output

    exported = runner.invoke(app, ["runs", "export", "--format", "json"])
    row = json.loads(exported.output)[0]
    assert (row["findings_real"], row["findings_judged"]) == (1, 2)
    assert row["findings"] == {"blocker": 0, "major": 1, "minor": 1}

    run_id = run_dir(project).name
    shown = runner.invoke(app, ["runs", "show", run_id, "--html"], env=WIDE)
    assert shown.exit_code == 0, shown.output
    page = (run_dir(project) / "report.html").read_text(encoding="utf-8")
    assert "Your judgement of the findings" in page and "not real" in page


# -- ADR-042: lessons ------------------------------------------------------------------


def test_learn_adds_a_lesson_every_stage_then_reads(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    added = runner.invoke(app, ["learn", "Validate every user input at the boundary"])
    assert added.exit_code == 0 and "kept" in added.output
    again = runner.invoke(app, ["learn", "validate every user input at the boundary"])
    assert "already" in again.output
    listed = runner.invoke(app, ["learn", "--list"])
    assert "Validate every user input" in listed.output

    assert runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"]).exit_code == 0
    for prompt in (run_dir(project) / "prompts").glob("*.md"):
        assert "Validate every user input at the boundary" in prompt.read_text(encoding="utf-8")


# -- ADR-044: usage ledger -----------------------------------------------------------


def test_usage_reports_calls_per_provider(tmp_path, monkeypatch, fake_registry) -> None:
    make_project(tmp_path, monkeypatch)
    assert runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"]).exit_code == 0
    as_json = runner.invoke(app, ["usage", "--format", "json"])
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.output)
    assert data["last 5 h"]["fake"]["calls"] == 3  # planner, coder, reviewer
    assert data["last 5 h"]["fake"]["unmeasured_calls"] == 3  # the fake reports no tokens
    table = runner.invoke(app, ["usage", "--here"], env=WIDE)
    assert "usage by quota pool" in table.output and "fake" in table.output


def test_resume_skips_remembered_roles_that_no_longer_exist(
    tmp_path, monkeypatch, fake_registry
) -> None:
    project = make_project(tmp_path, monkeypatch)
    config = project / ".ai" / "config.yaml"
    auditor = "  auditor: {provider: fake}\n"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "  reviewer: {provider: fake}\n", "  reviewer: {provider: fake}\n" + auditor
    ).replace("reviewer]", "reviewer, auditor]"), encoding="utf-8")
    first = runner.invoke(app, ["run", "go [[fail@auditor:no]] [[write@coder:a.py:x]]"], env=WIDE)
    assert first.exit_code == 1
    run_id = state_of(project)["run_id"]
    # the custom role is removed from the config afterwards
    config.write_text(config.read_text(encoding="utf-8").replace(
        "  auditor: {provider: fake}\n", "").replace("reviewer, auditor]", "reviewer]"),
        encoding="utf-8")
    resumed = runner.invoke(app, ["resume", run_id], env=WIDE)
    assert resumed.exit_code == 2
    assert "pipeline configuration changed" in resumed.output  # not a validation error


def test_a_paused_run_keeps_its_one_fix_pass_when_resumed(
    tmp_path, monkeypatch, fake_registry
) -> None:
    """Review finding: `--fix-loop` was lost across `--pause-after` + `resume`."""
    project = make_project(tmp_path, monkeypatch)
    request = ("go [[append@coder:a.py:x]] "
               "[[output@reviewer:**Verdict** — NEEDS WORK\n\n**Findings**\nF1 · blocker · a.py]]")
    first = runner.invoke(app, ["run", "--fix-loop", "--pause-after", "planner", request], env=WIDE)
    assert first.exit_code == 0, first.output
    state = state_of(project)
    assert state["status"] == "paused" and state["fix_loop"] is True

    resumed = runner.invoke(app, ["resume", state["run_id"]], env=WIDE)
    assert resumed.exit_code == 0, resumed.output
    assert "running one fix pass" in resumed.output
    assert state_of(project)["fix_passes"] == 1

    # a later resume of the same run never buys a second pass
    again = runner.invoke(app, ["resume", state["run_id"], "--from", "reviewer"], env=WIDE)
    assert "running one fix pass" not in again.output
    assert state_of(project)["fix_passes"] == 1


def test_editor_that_cannot_start_falls_back_to_the_system_opener(monkeypatch, tmp_path) -> None:
    from ai_orchestrator.cli.commands import run as run_cmd

    opened = []
    monkeypatch.setenv("EDITOR", '"/no/such/editor" --wait')
    monkeypatch.delenv("VISUAL", raising=False)
    # the system opener itself is platform-specific (os.startfile on Windows,
    # typer.launch elsewhere) — stub the seam, not one platform's mechanism
    monkeypatch.setattr(run_cmd, "open_with_system", lambda path: opened.append(path) or True)
    monkeypatch.setattr(run_cmd.typer, "prompt", lambda *a, **k: "")
    target = tmp_path / "plan.md"
    target.write_text("p", encoding="utf-8")
    run_cmd._edit(target)
    assert opened == [target]


def test_open_with_system_uses_startfile_on_windows(monkeypatch, tmp_path) -> None:
    """Windows review: typer.launch shells out to cmd.exe's `start`, which is not
    a program — on Windows the opener must use os.startfile."""
    from ai_orchestrator.cli import opener

    calls = []
    monkeypatch.setattr(opener.os, "name", "nt")
    monkeypatch.setattr(opener.os, "startfile", lambda p: calls.append(p), raising=False)
    monkeypatch.setattr(opener.typer, "launch", lambda p: calls.append(("launch", p)) or 0)
    assert opener.open_with_system(tmp_path / "x.md") is True
    assert calls == [str(tmp_path / "x.md")]


def test_run_header_names_the_provider_of_each_stage(tmp_path, monkeypatch, fake_registry) -> None:
    """Found live: Rich read `planner[codex]` as a style tag, so the header
    never showed which provider runs which stage."""
    make_project(tmp_path, monkeypatch)
    result = runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"], env=WIDE)
    assert "planner[fake] → baseline[testrunner] (off) → coder[fake]" in result.output


def test_batons_own_files_never_make_the_tree_dirty(tmp_path, monkeypatch, fake_registry) -> None:
    """Found live: an uncommitted `.ai/` (right after `batonai init`) or a
    `__pycache__/` triggered "working tree is not clean" — though neither ever
    reaches the reviewer's diff."""
    project = make_project(tmp_path, monkeypatch)
    subprocess.run(["git", "rm", "-rq", "--cached", ".ai"], cwd=project, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "u"],
                   cwd=project, check=True)
    (project / "__pycache__").mkdir()
    (project / "__pycache__" / "x.pyc").write_bytes(b"\0")
    quiet = runner.invoke(app, ["run", f"go [[write@coder:a.py:x]] {APPROVE}"], env=WIDE)
    assert quiet.exit_code == 0, quiet.output
    assert "not clean" not in quiet.output

    (project / "mine.txt").write_text("the user's own edit", encoding="utf-8")
    warned = runner.invoke(app, ["run", f"go [[write@coder:b.py:x]] {APPROVE}"], env=WIDE)
    assert "not clean" in warned.output


# -- final pre-PR review ----------------------------------------------------------------


def test_fix_pass_survives_a_failure_after_the_reviewer(
    tmp_path, monkeypatch, fake_registry
) -> None:
    """The fix pass was skipped when the resume started *after* the reviewer
    (here: the publisher failed once after a NEEDS WORK review)."""
    project = make_project(
        tmp_path, monkeypatch, extra_roles="  publisher: {provider: fake, enabled: true}\n",
        stages="[planner, coder, reviewer, publisher]",
    )
    request = ("go [[append@coder:a.py:x]] [[fail_once@publisher:boom]] "
               "[[output@reviewer:**Verdict** — NEEDS WORK\n\n**Findings**\nF1 · blocker · a.py]]")
    first = runner.invoke(app, ["run", "--fix-loop", request], env=WIDE)
    assert first.exit_code == 1  # the publisher failed; no fix pass on a failed run
    run_id = state_of(project)["run_id"]
    resumed = runner.invoke(app, ["resume", run_id], env=WIDE)
    assert "running one fix pass" in resumed.output, resumed.output
    assert state_of(project)["fix_passes"] == 1


def test_revise_refuses_a_paused_run(tmp_path, monkeypatch, fake_registry) -> None:
    project = make_project(tmp_path, monkeypatch)
    runner.invoke(app, ["run", "--with-tester", "--pause-after", "planner", "go"], env=WIDE)
    run_id = state_of(project)["run_id"]
    result = runner.invoke(app, ["revise", "do it differently"], env=WIDE)
    assert result.exit_code == 2
    assert f"batonai resume {run_id}" in result.output
    assert state_of(project)["status"] == "paused"  # untouched


def test_markup_like_text_in_a_request_never_crashes(tmp_path, monkeypatch, fake_registry) -> None:
    """`[/]` in a request (or in a review folded into it by a fix pass) is Rich
    markup syntax; printed unescaped it raised MarkupError."""
    make_project(tmp_path, monkeypatch)
    request = "fix the [/] parser [bold] [[fail@coder:nope]]"
    first = runner.invoke(app, ["run", request], env=WIDE)
    assert first.exit_code == 1 and "MarkupError" not in repr(first.exception)
    run_id = next(iter(sorted((Path.cwd() / ".ai" / "runs").iterdir()))).name
    for args in (["runs", "show", run_id], ["runs", "list"], ["resume", run_id]):
        result = runner.invoke(app, args, env=WIDE)
        assert result.exception is None or isinstance(result.exception, SystemExit), args
        assert "[/]" in result.output


def test_a_green_baseline_in_a_test_first_run_is_not_called_expected() -> None:
    from ai_orchestrator.cli.render import _tests_line

    assert "expected" in _tests_line("FAILED", "PASSED", tests_first=True)
    assert "expected" not in _tests_line("PASSED", "PASSED", tests_first=True)
    assert "expected" not in _tests_line("FAILED", "PASSED", tests_first=False)
