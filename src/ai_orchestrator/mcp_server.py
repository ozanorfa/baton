"""baton as an MCP server over stdio (ADR-047) — `batonai mcp`.

Lets a coding agent you are already talking to (Claude Code, Codex, any MCP
client) call baton as a tool: "have the other model review my diff", "run the
pipeline on this", "what did the last run find". Zero dependencies: the
protocol is JSON-RPC 2.0, one message per line, and this server needs only
`initialize`, `tools/list` and `tools/call`.

stdout is the protocol channel and nothing else may write to it, so the real
stdout is captured once and `sys.stdout` is pointed at stderr for everything
else; the pipeline itself runs as a child `batonai` process whose output is
captured and returned as the tool result.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, TextIO

from ai_orchestrator import __version__

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

INSTRUCTIONS = (
    "baton routes coding work between different AI models. Use baton_review to get "
    "a second model's review of the uncommitted changes in a project; baton_run to run "
    "the full planner → coder → reviewer pipeline on a request (slow: minutes); "
    "baton_runs / baton_show_run to read past runs; baton_usage for quota spent per provider."
)

_PROJECT = {
    "type": "string",
    "description": "Absolute path of the project (git repository). Default: the server's "
    "working directory.",
}
TOOLS: list[dict[str, Any]] = [
    {
        "name": "baton_review",
        "description": "Have baton's configured Reviewer (by default a different model than "
        "the one writing code) review the project's uncommitted changes. Read-only. Returns "
        "the review: verdict, findings with severity, suggestions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "focus": {"type": "string", "description": "Optional focus, e.g. 'security'."},
                "project_dir": _PROJECT,
            },
        },
    },
    {
        "name": "baton_run",
        "description": "Run baton's pipeline (planner → coder → reviewer, as configured) on a "
        "request. Edits files in the project; never commits. Takes minutes. Returns the run "
        "summary and the review.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request": {"type": "string", "description": "What to build or change."},
                "preset": {"type": "string", "description": "Optional preset, e.g. quick, tdd."},
                "with_tester": {"type": "boolean", "description": "Run the project's tests."},
                "fix_loop": {"type": "boolean", "description": "One fix pass on NEEDS WORK."},
                "project_dir": _PROJECT,
            },
            "required": ["request"],
        },
    },
    {
        "name": "baton_runs",
        "description": "List the project's baton runs with status, cost, verdict, findings "
        "and diff size (JSON).",
        "inputSchema": {"type": "object", "properties": {"project_dir": _PROJECT}},
    },
    {
        "name": "baton_show_run",
        "description": "One run's report and review (default: the latest run).",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}, "project_dir": _PROJECT},
        },
    },
    {
        "name": "baton_usage",
        "description": "Tokens and API-equivalent cost per provider over the last 5 h, 24 h "
        "and 7 days, across projects (JSON).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class ToolError(Exception):
    """A tool call that failed in a way the calling model should read."""


def _project(arguments: dict, default: Path) -> Path:
    path = Path(arguments.get("project_dir") or default).expanduser()
    if not path.is_dir():
        raise ToolError(f"project_dir {str(path)!r} is not a directory")
    return path


def _cli(project_dir: Path, *args: str, timeout_s: int | None = None) -> str:
    """Run `batonai <args>` as a child process; its output is the tool's text.

    No timeout by default: a pipeline is bounded by its own per-stage timeouts,
    and killing the child here would orphan the provider processes it started
    in their own sessions (and leave its run.json saying "running")."""
    env = {**os.environ, "COLUMNS": "120", "NO_COLOR": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "ai_orchestrator", *args], cwd=project_dir, env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", shell=False,
    )
    try:
        stdout, _ = proc.communicate(timeout=timeout_s)
    except BaseException:
        # The server is shutting down (the client closed it) or timed out:
        # SIGTERM lets the child batonai kill its own provider tree and record
        # the run as failed; SIGKILL would orphan both.
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise
    output = _ANSI.sub("", stdout).strip()
    if proc.returncode not in (0, 1):  # 1 = a stage failed: still a result worth reading
        raise ToolError(output or f"batonai exited with {proc.returncode}")
    return output


def _run_text(manager, run_id: str) -> str:
    from ai_orchestrator.core.reporter import build_report

    state = manager.load_run(run_id)
    report = build_report(state, manager)
    parts = [f"run {run_id} — {state.status.value}", f"request: {state.request}"]
    if report.verdict:
        parts.append(f"verdict: {report.verdict}")
    if report.tests_after:
        parts.append(f"tests: {report.tests_before or '—'} before → {report.tests_after} after")
    for name in ("review.md", "drift.md", "changes.md"):
        path = manager.artifacts_dir(run_id) / name
        if path.is_file():
            parts.append(f"\n## {name}\n\n{path.read_text(encoding='utf-8').strip()}")
    return "\n".join(parts)


def call_tool(name: str, arguments: dict, default_dir: Path) -> str:
    from ai_orchestrator.core.run_manager import RunManager

    if name == "baton_review":
        from ai_orchestrator.cli.commands.review import ReviewError, perform_review

        project = _project(arguments, default_dir)
        try:
            outcome = perform_review(project, arguments.get("focus"), kind="mcp")
        except ReviewError as exc:
            if exc.clean:
                return str(exc)
            raise ToolError(str(exc)) from exc
        if not outcome.result.success:
            raise ToolError(f"reviewer ({outcome.provider}) failed: {outcome.result.error}")
        return outcome.result.text

    if name == "baton_run":
        request = str(arguments.get("request") or "").strip()
        if not request:
            raise ToolError("request is required")
        project = _project(arguments, default_dir)
        args = ["run"]
        if arguments.get("preset"):
            args += ["--preset", str(arguments["preset"])]
        if arguments.get("with_tester"):
            args.append("--with-tester")
        if arguments.get("fix_loop"):
            args.append("--fix-loop")
        # `--` so a request that starts with "-" is never read as an option
        summary = _cli(project, *args, "--", request)
        manager = RunManager(project)
        latest = manager.latest_run_id()
        return summary + ("\n\n" + _run_text(manager, latest) if latest else "")

    if name == "baton_runs":
        from ai_orchestrator.cli.commands.runs import measure_run

        manager = RunManager(_project(arguments, default_dir))
        rows = [measure_run(manager, run_id) for run_id in manager.list_run_ids()]
        return json.dumps(rows, indent=2) if rows else "no runs in this project yet"

    if name == "baton_show_run":
        manager = RunManager(_project(arguments, default_dir))
        run_id = arguments.get("run_id") or manager.latest_run_id()
        if not run_id:
            return "no runs in this project yet"
        try:
            return _run_text(manager, run_id)
        except FileNotFoundError as exc:
            raise ToolError(str(exc)) from exc

    if name == "baton_usage":
        return _cli(default_dir, "usage", "--format", "json", timeout_s=60)

    raise ToolError(f"unknown tool {name!r}")


def _result(message_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, text: str) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


def handle(message: dict, default_dir: Path) -> dict | None:
    """One JSON-RPC message → its response (None for notifications)."""
    method = message.get("method")
    message_id = message.get("id")
    is_notification = "id" not in message
    params = message.get("params")
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(message_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "batonai", "version": __version__},
            "instructions": INSTRUCTIONS,
        })
    if is_notification:
        return None  # notifications/initialized, cancellations, …
    if method == "ping":
        return _result(message_id, {})
    if method == "tools/list":
        return _result(message_id, {"tools": TOOLS})
    if method == "tools/call":
        arguments = params.get("arguments")
        try:
            text = call_tool(
                str(params.get("name")), arguments if isinstance(arguments, dict) else {},
                default_dir,
            )
            return _result(message_id, {"content": [{"type": "text", "text": text}],
                                        "isError": False})
        except ToolError as exc:
            return _result(message_id, {"content": [{"type": "text", "text": str(exc)}],
                                        "isError": True})
        except Exception as exc:  # noqa: BLE001 — a tool must answer, not kill the server
            return _result(message_id, {
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                "isError": True,
            })
    return _error(message_id, -32601, f"method not found: {method}")


def serve(stdin: TextIO, stdout: TextIO, default_dir: Path) -> None:
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response: dict | None = _error(None, -32700, "parse error")
        else:
            if not isinstance(message, dict):
                response = _error(None, -32600, "invalid request")
            else:
                try:
                    response = handle(message, default_dir)
                except Exception as exc:  # noqa: BLE001 — one bad message must not end the server
                    response = _error(message.get("id"), -32603, f"internal error: {exc}")
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def main(default_dir: Path | None = None) -> None:
    # `batonai mcp` goes through app.main(), whose SIGTERM handler raises
    # KeyboardInterrupt — so a client stopping the server reaches _cli's cleanup.
    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # nothing but protocol messages may reach the real stdout
    serve(sys.stdin, protocol_out, default_dir or Path.cwd())
