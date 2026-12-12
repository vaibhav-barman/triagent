"""Task orchestration routes: creation, status, SSE stream replay, and HITL approval."""

import asyncio
import uuid
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sse_starlette.sse import EventSourceResponse

from app.agents.state import initial_state
from app.api.auth import require_api_key
from app.api.schemas import (
    ApproveTaskRequest,
    ApproveTaskResponse,
    CreateTaskRequest,
    CreateTaskResponse,
    TaskStatusResponse,
)

logger = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/v1",
    tags=["tasks"],
    dependencies=[Depends(require_api_key)],
)


async def _run_graph_task(
    runtime: Any,
    task_id: str,
    graph_input: dict[str, Any] | None,
) -> None:
    """Execute or resume a LangGraph task under a per-task Redis mutex."""
    token = await runtime.task_lock.acquire(task_id)
    if token is None:
        logger.warning("task_lock_contention", task_id=task_id)
        return

    config = {"configurable": {"thread_id": task_id}}
    try:
        structlog.contextvars.bind_contextvars(task_id=task_id)
        await runtime.graph.ainvoke(graph_input, config=config)
        snapshot = await runtime.graph.aget_state(config)
        values = snapshot.values or {}

        if values.get("guard_rejected"):
            await runtime.task_store.update(
                task_id,
                status="rejected",
                pending_mutation=None,
                final_report=values.get("final_report"),
                error=values.get("guard_reason"),
            )
            return

        if "execute_mutating_tool" in (snapshot.next or ()):
            pending = values.get("pending_mutating_call")
            ckpt_cfg = snapshot.config.get("configurable", {})
            pause_id = str(ckpt_cfg.get("checkpoint_id", uuid.uuid4()))
            await runtime.task_store.update(
                task_id,
                status="awaiting_approval",
                pending_mutation=pending,
                current_pause_id=pause_id,
            )
            await runtime.event_bus.publish(
                task_id,
                "approval_required",
                {
                    "task_id": task_id,
                    "pause_id": pause_id,
                    "pending_mutation": pending,
                },
            )
            return

        await runtime.task_store.update(
            task_id,
            status="completed",
            pending_mutation=None,
            final_report=values.get("final_report"),
            error=None,
        )
    except Exception as exc:
        logger.exception("task_execution_failed", task_id=task_id, error=str(exc))
        await runtime.task_store.update(
            task_id,
            status="error",
            error=f"{type(exc).__name__}: {exc}",
        )
        await runtime.event_bus.publish(
            task_id,
            "error",
            {
                "task_id": task_id,
                "code": "execution_error",
                "message": f"{type(exc).__name__}: {exc}",
            },
        )
    finally:
        await runtime.task_lock.release(task_id, token)
        structlog.contextvars.unbind_contextvars("task_id")


def _schedule_background(runtime: Any, task_id: str, graph_input: dict[str, Any] | None) -> None:
    bg_task = asyncio.create_task(_run_graph_task(runtime, task_id, graph_input))
    runtime.background_tasks.add(bg_task)
    bg_task.add_done_callback(runtime.background_tasks.discard)


