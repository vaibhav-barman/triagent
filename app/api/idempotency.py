"""Pure ASGI Redis Idempotency-Key middleware for POST /v1/tasks (24h TTL)."""

import hashlib
import json
from typing import Any

import structlog
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.auth import hash_api_key, is_valid_api_key

logger = structlog.get_logger(__name__)


def _canonical_body_hash(raw_body: bytes) -> str:
    """Hash canonicalized JSON request body (falling back to raw bytes if non-JSON)."""
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except Exception:
        canonical = raw_body
    return hashlib.sha256(canonical).hexdigest()


def _header_value(scope: Scope, name: bytes) -> str | None:
    target = name.lower()
    for key, val in scope.get("headers", []):
        if key.lower() == target:
            return val.decode("latin-1").strip()
    return None


class IdempotencyMiddleware:
    """Enforce Redis-backed Idempotency-Key semantics on POST /v1/tasks.

    - Same key + same body -> replay original 2xx response (same task_id)
    - Same key + different body -> 409 Conflict
    - TTL: 24 hours (configurable via settings.idempotency_ttl_seconds)
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") != "POST" or scope.get("path") != "/v1/tasks":
            await self.app(scope, receive, send)
            return

        idem_key = _header_value(scope, b"idempotency-key")
        if not idem_key:
            await self.app(scope, receive, send)
            return

        app_instance = scope.get("app")
        runtime = getattr(getattr(app_instance, "state", None), "runtime", None)
        if runtime is None:
            await self.app(scope, receive, send)
            return

        # Only process idempotency for authenticated callers; let invalid keys 401 downstream.
        api_key = _header_value(scope, b"x-api-key")
        if not is_valid_api_key(api_key, runtime.settings.api_key_set):
            await self.app(scope, receive, send)
            return
        assert api_key is not None

        # Buffer full request body so we can hash it and replay it to downstream handlers
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                body_part = message.get("body", b"")
                if body_part:
                    chunks.append(body_part)
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                return

        raw_body = b"".join(chunks)
        body_hash = _canonical_body_hash(raw_body)
        redis_key = f"triagent:idem:{hash_api_key(api_key)}:{idem_key}"

        existing = await runtime.redis.get(redis_key)
        if existing is not None:
            raw_text = existing.decode("utf-8") if isinstance(existing, bytes) else str(existing)
            record = json.loads(raw_text)
            if record.get("body_hash") != body_hash:
                logger.warning("idempotency_conflict", idempotency_key=idem_key)
                conflict = JSONResponse(
                    status_code=409,
                    content={
                        "detail": "Idempotency-Key was already used with a different request body."
                    },
                )
                await conflict(scope, receive, send)
                return

            logger.info("idempotency_replayed", idempotency_key=idem_key)
            replayed = JSONResponse(
                status_code=int(record.get("status_code", 200)),
                content=record["response"],
                headers={"X-Idempotency-Replayed": "true"},
            )
            await replayed(scope, receive, send)
            return

        # Replay buffered body to downstream FastAPI route while capturing response
        body_sent = False

        async def replay_receive() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        captured_status = 500
        captured_chunks: list[bytes] = []

        async def capture_send(message: Message) -> None:
            nonlocal captured_status
            if message["type"] == "http.response.start":
                captured_status = int(message["status"])
            elif message["type"] == "http.response.body":
                part = message.get("body", b"")
                if part:
                    captured_chunks.append(part)
            await send(message)

        await self.app(scope, replay_receive, capture_send)

        if 200 <= captured_status < 300:
            try:
                resp_payload: Any = json.loads(b"".join(captured_chunks).decode("utf-8"))
                record = {
                    "body_hash": body_hash,
                    "status_code": captured_status,
                    "response": resp_payload,
                }
                await runtime.redis.set(
                    redis_key,
                    json.dumps(record),
                    ex=runtime.settings.idempotency_ttl_seconds,
                )
            except Exception as exc:
                logger.warning("idempotency_store_failed", error=str(exc))
