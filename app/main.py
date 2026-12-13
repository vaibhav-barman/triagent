"""FastAPI application factory and lifespan managing MCP sessions, checkpointer, Redis, Qdrant."""

import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import structlog
from fastapi import FastAPI, Request
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from qdrant_client import QdrantClient
from redis.asyncio import Redis
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.agents.graph import build_graph, create_checkpointer, load_mcp_tool_registry
from app.agents.specialists import ToolRegistry
from app.api.idempotency import IdempotencyMiddleware
from app.api.routes.health import router as health_router
from app.api.routes.tasks import router as tasks_router
from app.api.routes.ui import router as ui_router
from app.api.schemas import ComponentHealth
from app.core.config import Settings, configure_logging, get_settings
from app.core.events import TaskEventBus, TaskRunLock, TaskStateStore
from app.core.llm_router import LLMRouter

logger = structlog.get_logger(__name__)


@dataclass
class AppRuntime:
    """Holds live runtime clients, compiled graph, and background task tracking."""

    settings: Settings
    redis: Redis
    event_bus: TaskEventBus
    task_lock: TaskRunLock
    task_store: TaskStateStore
    graph: CompiledStateGraph
    registry: ToolRegistry
    qdrant_client: QdrantClient | None = None
    postgres_health_probe: Callable[[], Awaitable[ComponentHealth]] | None = None
    qdrant_health_probe: Callable[[], Awaitable[ComponentHealth]] | None = None
    background_tasks: set[asyncio.Task[Any]] = field(default_factory=set)


class RequestContextMiddleware:
    """Pure ASGI middleware binding X-Request-ID into structlog contextvars."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = None
        for key, val in scope.get("headers", []):
            if key.lower() == b"x-request-id":
                request_id = val.decode("latin-1").strip()
                break
        if not request_id:
            request_id = f"req-{uuid.uuid4().hex[:12]}"

        structlog.contextvars.bind_contextvars(request_id=request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")


def _build_qdrant_client(settings: Settings) -> QdrantClient | None:
    if not settings.qdrant_url:
        return None
    if settings.qdrant_url == ":memory:":
        return QdrantClient(location=":memory:")
    return QdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
        check_compatibility=False,
    )


def create_app(
    *,
    settings: Settings | None = None,
    redis_client: Redis | None = None,
    llm_router: LLMRouter | None = None,
    tool_registry: ToolRegistry | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    qdrant_client: QdrantClient | None = None,
    postgres_health_probe: Callable[[], Awaitable[ComponentHealth]] | None = None,
    qdrant_health_probe: Callable[[], Awaitable[ComponentHealth]] | None = None,
    mcp_env: dict[str, str] | None = None,
) -> FastAPI:
    """Create configured FastAPI application with explicit lifespan dependency management."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        cfg = settings or get_settings()
        configure_logging(cfg.log_level)

        async with AsyncExitStack() as exit_stack:
            # 1. Redis client
            owns_redis = redis_client is None
            redis = redis_client or Redis.from_url(cfg.redis_url, decode_responses=False)
            if owns_redis:
                exit_stack.push_async_callback(redis.aclose)

            # 2. Qdrant client (skipped if a custom health probe is injected in tests)
            owns_qdrant = qdrant_client is None and qdrant_health_probe is None
            qdrant = (
                qdrant_client
                if qdrant_client is not None
                else (None if qdrant_health_probe is not None else _build_qdrant_client(cfg))
            )
            if owns_qdrant and qdrant is not None:
                exit_stack.callback(qdrant.close)

            # 3. MCP stdio sessions via langchain-mcp-adapters
            registry = tool_registry or await load_mcp_tool_registry(exit_stack, env=mcp_env)

            # 4. Explicit checkpointer setup (postgres | sqlite; never silent fallback)
            saver = checkpointer or await exit_stack.enter_async_context(create_checkpointer(cfg))

            # 5. Event bus, locks, router, compiled LangGraph
            event_bus = TaskEventBus(redis)
            task_lock = TaskRunLock(redis)
            task_store = TaskStateStore(redis)
            router = llm_router or LLMRouter(settings=cfg)
            router.on_fallback = lambda task_id, notice: event_bus.publish(
                task_id, "model_fallback", notice
            )

            graph = build_graph(
                registry=registry,
                llm_router=router,
                checkpointer=saver,
                max_steps=cfg.max_steps,
                event_bus=event_bus,
            )

            runtime = AppRuntime(
                settings=cfg,
                redis=redis,
                event_bus=event_bus,
                task_lock=task_lock,
                task_store=task_store,
                graph=graph,
                registry=registry,
                qdrant_client=qdrant,
                postgres_health_probe=postgres_health_probe,
                qdrant_health_probe=qdrant_health_probe,
            )
            app.state.runtime = runtime
            logger.info("triagent_started", checkpointer=cfg.checkpointer, max_steps=cfg.max_steps)

            try:
                yield
            finally:
                # Cancel/await any still-running background tasks cleanly on shutdown
                pending = list(runtime.background_tasks)
                for bg in pending:
                    if not bg.done():
                        bg.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                logger.info("triagent_stopped")

    application = FastAPI(
        title="Triagent",
        version="0.1.0",
        description="Autonomous Engineering & Incident Triage API",
        lifespan=lifespan,
    )
    application.add_middleware(IdempotencyMiddleware)
    application.add_middleware(RequestContextMiddleware)
    application.include_router(health_router)
    application.include_router(tasks_router)
    application.include_router(ui_router)

    @application.get("/api/status", include_in_schema=False)
    async def api_status(request: Request) -> dict[str, str]:
        _ = request
        return {"service": "triagent", "status": "running"}

    return application


app = create_app()