@router.post(
    "/tasks",
    response_model=CreateTaskResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_task(body: CreateTaskRequest, request: Request) -> CreateTaskResponse:
    """Create a new autonomous incident triage task and run it asynchronously."""
    runtime = request.app.state.runtime
    try:
        incident_text = body.normalized_input()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    task_id = f"task-{uuid.uuid4().hex[:12]}"
    await runtime.task_store.create(task_id, incident_text)
    _schedule_background(runtime, task_id, initial_state(task_id, incident_text))

    logger.info("task_created", task_id=task_id)
    return CreateTaskResponse(task_id=task_id, status="running")


@router.get("/tasks/{task_id}", response_model=TaskStatusResponse)
async def get_task_status(task_id: str, request: Request) -> TaskStatusResponse:
    """Return task lifecycle status, pending mutation if paused, and final report when done."""
    runtime = request.app.state.runtime
    meta = await runtime.task_store.get(task_id)

    config = {"configurable": {"thread_id": task_id}}
    snapshot = await runtime.graph.aget_state(config)
    values = snapshot.values if snapshot else {}

    if meta is None and not values:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task not found: {task_id}",
        )

    derived_status = meta["status"] if meta else "running"
    pending_mutation = meta["pending_mutation"] if meta else None
    final_report = meta["final_report"] if meta else None
    error_msg = meta["error"] if meta else None

    if values:
        if values.get("guard_rejected"):
            derived_status = "rejected"
            pending_mutation = None
            final_report = values.get("final_report")
            error_msg = values.get("guard_reason")
        elif "execute_mutating_tool" in (snapshot.next or ()):
            derived_status = "awaiting_approval"
            pending_mutation = values.get("pending_mutating_call")
        elif values.get("final_report") and derived_status != "error":
            derived_status = "completed"
            pending_mutation = None
            final_report = values.get("final_report")

    return TaskStatusResponse(
        task_id=task_id,
        status=derived_status,
        pending_mutation=pending_mutation,
        final_report=final_report,
        error=error_msg,
    )


@router.get("/tasks/{task_id}/stream")
async def stream_task_events(task_id: str, request: Request) -> EventSourceResponse:
    """Stream real-time task SSE events backed by Redis Streams with Last-Event-ID replay."""
    runtime = request.app.state.runtime
    meta = await runtime.task_store.get(task_id)
    if meta is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task not found: {task_id}",
        )

    last_event_id = request.headers.get("Last-Event-ID") or request.headers.get("last-event-id")

    async def event_generator() -> Any:
        async for event in runtime.event_bus.subscribe(
            task_id,
            last_event_id=last_event_id,
            heartbeat_seconds=runtime.settings.sse_heartbeat_seconds,
        ):
            if await request.is_disconnected():
                break
            yield event

    return EventSourceResponse(event_generator())


@router.post("/tasks/{task_id}/approve", response_model=ApproveTaskResponse)
async def approve_task_mutation(
    task_id: str,
    body: ApproveTaskRequest,
    request: Request,
) -> ApproveTaskResponse:
    """Approve or reject a pending mutating tool call and resume the checkpointed graph."""
    runtime = request.app.state.runtime
    meta = await runtime.task_store.get(task_id)
    config = {"configurable": {"thread_id": task_id}}
    snapshot = await runtime.graph.aget_state(config)

    if meta is None and not (snapshot and snapshot.values):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Task not found: {task_id}",
        )

    if not snapshot or "execute_mutating_tool" not in (snapshot.next or ()):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task is not currently paused awaiting approval at execute_mutating_tool.",
        )

    if snapshot.values.get("approval_decision") is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Approval decision has already been recorded for this pending mutation.",
        )

    pause_id = str(
        snapshot.config.get("configurable", {}).get("checkpoint_id")
        or (meta.get("current_pause_id") if meta else "")
        or "default"
    )
    decision_lock_key = f"triagent:decision:{task_id}:{pause_id}"
    claimed = await runtime.redis.set(decision_lock_key, "1", nx=True, ex=86400)
    if not claimed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Approval decision has already been submitted for this pause checkpoint.",
        )

    await runtime.graph.aupdate_state(
        config,
        {
            "approval_decision": {
                "approved": body.approved,
                "reviewer_note": body.reviewer_note,
            }
        },
    )
    await runtime.task_store.update(
        task_id,
        status="running",
        decided_pause_id=pause_id,
    )
    _schedule_background(runtime, task_id, None)

    logger.info(
        "task_approval_recorded",
        task_id=task_id,
        approved=body.approved,
        pause_id=pause_id,
    )
    return ApproveTaskResponse(task_id=task_id, status="running", approved=body.approved)
