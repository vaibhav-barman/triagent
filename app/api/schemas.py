"""Pydantic request/response schemas for the Triagent HTTP API."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class TicketReference(BaseModel):
    """Reference to an existing incident ticket ID."""

    ticket_id: str = Field(..., min_length=2, max_length=40)


class CreateTaskRequest(BaseModel):
    """Payload accepted by POST /v1/tasks."""

    incident_input: str | TicketReference

    def normalized_input(self) -> str:
        """Convert either free-text incident description or ticket reference to triage prompt."""
        if isinstance(self.incident_input, TicketReference):
            return (
                f"Investigate incident ticket {self.incident_input.ticket_id}. "
                "Start by retrieving the ticket details and relevant runbooks."
            )
        cleaned = self.incident_input.strip()
        if not cleaned:
            raise ValueError("incident_input must be non-empty.")
        return cleaned


class CreateTaskResponse(BaseModel):
    """Response returned by POST /v1/tasks."""

    task_id: str
    status: Literal["running"] = "running"


TaskStatus = Literal["running", "awaiting_approval", "completed", "rejected", "error"]


class TaskStatusResponse(BaseModel):
    """Response returned by GET /v1/tasks/{id}."""

    task_id: str
    status: TaskStatus
    pending_mutation: dict[str, Any] | None = None
    final_report: str | None = None
    error: str | None = None


class ApproveTaskRequest(BaseModel):
    """Payload accepted by POST /v1/tasks/{id}/approve."""

    approved: bool
    reviewer_note: str = Field(default="", max_length=2000)


class ApproveTaskResponse(BaseModel):
    """Response returned by POST /v1/tasks/{id}/approve."""

    task_id: str
    status: Literal["running"] = "running"
    approved: bool


class ComponentHealth(BaseModel):
    """Health check result for a single backing infrastructure component."""

    ok: bool
    detail: str


class HealthResponse(BaseModel):
    """Response returned by GET /health."""

    status: Literal["ok", "degraded"]
    postgres: ComponentHealth
    redis: ComponentHealth
    qdrant: ComponentHealth
