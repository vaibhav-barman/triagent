"""Tests for FastAPI endpoints: auth, rate limiting, idempotency, SSE reconnect, and /health."""

import asyncio
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.agents.specialists import ToolRegistry
from app.agents.state import InputGuardVerdict, SupervisorDecision
from app.api.schemas import ComponentHealth
from app.core.config import Settings
from app.core.llm_router import LLMRouter
from app.main import create_app


class _StaticLLM:
    def __init__(self, response: Any) -> None:
        self._response = response

    def bind_tools(self, tools: list[Any]) -> _StaticLLM:
        _ = tools
        return self

    def with_structured_output(self, schema: Any) -> _StaticLLM:
        _ = schema
        return self

    async def ainvoke(self, messages: list[Any]) -> Any:
        _ = messages
        return self._response


def _build_test_app(
    tmp_path: Path,
    *,
    rate_limit: int = 30,
    heartbeat_seconds: float = 0.2,
    healthy: bool = True,
) -> tuple[Any, fakeredis.aioredis.FakeRedis]:
    @tool
    def search_runbooks(query: str, service: str | None = None) -> list[dict[str, Any]]:
        """Read-only runbook stub."""
        return [{"doc_id": "RB-DB-001", "title": "DB Pool", "text": query, "score": 1.0}]

    registry = ToolRegistry.from_tools([search_runbooks])
    cfg = Settings(
        checkpointer="sqlite",
        sqlite_checkpoint_path=str(tmp_path / "api_tests.sqlite"),
        api_keys="key-alpha,key-beta",
        rate_limit_per_minute=rate_limit,
        sse_heartbeat_seconds=heartbeat_seconds,
    )
    router = LLMRouter(
        settings=cfg,
        primary_overrides={
            "input_guard": _StaticLLM(InputGuardVerdict(is_malicious=False, reason="safe")),
            "supervisor": _StaticLLM(
                SupervisorDecision(action="finish", plan="Immediate finish", instruction="Report")
            ),
            "reporter": _StaticLLM(AIMessage(content="Read-only report complete.")),
        },
    )
    fake_redis = fakeredis.aioredis.FakeRedis()

    async def pg_probe() -> ComponentHealth:
        return ComponentHealth(ok=healthy, detail="pg ok" if healthy else "pg down")

    async def qdrant_probe() -> ComponentHealth:
        return ComponentHealth(ok=healthy, detail="qdrant ok" if healthy else "qdrant down")

    app = create_app(
        settings=cfg,
        redis_client=fake_redis,
        llm_router=router,
        tool_registry=registry,
        postgres_health_probe=pg_probe,
        qdrant_health_probe=qdrant_probe,
    )
    return app, fake_redis


@pytest.mark.asyncio
async def test_api_key_authentication_enforced_on_v1_routes(tmp_path: Path) -> None:
    """All /v1 routes reject missing or invalid X-API-Key with 401; /health is public."""
    app, _ = _build_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            no_key = await client.post("/v1/tasks", json={"incident_input": "DB down"})
            assert no_key.status_code == 401

            bad_key = await client.post(
                "/v1/tasks",
                json={"incident_input": "DB down"},
                headers={"X-API-Key": "wrong-key"},
            )
            assert bad_key.status_code == 401

            bad_status = await client.get(
                "/v1/tasks/task-does-not-exist",
                headers={"X-API-Key": "wrong-key"},
            )
            assert bad_status.status_code == 401

            valid = await client.post(
                "/v1/tasks",
                json={"incident_input": "DB down"},
                headers={"X-API-Key": "key-alpha"},
            )
            assert valid.status_code == 202
            assert valid.json()["status"] == "running"


@pytest.mark.asyncio
async def test_health_returns_503_when_degraded(tmp_path: Path) -> None:
    """/health returns 503 and status='degraded' when any backing component fails."""
    app, _ = _build_test_app(tmp_path, healthy=False)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/health")
            assert resp.status_code == 503
            body = resp.json()
            assert body["status"] == "degraded"
            assert body["postgres"]["ok"] is False
            assert body["qdrant"]["ok"] is False
            assert body["redis"]["ok"] is True


@pytest.mark.asyncio
async def test_per_key_redis_rate_limit(tmp_path: Path) -> None:
    """Verify per-API-Key Redis rate limiting returns 429 without blocking other keys."""
    app, _ = _build_test_app(tmp_path, rate_limit=3)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for _ in range(3):
                resp = await client.get("/v1/tasks/missing", headers={"X-API-Key": "key-alpha"})
                assert resp.status_code == 404

            limited = await client.get("/v1/tasks/missing", headers={"X-API-Key": "key-alpha"})
            assert limited.status_code == 429
            assert "Retry-After" in limited.headers

            # Independent key is NOT rate-limited
            other = await client.get("/v1/tasks/missing", headers={"X-API-Key": "key-beta"})
            assert other.status_code == 404


