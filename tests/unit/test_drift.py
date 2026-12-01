"""ADR-038: plan ↔ diff drift — a mechanical pointer for the Reviewer."""

from pathlib import Path

from ai_orchestrator.core.drift import changed_paths, drift_counts, drift_report, planned_paths

PATCH = (
    "diff --git a/lib/settings/toggle.dart b/lib/settings/toggle.dart\n+x\n"
    "diff --git a/test/toggle_test.dart b/test/toggle_test.dart\nnew file mode 100644\n+y\n"
)


def test_changed_paths_from_diff_headers() -> None:
    assert changed_paths(PATCH) == ["lib/settings/toggle.dart", "test/toggle_test.dart"]


def test_planned_paths_keeps_files_and_drops_identifiers(tmp_path: Path) -> None:
    (tmp_path / "pubspec.yaml").write_text("x", encoding="utf-8")
    plan = (
        "1. Edit `lib/settings/toggle.dart` and `pubspec.yaml` (add `local_auth`).\n"
        "2. Set `pipeline.fix_loop` and call `os.path.join()`; e.g. see docs.\n"
        "3. Create lib/settings/new_screen.dart, run `flutter test`.\n"
    )
    found = planned_paths(plan, tmp_path)
    assert found == ["lib/settings/toggle.dart", "pubspec.yaml", "lib/settings/new_screen.dart"]


def test_drift_report_lists_both_directions(tmp_path: Path) -> None:
    plan = "Steps: change `lib/settings/toggle.dart` and `lib/main.dart`."
    report = drift_report(plan, PATCH, tmp_path)
    assert "planned paths changed: 1 of 2" in report
    assert "**planned but not changed** (1)" in report and "`lib/main.dart`" in report
    assert "**changed but not in the plan** (1)" in report and "`test/toggle_test.dart`" in report
    assert drift_counts(report) == (1, 1)


def test_basename_and_directory_mentions_match(tmp_path: Path) -> None:
    (tmp_path / "test").mkdir()
    plan = "Edit `toggle.dart`; add tests under `test/`."
    report = drift_report(plan, PATCH, tmp_path)
    assert "no drift" in report
    assert drift_counts(report) == (0, 0)


def test_plan_without_paths_says_so() -> None:
    report = drift_report("Make it faster.", PATCH)
    assert "nothing to compare" in report
    assert drift_counts(report) is None
