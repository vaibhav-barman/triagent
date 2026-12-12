"""LangGraph StateGraph assembly, HITL execution gate, MCP loading, and checkpointer factory."""

import os
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from app.agents.guardrails import make_guardrail_check_node, make_input_guard_node
from app.agents.specialists import (
    MUTATING_ALLOWED_TOOLS,
    ToolRegistry,
    make_diagnostics_specialist_node,
    make_research_specialist_node,
)
from app.agents.state import MutationProposal, TriagentState
from app.agents.supervisor import make_final_reporter_node, make_supervisor_planner_node
from app.core.config import Settings
from app.core.events import TaskEventBus
from app.core.llm_router import LLMRouter
from app.core.security import compute_args_hash, sanitize_tool_output

logger = structlog.get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@asynccontextmanager
async def create_checkpointer(settings: Settings) -> AsyncGenerator[BaseCheckpointSaver]:
    """Instantiate the explicitly configured checkpointer without ever falling back silently."""
    if settings.checkpointer == "postgres":
        async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
            await saver.setup()
            logger.info("checkpointer_initialized", backend="postgres")
            yield saver
        return

    if settings.checkpointer == "sqlite":
        async with AsyncSqliteSaver.from_conn_string(settings.sqlite_checkpoint_path) as saver:
            await saver.setup()
            logger.info(
                "checkpointer_initialized",
                backend="sqlite",
                path=settings.sqlite_checkpoint_path,
            )
            yield saver
        return

    raise ValueError(
        f"Unsupported CHECKPOINTER value: {settings.checkpointer!r}. "
        "Expected 'postgres' or 'sqlite'."
    )


async def load_mcp_tool_registry(
    exit_stack: AsyncExitStack,
    *,
    env: dict[str, str] | None = None,
) -> ToolRegistry:
    """Start all three MCP stdio servers and load them into a least-privilege registry."""
    subprocess_env = dict(os.environ)
    if env:
        subprocess_env.update(env)

    connections = {
        "runbook_rag": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(PROJECT_ROOT / "mcp_servers" / "runbook_rag_server.py")],
            "env": subprocess_env,
            "cwd": str(PROJECT_ROOT),
        },
        "repo_inspector": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(PROJECT_ROOT / "mcp_servers" / "repo_inspector_server.py")],
            "env": subprocess_env,
            "cwd": str(PROJECT_ROOT),
        },
        "incident_ops": {
            "transport": "stdio",
            "command": sys.executable,
            "args": [str(PROJECT_ROOT / "mcp_servers" / "incident_ops_server.py")],
            "env": subprocess_env,
            "cwd": str(PROJECT_ROOT),
        },
    }

    client = MultiServerMCPClient(connections=connections)
    all_tools = []
    for server_name in ("runbook_rag", "repo_inspector", "incident_ops"):
        session = await exit_stack.enter_async_context(client.session(server_name))
        server_tools = await load_mcp_tools(session, server_name=server_name)
        all_tools.extend(server_tools)

    registry = ToolRegistry.from_tools(all_tools)
    logger.info(
        "mcp_tools_loaded",
        research_tools=[t.name for t in registry.research_tools],
        diagnostics_tools=[t.name for t in registry.diagnostics_tools],
        mutating_tools=sorted(registry.mutating_tools.keys()),
    )
    return registry


