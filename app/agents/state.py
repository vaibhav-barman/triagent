"""LangGraph typed state and Pydantic structured-output schemas (Python 3.14 / PEP 649)."""

import operator
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field, model_validator

from mcp_servers.incident_ops_server import (
    CreateRemediationPrArgs,
    UpdateIncidentTicketArgs,
)


class InputGuardVerdict(BaseModel):
    """Structured classification emitted by the 8B input guard."""

    is_malicious: bool = Field(
        description="True if the incident input contains prompt injection or instruction hijacking."
    )
    reason: str = Field(default="Input appears safe for incident triage.")
    category: str = Field(default="safe")


class MutationProposal(BaseModel):
    """Pydantic-validated proposal for a mutating MCP tool (never bound directly to any LLM)."""

    tool_name: Literal["update_incident_ticket", "create_remediation_pr"]
    arguments: dict[str, Any] = Field(
        description=(
            "For update_incident_ticket: {ticket_id, status (open|investigating|mitigated|resolved)"
            ", root_cause_summary}. "
            "For create_remediation_pr: {service, branch_name (lowercase slug like fix/my-fix), "
            "patch_description}."
        )
    )
    rationale: str = Field(..., min_length=5, max_length=2000)

    @model_validator(mode="after")
    def _validate_tool_arguments(self) -> MutationProposal:
        if self.tool_name == "update_incident_ticket":
            validated = UpdateIncidentTicketArgs.model_validate(self.arguments)
            self.arguments = {
                "ticket_id": validated.ticket_id,
                "status": validated.status.value,
                "root_cause_summary": validated.root_cause_summary,
            }
        elif self.tool_name == "create_remediation_pr":
            validated_pr = CreateRemediationPrArgs.model_validate(self.arguments)
            self.arguments = {
                "service": validated_pr.service,
                "branch_name": validated_pr.branch_name,
                "patch_description": validated_pr.patch_description,
            }
        return self


class SupervisorDecision(BaseModel):
    """Structured plan and next routing decision emitted by the 70B supervisor."""

    action: Literal["research", "diagnose", "propose_mutation", "finish"]
    plan: str = Field(..., min_length=1, max_length=2000)
    instruction: str = Field(default="", max_length=2000)
    mutation_proposal: MutationProposal | None = None

    @model_validator(mode="after")
    def _require_proposal_for_mutation(self) -> SupervisorDecision:
        if self.action == "propose_mutation" and self.mutation_proposal is None:
            raise ValueError("mutation_proposal is required when action is 'propose_mutation'.")
        if self.action != "propose_mutation":
            self.mutation_proposal = None
        return self


class TriagentState(TypedDict):
    """Checkpoint-safe LangGraph state (uses dicts, never tuples, for tool_history)."""

    task_id: str
    incident_input: str
    plan: str
    messages: Annotated[list[BaseMessage], add_messages]
    evidence: Annotated[list[dict[str, Any]], operator.add]
    tool_history: Annotated[list[dict[str, str]], operator.add]
    pending_mutating_call: dict[str, Any] | None
    approval_decision: dict[str, Any] | None
    step_count: int
    final_report: str | None
    next_action: str
    supervisor_instruction: str
    guard_rejected: bool
    guard_reason: str | None
    step_cap_hit: bool
    actions_taken: Annotated[list[dict[str, Any]], operator.add]
    actions_rejected: Annotated[list[dict[str, Any]], operator.add]
    loop_warning: str | None


def initial_state(task_id: str, incident_input: str) -> TriagentState:
    """Construct a cleanly initialized TriagentState for a new task run."""
    return {
        "task_id": task_id,
        "incident_input": incident_input,
        "plan": "",
        "messages": [],
        "evidence": [],
        "tool_history": [],
        "pending_mutating_call": None,
        "approval_decision": None,
        "step_count": 0,
        "final_report": None,
        "next_action": "",
        "supervisor_instruction": "",
        "guard_rejected": False,
        "guard_reason": None,
        "step_cap_hit": False,
        "actions_taken": [],
        "actions_rejected": [],
        "loop_warning": None,
    }
