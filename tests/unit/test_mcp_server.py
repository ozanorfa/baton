"""ADR-047: baton as an MCP server — the protocol surface and the read-only tools."""

import io
import json
import subprocess
from pathlib import Path

from ai_orchestrator import mcp_server
from ai_orchestrator.core.models import RunStatus, StageResult, StageStatus
from ai_orchestrator.core.run_manager import RunManager


def ask(message: dict, tmp_path: Path) -> dict | None:
    return mcp_server.handle({"jsonrpc": "2.0", **message}, tmp_path)


def test_initialize_negotiates_the_protocol_version(tmp_path: Path) -> None:
    reply = ask({"id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-03-26", "capabilities": {}}}, tmp_path)
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert reply["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert reply["result"]["serverInfo"]["name"] == "batonai"
    unknown = ask({"id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}},
                  tmp_path)
    assert unknown["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSIONS[0]


def test_notifications_get_no_reply_and_unknown_methods_an_error(tmp_path: Path) -> None:
    assert ask({"method": "notifications/initialized"}, tmp_path) is None
    assert ask({"id": 3, "method": "ping"}, tmp_path)["result"] == {}
    assert ask({"id": 4, "method": "resources/list"}, tmp_path)["error"]["code"] == -32601


def test_tools_list_has_schemas(tmp_path: Path) -> None:
    tools = ask({"id": 5, "method": "tools/list"}, tmp_path)["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"baton_review", "baton_run", "baton_runs", "baton_show_run", "baton_usage"}
    run_tool = next(t for t in tools if t["name"] == "baton_run")
    assert run_tool["inputSchema"]["required"] == ["request"]


def test_read_only_tools_answer_from_run_history(tmp_path: Path) -> None:
    manager = RunManager(tmp_path)
    state = manager.create_run("add a toggle", [])
    state.stages = [StageResult(name="reviewer", role="reviewer", status=StageStatus.SUCCEEDED)]
    state.status = RunStatus.SUCCEEDED
    manager.save(state)
    manager.save_artifact(state, "review.md", "**Verdict** — APPROVE\n\n**Findings**\nNone")

    def call(name: str, arguments: dict) -> dict:
        return ask({"id": 9, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}}, tmp_path)["result"]

    shown = call("baton_show_run", {})
    assert not shown["isError"] and "verdict: APPROVE" in shown["content"][0]["text"]
    listed = json.loads(call("baton_runs", {})["content"][0]["text"])
    assert listed[0]["run_id"] == state.run_id and listed[0]["verdict"] == "APPROVE"
    missing = call("baton_show_run", {"run_id": "nope"})
    assert missing["isError"]
    bad_dir = call("baton_runs", {"project_dir": str(tmp_path / "absent")})
    assert bad_dir["isError"] and "not a directory" in bad_dir["content"][0]["text"]
    assert call("baton_run", {"request": "  "})["isError"]


def test_review_tool_on_a_clean_repo_says_so(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    result = mcp_server.call_tool("baton_review", {}, tmp_path)
    assert "nothing to review" in result


def test_serve_loop_reads_lines_and_survives_garbage(tmp_path: Path) -> None:
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"ping"}\nnot json\n\n'
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n[1,2]\n'
    )
    stdout = io.StringIO()
    mcp_server.serve(stdin, stdout, tmp_path)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert replies[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert replies[1]["error"]["code"] == -32700
    assert replies[2]["error"]["code"] == -32600
    assert len(replies) == 3  # the notification got no reply


def test_malformed_params_never_take_the_server_down(tmp_path: Path) -> None:
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize","params":[1,2]}\n'
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"baton_runs",'
        '"arguments":"oops"}}\n'
        '{"jsonrpc":"2.0","id":3,"method":"ping"}\n'
    )
    stdout = io.StringIO()
    mcp_server.serve(stdin, stdout, tmp_path)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert replies[0]["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSIONS[0]
    assert replies[2]["result"] == {}
