"""Windows review: commands typed by users resolved like the transport does;
usage --here independent of how a project's path was spelled."""

import json
import os
import sys
from pathlib import Path

from typer.testing import CliRunner

from ai_orchestrator.cli.app import app
from ai_orchestrator.cli.opener import split_command
from ai_orchestrator.core import ledger


def test_split_command_resolves_the_program_and_strips_quotes() -> None:
    argv = split_command(f'"{sys.executable}" --wait')
    assert argv == [sys.executable, "--wait"] or Path(argv[0]).resolve() == Path(
        sys.executable).resolve()
    assert argv[1] == "--wait"
    assert split_command("definitely-not-a-program-xyz -a")[0] == "definitely-not-a-program-xyz"


def test_usage_here_matches_the_project_however_its_path_was_spelled(
    tmp_path: Path, monkeypatch
) -> None:
    real = tmp_path / "project"
    real.mkdir()
    alias = tmp_path / "alias"
    if os.name != "nt":  # creating symlinks needs privileges on Windows
        os.symlink(real, alias, target_is_directory=True)
    spelled = alias if alias.exists() else real
    ledger._append([ledger.Entry(ts=ledger.datetime.now(ledger.UTC).isoformat(),
                                 project=str(spelled), provider="codex", kind="review",
                                 input_tokens=10, output_tokens=1)])
    monkeypatch.chdir(real)
    out = CliRunner().invoke(app, ["usage", "--here", "--format", "json"])
    assert json.loads(out.output)["last 5 h"]["codex"]["calls"] == 1
