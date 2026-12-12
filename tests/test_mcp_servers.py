"""Tests for all three standalone MCP stdio servers (direct + real stdio ClientSession)."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.core.security import PathTraversalError
from mcp_servers import incident_ops_server, repo_inspector_server, runbook_rag_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _extract_mcp_payload(call_result: Any) -> Any:
    """Parse JSON payload returned from an MCP ClientSession.call_tool result."""
    if call_result.isError:
        text = "\n".join(getattr(block, "text", str(block)) for block in call_result.content)
        raise RuntimeError(f"MCP tool error: {text}")

    structured = getattr(call_result, "structuredContent", None)
    if structured is not None:
        if isinstance(structured, dict) and "result" in structured and len(structured) == 1:
            return structured["result"]
        return structured

    blocks = [getattr(block, "text", "") for block in call_result.content]
    if len(blocks) == 1:
        return json.loads(blocks[0])
    return [json.loads(b) for b in blocks if b]


async def _run_stdio_session(
    script_rel_path: str,
    env: dict[str, str],
    callback: Any,
) -> Any:
    server_params = StdioServerParameters(
        command=sys.executable,
        args=[str(PROJECT_ROOT / script_rel_path)],
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            return await callback(session)


@pytest.mark.asyncio
async def test_runbook_rag_server_stdio_hybrid_rrf(mcp_env: dict[str, str]) -> None:
    """Verify runbook_rag_server over stdio performs hybrid Qdrant RRF search & service filters."""

    async def _exercise(session: ClientSession) -> None:
        tools_res = await session.list_tools()
        tools_by_name = {tool.name: tool for tool in tools_res.tools}
        assert set(tools_by_name.keys()) == {"search_runbooks", "search_past_incidents"}
        assert tools_by_name["search_runbooks"].annotations.readOnlyHint is True
        assert tools_by_name["search_past_incidents"].annotations.readOnlyHint is True

        rb_res = await session.call_tool(
            "search_runbooks",
            {"query": "QueuePool limit overflow idle in transaction", "service": "orders-api"},
        )
        runbooks = _extract_mcp_payload(rb_res)
        assert isinstance(runbooks, list) and len(runbooks) >= 1
        top = runbooks[0]
        assert top["doc_id"] == "RB-DB-001"
        assert top["service"] == "orders-api"
        assert all(key in top for key in ("doc_id", "title", "text", "score"))
        assert all(item["service"] == "orders-api" for item in runbooks)

        pm_res = await session.call_tool(
            "search_past_incidents",
            {
                "error_signature": (
                    "redis.exceptions.ResponseError: OOM command not allowed "
                    "when used memory > 'maxmemory'"
                )
            },
        )
        incidents = _extract_mcp_payload(pm_res)
        assert isinstance(incidents, list) and len(incidents) >= 1
        assert incidents[0]["doc_id"] == "PM-2025-029"
        assert all(key in incidents[0] for key in ("doc_id", "title", "text", "score"))

    await _run_stdio_session("mcp_servers/runbook_rag_server.py", mcp_env, _exercise)


@pytest.mark.asyncio
async def test_repo_inspector_server_stdio_and_security(
    mcp_env: dict[str, str],
    seeded_repos: Path,
    tmp_path: Path,
) -> None:
    """Verify repo_inspector_server commits, file reads, line caps, stacktraces, and traversal."""
    # Add a 260-line file inside orders-api to verify the 200-line cap
    long_file = seeded_repos / "orders-api" / "long_fixture.py"
    long_file.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 261)) + "\n")

    # Add a symlink escaping REPO_ROOT to verify symlink rejection
    secret_outside = tmp_path / "outside_secret.txt"
    secret_outside.write_text("TOP_SECRET_VALUE\n")
    escape_symlink = seeded_repos / "orders-api" / "escape_link.txt"
    escape_symlink.symlink_to(secret_outside)

    async def _exercise(session: ClientSession) -> None:
        tools_res = await session.list_tools()
        tools_by_name = {tool.name: tool for tool in tools_res.tools}
        assert set(tools_by_name.keys()) == {
            "get_recent_commits",
            "read_code_file",
            "parse_stacktrace",
        }
        assert all(t.annotations.readOnlyHint is True for t in tools_by_name.values())

        commits_res = await session.call_tool(
            "get_recent_commits",
            {"service": "orders-api", "limit": 5},
        )
        commits = _extract_mcp_payload(commits_res)
        assert len(commits) == 3
        assert "v2.21.0" in commits[0]["message"]
        assert all(k in commits[0] for k in ("sha", "author", "date", "message"))

        code_res = await session.call_tool(
            "read_code_file",
            {"file_path": "orders-api/src/db/pool.py", "start_line": 20, "end_line": 35},
        )
        code = _extract_mcp_payload(code_res)
        assert code["truncated"] is False
        assert "run_checkout_query" in code["content"]

        capped_res = await session.call_tool(
            "read_code_file",
            {"file_path": "orders-api/long_fixture.py", "start_line": 1, "end_line": 260},
        )
        capped = _extract_mcp_payload(capped_res)
        assert capped["truncated"] is True
        assert capped["end_line"] == 200
        assert len(capped["content"].splitlines()) == 200

        # Traversal attempts must fail over MCP
        traversal_res = await session.call_tool(
            "read_code_file",
            {"file_path": "../pyproject.toml", "start_line": 1, "end_line": 10},
        )
        assert traversal_res.isError is True

        abs_res = await session.call_tool(
            "read_code_file",
            {"file_path": "/etc/passwd", "start_line": 1, "end_line": 5},
        )
        assert abs_res.isError is True

        symlink_res = await session.call_tool(
            "read_code_file",
            {"file_path": "orders-api/escape_link.txt", "start_line": 1, "end_line": 5},
        )
        assert symlink_res.isError is True

        # Python stacktrace parsing
        py_tb = (
            "Traceback (most recent call last):\n"
            '  File "orders-api/src/orders/service.py", line 28, in submit_order\n'
            "    return pool.run_checkout_query(order_id)\n"
            '  File "orders-api/src/db/pool.py", line 31, in acquire_connection\n'
            '    raise TimeoutError("QueuePool limit reached")\n'
            "sqlalchemy.exc.TimeoutError: QueuePool limit reached"
        )
        py_parsed = _extract_mcp_payload(
            await session.call_tool("parse_stacktrace", {"stacktrace": py_tb})
        )
        assert py_parsed["language"] == "python"
        assert py_parsed["exception_type"] == "sqlalchemy.exc.TimeoutError"
        assert py_parsed["failing_file"] == "orders-api/src/db/pool.py"
        assert py_parsed["failing_line"] == 31
        assert py_parsed["root_frame"]["function"] == "acquire_connection"

        # Java stacktrace parsing (with Caused by chain)
        java_tb = (
            "com.triagent.auth.JwksFetchException: upstream reset\n"
            "\tat com.triagent.auth.JwksVerifier.refreshKeys(JwksVerifier.java:27)\n"
            "\tat com.triagent.auth.JwksVerifier.verifyToken(JwksVerifier.java:16)\n"
            "Caused by: java.net.SocketTimeoutException: Read timed out\n"
            "\tat com.triagent.auth.JwksVerifier.fetchRemoteJwks(JwksVerifier.java:36)"
        )
        java_parsed = _extract_mcp_payload(
            await session.call_tool("parse_stacktrace", {"stacktrace": java_tb})
        )
        assert java_parsed["language"] == "java"
        assert java_parsed["exception_type"] == "com.triagent.auth.JwksFetchException"
        assert java_parsed["root_cause_exception"] == "java.net.SocketTimeoutException"
        assert java_parsed["failing_file"] == "JwksVerifier.java"
        assert java_parsed["failing_line"] == 36
        assert java_parsed["root_frame"]["function"].endswith("fetchRemoteJwks")

    await _run_stdio_session("mcp_servers/repo_inspector_server.py", mcp_env, _exercise)


@pytest.mark.asyncio
async def test_incident_ops_server_stdio_read_and_validated_mutations(
    mcp_env: dict[str, str],
) -> None:
    """Verify incident_ops_server annotations, read tool, and Pydantic-validated mutating tools."""

    async def _exercise(session: ClientSession) -> None:
        tools_res = await session.list_tools()
        tools_by_name = {tool.name: tool for tool in tools_res.tools}
        assert set(tools_by_name.keys()) == {
            "get_incident_ticket",
            "update_incident_ticket",
            "create_remediation_pr",
        }
        assert tools_by_name["get_incident_ticket"].annotations.readOnlyHint is True
        assert tools_by_name["update_incident_ticket"].annotations.readOnlyHint is False
        assert tools_by_name["update_incident_ticket"].annotations.destructiveHint is True
        assert tools_by_name["create_remediation_pr"].annotations.readOnlyHint is False
        assert tools_by_name["create_remediation_pr"].annotations.destructiveHint is True

        # Read existing ticket
        ticket = _extract_mcp_payload(
            await session.call_tool("get_incident_ticket", {"ticket_id": "INC-1001"})
        )
        assert ticket["ticket_id"] == "INC-1001"
        assert ticket["service"] == "orders-api"
        assert ticket["status"] == "open"

        # Valid update
        updated = _extract_mcp_payload(
            await session.call_tool(
                "update_incident_ticket",
                {
                    "ticket_id": "INC-1001",
                    "status": "mitigated",
                    "root_cause_summary": "Unclosed DB session in orders-api/src/db/pool.py.",
                },
            )
        )
        assert updated["status"] == "mitigated"
        assert "pool.py" in updated["root_cause_summary"]

        # Reject invalid status enum
        bad_status = await session.call_tool(
            "update_incident_ticket",
            {
                "ticket_id": "INC-1001",
                "status": "super-invalid-status",
                "root_cause_summary": "Some valid summary text.",
            },
        )
        assert bad_status.isError is True

        # Reject non-existent ticket
        missing_ticket = await session.call_tool(
            "update_incident_ticket",
            {
                "ticket_id": "INC-9999",
                "status": "mitigated",
                "root_cause_summary": "Missing ticket check.",
            },
        )
        assert missing_ticket.isError is True

        # Valid draft PR creation
        draft_pr = _extract_mcp_payload(
            await session.call_tool(
                "create_remediation_pr",
                {
                    "service": "orders-api",
                    "branch_name": "fix/orders-db-pool-leak",
                    "patch_description": "Wrap acquire_connection in try/finally to prevent leaks.",
                },
            )
        )
        assert draft_pr["pr_id"].startswith("PR-")
        assert draft_pr["status"] == "draft"
        assert draft_pr["service"] == "orders-api"
        assert draft_pr["branch_name"] == "fix/orders-db-pool-leak"

        # Reject invalid branch name
        bad_branch = await session.call_tool(
            "create_remediation_pr",
            {
                "service": "orders-api",
                "branch_name": "fix/../../evil branch!",
                "patch_description": "Malicious branch name test.",
            },
        )
        assert bad_branch.isError is True

    await _run_stdio_session("mcp_servers/incident_ops_server.py", mcp_env, _exercise)


def test_direct_in_memory_mcp_tool_functions(mcp_env: dict[str, str]) -> None:
    """Direct in-process checks verifying helper functions match stdio behavior."""
    _ = mcp_env
    results = runbook_rag_server.search_runbooks("Redis maxmemory OOM", service="session-cache")
    assert results and results[0]["doc_id"] == "RB-REDIS-002"

    ticket = incident_ops_server.get_incident_ticket("INC-1002")
    assert ticket["service"] == "session-cache"

    with pytest.raises(PathTraversalError):
        repo_inspector_server.read_code_file("../../etc/passwd")
