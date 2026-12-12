"""Health check route verifying PostgreSQL, Redis, and Qdrant connectivity."""

import asyncio
import sqlite3
from pathlib import Path

import psycopg
from fastapi import APIRouter, Request, Response, status

from app.api.schemas import ComponentHealth, HealthResponse

router = APIRouter(tags=["health"])


def _probe_database_sync(database_url: str) -> ComponentHealth:
    try:
        if database_url.startswith("postgresql://") or database_url.startswith("postgres://"):
            with psycopg.connect(database_url, connect_timeout=3) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            return ComponentHealth(ok=True, detail="postgres connected")
        if database_url.startswith("sqlite:///"):
            db_path = Path(database_url[len("sqlite:///") :])
            with sqlite3.connect(db_path, timeout=3) as conn:
                conn.execute("SELECT 1")
            return ComponentHealth(ok=True, detail="sqlite test db connected")
        return ComponentHealth(ok=False, detail=f"unsupported database url: {database_url}")
    except Exception as exc:
        return ComponentHealth(ok=False, detail=f"{type(exc).__name__}: {exc}")


def _probe_qdrant_sync(qdrant_client: object | None) -> ComponentHealth:
    if qdrant_client is None:
        return ComponentHealth(ok=False, detail="qdrant client not initialized")
    try:
        qdrant_client.get_collections()
        return ComponentHealth(ok=True, detail="qdrant reachable")
    except Exception as exc:
        return ComponentHealth(ok=False, detail=f"{type(exc).__name__}: {exc}")


@router.get("/health", response_model=HealthResponse)
async def health_check(request: Request, response: Response) -> HealthResponse:
    """Verify PostgreSQL, Redis, and Qdrant health."""
    runtime = request.app.state.runtime

    # Postgres probe (allow custom test override)
    if runtime.postgres_health_probe is not None:
        pg_health = await runtime.postgres_health_probe()
    else:
        pg_health = await asyncio.to_thread(_probe_database_sync, runtime.settings.database_url)

    # Redis probe
    try:
        pong = await runtime.redis.ping()
        detail = "redis connected" if pong else "no pong"
        redis_health = ComponentHealth(ok=bool(pong), detail=detail)
    except Exception as exc:
        redis_health = ComponentHealth(ok=False, detail=f"{type(exc).__name__}: {exc}")

    # Qdrant probe
    if runtime.qdrant_health_probe is not None:
        qdrant_health = await runtime.qdrant_health_probe()
    else:
        qdrant_health = await asyncio.to_thread(_probe_qdrant_sync, runtime.qdrant_client)

    all_ok = pg_health.ok and redis_health.ok and qdrant_health.ok
    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status="ok" if all_ok else "degraded",
        postgres=pg_health,
        redis=redis_health,
        qdrant=qdrant_health,
    )
