"""Tests for durable HITL approval workflow, rejection plan revision, 409 guards, and spy proof."""

import asyncio
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.agents.graph import build_graph
from app.agents.specialists import ToolRegistry
from app.agents.state import (
    InputGuardVerdict,
    MutationProposal,
    SupervisorDecision,
    initial_state,
)
from app.api.schemas import ComponentHealth
from app.core.config import Settings
from app.core.llm_router import LLMRouter
from app.main import create_app


class _ScriptedLLM:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self._idx = 0

    def bind_tools(self, tools: list[Any]) -> _ScriptedLLM:
        _ = tools
        return self

    def with_structured_output(self, schema: Any) -> _ScriptedLLM:
        _ = schema
        return self

    async def ainvoke(self, messages: list[Any]) -> Any:
        _ = messages
        item = self._responses[min(self._idx, len(self._responses) - 1)]
        self._idx += 1
        return item


class _MutatingSpyTool:
    """Spy implementing LangChain tool interface to assert exact mutating calls."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[dict[str, Any]] = []

    async def ainvoke(self, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(args))
        if self.name == "update_incident_ticket":
            return {"ticket_id": args["ticket_id"], "status": args["status"], "updated": True}
        return {"pr_id": "PR-SPY00001", "status": "draft", **args}


def _make_spied_registry() -> tuple[ToolRegistry, _MutatingSpyTool, _MutatingSpyTool]:
    @tool
    def search_runbooks(query: str, service: str | None = None) -> list[dict[str, Any]]:
        """Read-only runbook search stub for HITL workflow tests."""
        return [
            {
                "doc_id": "RB-DB-001",
                "title": "PostgreSQL Connection Pool Exhaustion",
                "service": service or "orders-api",
                "text": f"Matched runbook for {query}",
                "score": 0.95,
            }
        ]

    @tool
    def get_incident_ticket(ticket_id: str) -> dict[str, Any]:
        """Read-only incident ticket lookup stub for HITL workflow tests."""
        return {
            "ticket_id": ticket_id,
            "service": "orders-api",
            "status": "open",
            "title": "QueuePool timeout",
        }

    spy_update = _MutatingSpyTool("update_incident_ticket")
    spy_pr = _MutatingSpyTool("create_remediation_pr")

    registry = ToolRegistry(
        research_tools=[search_runbooks],
        diagnostics_tools=[get_incident_ticket],
        mutating_tools={
            "update_incident_ticket": spy_update,  # type: ignore[dict-item]
            "create_remediation_pr": spy_pr,  # type: ignore[dict-item]
        },
    )
    return registry, spy_update, spy_pr


@pytest.mark.asyncio
async def test_hitl_pause_approve_resume_and_spy_assertion(tmp_path: Path) -> None:
    """Pause at execute_mutating_tool -> assert 0 spy calls -> approve -> 1 spy call -> finish."""
    registry, spy_update, spy_pr = _make_spied_registry()
    proposal = MutationProposal(
        tool_name="update_incident_ticket",
        arguments={
            "ticket_id": "INC-1001",
            "status": "mitigated",
            "root_cause_summary": "Connection leak in orders-api/src/db/pool.py.",
        },
        rationale="Verified against RB-DB-001.",
    )
    router = LLMRouter(
        primary_overrides={
            "input_guard": _ScriptedLLM([InputGuardVerdict(is_malicious=False, reason="safe")]),
            "supervisor": _ScriptedLLM(
                [
                    SupervisorDecision(
                        action="propose_mutation",
                        plan="Propose ticket update",
                        instruction="Pause for human approval",
                        mutation_proposal=proposal,
                    ),
                    SupervisorDecision(action="finish", plan="Done", instruction="Write report"),
                ]
            ),
            "reporter": _ScriptedLLM([AIMessage(content="INC-1001 mitigated after approval.")]),
        }
    )

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "hitl_approve.sqlite")) as saver:
        await saver.setup()
        graph = build_graph(registry=registry, llm_router=router, checkpointer=saver, max_steps=10)
        cfg = {"configurable": {"thread_id": "hitl-approve-1"}}

        # Phase A: pauses BEFORE execute_mutating_tool
        await graph.ainvoke(initial_state("hitl-approve-1", "Triage INC-1001"), cfg)
        snap = await graph.aget_state(cfg)
        assert snap.next == ("execute_mutating_tool",)
        assert snap.values["pending_mutating_call"]["tool_name"] == "update_incident_ticket"
        # SPY ASSERTION: ZERO mutating calls before approval
        assert len(spy_update.calls) == 0
        assert len(spy_pr.calls) == 0

        # Phase B: approve and resume
        await graph.aupdate_state(
            cfg,
            {"approval_decision": {"approved": True, "reviewer_note": "Approved by oncall."}},
        )
        final_state = await graph.ainvoke(None, cfg)

    assert len(spy_update.calls) == 1
    assert spy_update.calls[0]["ticket_id"] == "INC-1001"
    assert spy_update.calls[0]["status"] == "mitigated"
    assert len(spy_pr.calls) == 0
    assert final_state["pending_mutating_call"] is None
    assert len(final_state["actions_taken"]) == 1
    assert "INC-1001" in final_state["final_report"]


@pytest.mark.asyncio
async def test_hitl_reject_skips_mutation_and_revises_plan(tmp_path: Path) -> None:
    """Reject -> spy confirms 0 mutating calls -> reviewer note injected -> supervisor revises."""
    registry, spy_update, spy_pr = _make_spied_registry()
    seen_supervisor_prompts: list[str] = []

    class _InspectingSupervisor:
        def __init__(self) -> None:
            self.turn = 0

        def with_structured_output(self, schema: Any) -> _InspectingSupervisor:
            _ = schema
            return self

        async def ainvoke(self, messages: list[Any]) -> SupervisorDecision:
            self.turn += 1
            seen_supervisor_prompts.append("\n".join(str(m.content) for m in messages))
            if self.turn == 1:
                return SupervisorDecision(
                    action="propose_mutation",
                    plan="Draft PR for orders-api",
                    instruction="Await human approval",
                    mutation_proposal=MutationProposal(
                        tool_name="create_remediation_pr",
                        arguments={
                            "service": "orders-api",
                            "branch_name": "fix/orders-pool-leak",
                            "patch_description": "Add try/finally around DB session checkout.",
                        },
                        rationale="Prevent connection leaks.",
                    ),
                )
            return SupervisorDecision(
                action="finish",
                plan="Respect reviewer rejection and provide read-only report.",
                instruction="Summarize without mutating.",
            )

    router = LLMRouter(
        primary_overrides={
            "input_guard": _ScriptedLLM([InputGuardVerdict(is_malicious=False, reason="safe")]),
            "supervisor": _InspectingSupervisor(),
            "reporter": _ScriptedLLM(
                [AIMessage(content="Draft PR rejected by reviewer; report finalized read-only.")]
            ),
        }
    )

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "hitl_reject.sqlite")) as saver:
        await saver.setup()
        graph = build_graph(registry=registry, llm_router=router, checkpointer=saver, max_steps=10)
        cfg = {"configurable": {"thread_id": "hitl-reject-1"}}

        await graph.ainvoke(initial_state("hitl-reject-1", "Triage INC-1001"), cfg)
        snap = await graph.aget_state(cfg)
        assert snap.next == ("execute_mutating_tool",)
        assert len(spy_pr.calls) == 0

        await graph.aupdate_state(
            cfg,
            {
                "approval_decision": {
                    "approved": False,
                    "reviewer_note": "Wait for DBA signoff before opening PR.",
                }
            },
        )
        final_state = await graph.ainvoke(None, cfg)

    # SPY ASSERTION: ZERO mutating calls executed when rejected
    assert len(spy_update.calls) == 0
    assert len(spy_pr.calls) == 0
    assert len(final_state["actions_taken"]) == 0
    assert len(final_state["actions_rejected"]) == 1
    assert "DBA signoff" in final_state["actions_rejected"][0]["reviewer_note"]
    # Supervisor saw the reviewer's note on its second turn to revise its plan
    assert len(seen_supervisor_prompts) == 2
    assert "DBA signoff" in seen_supervisor_prompts[1]


@pytest.mark.asyncio
async def test_missing_approval_decision_raises_and_never_executes(tmp_path: Path) -> None:
    """Resuming execute_mutating_tool with approval_decision=None raises PermissionError."""
    registry, spy_update, spy_pr = _make_spied_registry()
    router = LLMRouter(
        primary_overrides={
            "input_guard": _ScriptedLLM([InputGuardVerdict(is_malicious=False, reason="safe")]),
            "supervisor": _ScriptedLLM(
                [
                    SupervisorDecision(
                        action="propose_mutation",
                        plan="Update ticket",
                        instruction="Needs approval",
                        mutation_proposal=MutationProposal(
                            tool_name="update_incident_ticket",
                            arguments={
                                "ticket_id": "INC-1001",
                                "status": "mitigated",
                                "root_cause_summary": "Verified DB leak.",
                            },
                            rationale="Confirmed root cause.",
                        ),
                    )
                ]
            ),
        }
    )

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "hitl_missing.sqlite")) as saver:
        await saver.setup()
        graph = build_graph(registry=registry, llm_router=router, checkpointer=saver, max_steps=10)
        cfg = {"configurable": {"thread_id": "hitl-missing-1"}}

        await graph.ainvoke(initial_state("hitl-missing-1", "Triage INC-1001"), cfg)
        snap = await graph.aget_state(cfg)
        assert snap.next == ("execute_mutating_tool",)

        # Attempting to resume WITHOUT setting approval_decision MUST raise PermissionError
        with pytest.raises(PermissionError, match="Missing or invalid approval_decision"):
            await graph.ainvoke(None, cfg)

    assert len(spy_update.calls) == 0
    assert len(spy_pr.calls) == 0


@pytest.mark.asyncio
async def test_double_approve_and_not_paused_return_409(tmp_path: Path) -> None:
    """Verify POST /v1/tasks/{id}/approve returns 409 on double approve or non-paused task."""
    registry, spy_update, _ = _make_spied_registry()
    cfg = Settings(
        checkpointer="sqlite",
        sqlite_checkpoint_path=str(tmp_path / "api_hitl.sqlite"),
        api_keys="hitl-key",
    )
    router = LLMRouter(
        settings=cfg,
        primary_overrides={
            "input_guard": _ScriptedLLM([InputGuardVerdict(is_malicious=False, reason="safe")]),
            "supervisor": _ScriptedLLM(
                [
                    SupervisorDecision(
                        action="propose_mutation",
                        plan="Update INC-1001",
                        instruction="Update status",
                        mutation_proposal=MutationProposal(
                            tool_name="update_incident_ticket",
                            arguments={
                                "ticket_id": "INC-1001",
                                "status": "mitigated",
                                "root_cause_summary": "DB pool leak mitigated.",
                            },
                            rationale="Confirmed root cause.",
                        ),
                    ),
                    SupervisorDecision(action="finish", plan="Done", instruction="Report"),
                ]
            ),
            "reporter": _ScriptedLLM([AIMessage(content="Completed after single approval.")]),
        },
    )
    fake_redis = fakeredis.aioredis.FakeRedis()

    async def ok_probe() -> ComponentHealth:
        return ComponentHealth(ok=True, detail="ok")

    app = create_app(
        settings=cfg,
        redis_client=fake_redis,
        llm_router=router,
        tool_registry=registry,
        postgres_health_probe=ok_probe,
        qdrant_health_probe=ok_probe,
    )

    headers = {"X-API-Key": "hitl-key"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/tasks",
                json={"incident_input": {"ticket_id": "INC-1001"}},
                headers=headers,
            )
            assert created.status_code == 202
            task_id = created.json()["task_id"]

            # Wait until paused at execute_mutating_tool
            status_body: dict[str, Any] = {}
            for _ in range(50):
                resp = await client.get(f"/v1/tasks/{task_id}", headers=headers)
                status_body = resp.json()
                if status_body["status"] == "awaiting_approval":
                    break
                await asyncio.sleep(0.02)
            assert status_body["status"] == "awaiting_approval"
            assert len(spy_update.calls) == 0

            # First approve succeeds
            first = await client.post(
                f"/v1/tasks/{task_id}/approve",
                json={"approved": True, "reviewer_note": "Approved"},
                headers=headers,
            )
            assert first.status_code == 200

            # Immediate second approve MUST return 409 Conflict
            second = await client.post(
                f"/v1/tasks/{task_id}/approve",
                json={"approved": True, "reviewer_note": "Duplicate click"},
                headers=headers,
            )
            assert second.status_code == 409

            # Wait for completion and assert only ONE mutating call occurred
            for _ in range(50):
                resp = await client.get(f"/v1/tasks/{task_id}", headers=headers)
                if resp.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.02)
            assert resp.json()["status"] == "completed"
            assert len(spy_update.calls) == 1

            # Approving an already completed task also returns 409
            third = await client.post(
                f"/v1/tasks/{task_id}/approve",
                json={"approved": True, "reviewer_note": "Too late"},
                headers=headers,
            )
            assert third.status_code == 409