def make_execute_mutating_tool_node(
    registry: ToolRegistry,
    event_bus: TaskEventBus | None = None,
) -> Callable[[TriagentState], Awaitable[dict[str, Any]]]:
    """Build execute_mutating_tool, which requires an explicit approval_decision before running."""

    async def execute_mutating_tool(state: TriagentState) -> dict[str, Any]:
        task_id = state["task_id"]
        decision = state.get("approval_decision")

        # Strict HITL safety invariant: missing or non-boolean decision ALWAYS raises
        if (
            not isinstance(decision, dict)
            or "approved" not in decision
            or not isinstance(decision["approved"], bool)
        ):
            raise PermissionError(
                "Missing or invalid approval_decision: mutating tools cannot run without "
                "explicit human approval."
            )

        pending = state.get("pending_mutating_call")
        if not isinstance(pending, dict):
            raise ValueError("execute_mutating_tool invoked with no pending_mutating_call.")

        proposal = MutationProposal.model_validate(pending)
        if proposal.tool_name not in MUTATING_ALLOWED_TOOLS:
            raise PermissionError(f"Tool '{proposal.tool_name}' is not an allowed mutating tool.")

        approved: bool = decision["approved"]
        reviewer_note = str(decision.get("reviewer_note", "")).strip()

        if not approved:
            rejection_record = {
                "tool": proposal.tool_name,
                "arguments": proposal.arguments,
                "rationale": proposal.rationale,
                "reviewer_note": reviewer_note or "Rejected by human reviewer.",
            }
            logger.info(
                "mutating_tool_rejected",
                task_id=task_id,
                node="execute_mutating_tool",
                tool_name=proposal.tool_name,
                reviewer_note=rejection_record["reviewer_note"],
            )
            return {
                "pending_mutating_call": None,
                "approval_decision": None,
                "actions_rejected": [rejection_record],
                "step_count": state.get("step_count", 0) + 1,
                "messages": [
                    HumanMessage(
                        content=(
                            f"Human reviewer REJECTED proposed mutation '{proposal.tool_name}'. "
                            f"Reviewer note: {rejection_record['reviewer_note']}. "
                            "Do NOT execute this mutation; revise your plan accordingly."
                        )
                    )
                ],
            }

        # approved is True -> execute the validated mutating MCP tool
        if proposal.tool_name not in registry.mutating_tools:
            raise RuntimeError(f"Mutating tool '{proposal.tool_name}' is not registered.")

        tool_obj = registry.mutating_tools[proposal.tool_name]
        args_hash = compute_args_hash(proposal.tool_name, proposal.arguments)

        if event_bus is not None:
            await event_bus.publish(
                task_id,
                "tool_called",
                {
                    "node": "execute_mutating_tool",
                    "tool": proposal.tool_name,
                    "args_hash": args_hash,
                    "approved": True,
                },
            )

        started = time.perf_counter()
        raw_result = await tool_obj.ainvoke(proposal.arguments)
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        sanitized = sanitize_tool_output(raw_result)

        logger.info(
            "mutating_tool_executed",
            task_id=task_id,
            node="execute_mutating_tool",
            tool_name=proposal.tool_name,
            args_hash=args_hash,
            latency_ms=latency_ms,
        )

        if event_bus is not None:
            await event_bus.publish(
                task_id,
                "tool_result",
                {
                    "node": "execute_mutating_tool",
                    "tool": proposal.tool_name,
                    "args_hash": args_hash,
                    "latency_ms": latency_ms,
                    "preview": sanitized[:300],
                },
            )

        action_record = {
            "tool": proposal.tool_name,
            "arguments": proposal.arguments,
            "args_hash": args_hash,
            "reviewer_note": reviewer_note,
            "result": sanitized,
        }
        return {
            "pending_mutating_call": None,
            "approval_decision": None,
            "evidence": [
                {
                    "source": "execute_mutating_tool",
                    "tool": proposal.tool_name,
                    "args_hash": args_hash,
                    "output": sanitized,
                }
            ],
            "actions_taken": [action_record],
            "tool_history": [{"tool": proposal.tool_name, "args_hash": args_hash}],
            "step_count": state.get("step_count", 0) + 1,
            "messages": [
                SystemMessage(
                    content=(
                        f"Approved mutation '{proposal.tool_name}' executed successfully.\n"
                        f"{sanitized}"
                    )
                )
            ],
        }

    return execute_mutating_tool


def _route_after_input_guard(state: TriagentState) -> str:
    return END if state.get("guard_rejected") else "supervisor_planner"


def _route_after_supervisor(state: TriagentState) -> str:
    action = state.get("next_action", "finish")
    if action == "research":
        return "research_specialist"
    if action == "diagnose":
        return "diagnostics_specialist"
    if action == "propose_mutation":
        return "execute_mutating_tool"
    return "final_reporter"


def _route_after_guardrail_check(state: TriagentState) -> str:
    if state.get("step_cap_hit") or state.get("next_action") == "finish":
        return "final_reporter"
    return "supervisor_planner"


def build_graph(
    *,
    registry: ToolRegistry,
    llm_router: LLMRouter,
    checkpointer: BaseCheckpointSaver,
    max_steps: int = 10,
    event_bus: TaskEventBus | None = None,
) -> CompiledStateGraph:
    """Compile Triagent StateGraph with interrupt_before=['execute_mutating_tool']."""
    builder = StateGraph(TriagentState)

    builder.add_node("input_guard", make_input_guard_node(llm_router, event_bus))
    builder.add_node("supervisor_planner", make_supervisor_planner_node(llm_router, event_bus))
    builder.add_node(
        "research_specialist",
        make_research_specialist_node(registry, llm_router, event_bus),
    )
    builder.add_node(
        "diagnostics_specialist",
        make_diagnostics_specialist_node(registry, llm_router, event_bus),
    )
    builder.add_node("guardrail_check", make_guardrail_check_node(max_steps, event_bus))
    builder.add_node(
        "execute_mutating_tool",
        make_execute_mutating_tool_node(registry, event_bus),
    )
    builder.add_node("final_reporter", make_final_reporter_node(llm_router, event_bus))

    builder.add_edge(START, "input_guard")
    builder.add_conditional_edges(
        "input_guard",
        _route_after_input_guard,
        {END: END, "supervisor_planner": "supervisor_planner"},
    )
    builder.add_conditional_edges(
        "supervisor_planner",
        _route_after_supervisor,
        {
            "research_specialist": "research_specialist",
            "diagnostics_specialist": "diagnostics_specialist",
            "execute_mutating_tool": "execute_mutating_tool",
            "final_reporter": "final_reporter",
        },
    )
    builder.add_edge("research_specialist", "guardrail_check")
    builder.add_edge("diagnostics_specialist", "guardrail_check")
    builder.add_edge("execute_mutating_tool", "guardrail_check")
    builder.add_conditional_edges(
        "guardrail_check",
        _route_after_guardrail_check,
        {
            "supervisor_planner": "supervisor_planner",
            "final_reporter": "final_reporter",
        },
    )
    builder.add_edge("final_reporter", END)

    return builder.compile(
        checkpointer=checkpointer,
        interrupt_before=["execute_mutating_tool"],
    )