@pytest.mark.asyncio
async def test_idempotency_replay_and_409_conflict(tmp_path: Path) -> None:
    """Same Idempotency-Key + same body replays original task_id; different body returns 409."""
    app, _ = _build_test_app(tmp_path)
    headers = {"X-API-Key": "key-alpha", "Idempotency-Key": "idem-orders-001"}

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first = await client.post(
                "/v1/tasks",
                json={"incident_input": {"ticket_id": "INC-1001"}},
                headers=headers,
            )
            assert first.status_code == 202
            first_task_id = first.json()["task_id"]

            # Replay with identical semantic body returns exact same task_id
            replay = await client.post(
                "/v1/tasks",
                json={"incident_input": {"ticket_id": "INC-1001"}},
                headers=headers,
            )
            assert replay.status_code == 202
            assert replay.json()["task_id"] == first_task_id
            assert replay.headers.get("X-Idempotency-Replayed") == "true"

            # Same key with different payload MUST return 409 Conflict
            conflict = await client.post(
                "/v1/tasks",
                json={"incident_input": {"ticket_id": "INC-1002"}},
                headers=headers,
            )
            assert conflict.status_code == 409


@pytest.mark.asyncio
async def test_sse_stream_replays_from_last_event_id(tmp_path: Path) -> None:
    """Verify GET /v1/tasks/{id}/stream replays missed Redis Stream events from Last-Event-ID."""
    app, _ = _build_test_app(tmp_path)
    headers = {"X-API-Key": "key-alpha"}

    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        task_id = "task-sse-replay-01"
        await runtime.task_store.create(task_id, "Inspect Redis OOM")

        # Publish a full sequence of events to Redis Stream
        id_1 = await runtime.event_bus.publish(
            task_id, "plan_updated", {"action": "research", "plan": "Search runbooks"}
        )
        id_2 = await runtime.event_bus.publish(
            task_id, "tool_called", {"tool": "search_runbooks", "args_hash": "abc123"}
        )
        id_3 = await runtime.event_bus.publish(
            task_id, "tool_result", {"tool": "search_runbooks", "preview": "RB-REDIS-002"}
        )
        id_4 = await runtime.event_bus.publish(
            task_id, "completed", {"task_id": task_id, "final_report": "Done"}
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Reconnect passing Last-Event-ID = id_1 -> should receive ONLY id_2, id_3, id_4
            resp = await client.get(
                f"/v1/tasks/{task_id}/stream",
                headers={**headers, "Last-Event-ID": id_1},
            )
            assert resp.status_code == 200
            body = resp.text

        assert f"id: {id_1}" not in body
        assert f"id: {id_2}" in body
        assert "event: tool_called" in body
        assert f"id: {id_3}" in body
        assert "event: tool_result" in body
        assert f"id: {id_4}" in body
        assert "event: completed" in body


@pytest.mark.asyncio
async def test_sse_heartbeat_emitted_while_waiting(tmp_path: Path) -> None:
    """Verify SSE stream emits heartbeat comments when idle before terminal event arrives."""
    app, _ = _build_test_app(tmp_path, heartbeat_seconds=0.1)
    headers = {"X-API-Key": "key-alpha"}

    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        task_id = "task-sse-hb-01"
        await runtime.task_store.create(task_id, "Waiting for live stream")
        await runtime.event_bus.publish(task_id, "plan_updated", {"plan": "Running"})

        async def finish_later() -> None:
            await asyncio.sleep(0.35)
            await runtime.event_bus.publish(
                task_id, "completed", {"task_id": task_id, "final_report": "Finished"}
            )

        bg = asyncio.create_task(finish_later())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/v1/tasks/{task_id}/stream", headers=headers)
        await bg

        assert resp.status_code == 200
        assert ": heartbeat" in resp.text
        assert "event: completed" in resp.text


@pytest.mark.asyncio
async def test_ui_console_routes_and_asset_allowlist(tmp_path: Path) -> None:
    """Verify the Operations Console HTML, allowlisted assets, and presets endpoints."""
    app, _ = _build_test_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            root = await client.get("/")
            assert root.status_code == 200
            assert "text/html" in root.headers["content-type"]
            assert "Triagent" in root.text

            css = await client.get("/ui/assets/styles.css")
            assert css.status_code == 200
            assert "text/css" in css.headers["content-type"]

            js = await client.get("/ui/assets/app.js")
            assert js.status_code == 200

            blocked = await client.get("/ui/assets/../.env")
            assert blocked.status_code == 404

            font = await client.get("/ui/assets/public-sans-latin.woff2")
            assert font.status_code == 200
            assert font.headers["content-type"] == "font/woff2"

            # Console is self-contained: no third-party CDN assets (fonts, scripts, styles).
            assert "fonts.googleapis.com" not in root.text
            assert "fonts.gstatic.com" not in root.text
            assert "https://" not in css.text

            presets = await client.get("/ui/presets")
            assert presets.status_code == 200
            payload = presets.json()
            assert len(payload["presets"]) >= 2
            for preset in payload["presets"]:
                assert {"id", "mode", "severity", "service", "title"} <= preset.keys()
