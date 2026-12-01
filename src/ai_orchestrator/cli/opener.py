"""Opening a file for the user, on every platform.

`typer.launch` shells out to `start` on Windows, which is a cmd.exe built-in,
not a program — the call fails and returns 127 silently. Windows gets
`os.startfile`; everyone gets a command split the platform's way and resolved
on PATH, so `code --wait` finds `code.cmd` (ADR-035).
"""

import os
import shlex
import subprocess
import webbrowser
from pathlib import Path

import typer

from ai_orchestrator.transport.headless import resolve_executable


def split_command(command: str) -> list[str]:
    """A user-typed command line as argv: Windows backslashes kept, the quotes
    around `"C:\\Program Files\\…"` removed, argv[0] resolved on PATH."""
    argv = [part.strip('"') for part in shlex.split(command, posix=os.name != "nt")]
    if argv:
        argv[0] = resolve_executable(argv[0])
    return argv


def open_with_system(path: Path) -> bool:
    """Open a file in its default application. False if that failed."""
    try:
        if os.name == "nt":
            os.startfile(str(path))  # noqa: S606 — a file the user asked to open
            return True
        return typer.launch(str(path)) == 0
    except OSError:
        return False


def open_in_browser(path: Path) -> bool:
    return webbrowser.open(path.resolve().as_uri())


def edit_file(path: Path, editor: str | None) -> str | None:
    """Edit `path` and return None, or return why it could not be opened.

    With an editor command it blocks until the editor exits (like git);
    without one the system default app opens it and the caller must wait."""
    if editor:
        try:
            subprocess.run([*split_command(editor), str(path)], check=False)
            return None
        except OSError as exc:
            return f"could not start the editor {editor!r} ({exc})"
    return None if open_with_system(path) else "no application could open the file"
