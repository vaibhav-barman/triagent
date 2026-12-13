"""Redis Streams event bus (publish/replay/SSE) and per-task execution locking."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Literal

import structlog
from redis.asyncio import Redis

logger = structlog.get_logger(__name__)

EventType = Literal[
    "plan_updated",
    "tool_called",
    "tool_result",
    "approval_required",
    "model_fallback",
    "completed",
    "error",
]

TERMINAL_EVENTS: frozenset[str] = frozenset({"completed", "error"})

_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


@dataclass(slots=True)
class StreamEvent:
    """Single Redis Stream event entry formatted for SSE delivery."""

    event_id: str
    event_type: str
    data: dict[str, Any]


def _decode_str(value: bytes | str) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


class TaskEventBus:
    """Publish and replay task lifecycle events over Redis Streams."""

    def __init__(self, redis_client: Redis, *, stream_ttl_seconds: int = 86400) -> None:
        self.redis = redis_client
        self.stream_ttl_seconds = stream_ttl_seconds

    @staticmethod
    def stream_key(task_id: str) -> str:
        return f"triagent:events:{task_id}"

    async def publish(
        self,
        task_id: str,
        event_type: EventType,
        data: dict[str, Any],
    ) -> str:
        """Append an event to the task's Redis Stream and return its stream entry ID."""
        key = self.stream_key(task_id)
        payload = {
            "event": event_type,
            "data": json.dumps(data, default=str),
            "ts": str(time.time()),
        }
        entry_id = await self.redis.xadd(key, payload)
        await self.redis.expire(key, self.stream_ttl_seconds)
        decoded_id = _decode_str(entry_id)
        logger.debug("event_published", task_id=task_id, event_type=event_type, event_id=decoded_id)
        return decoded_id

    async def get_history(
        self,
        task_id: str,
        last_event_id: str | None = None,
    ) -> list[StreamEvent]:
        """Return historical events strictly after last_event_id (or all events if None)."""
        key = self.stream_key(task_id)
        start = last_event_id if last_event_id else "-"
        entries = await self.redis.xrange(key, min=start, max="+")
        events: list[StreamEvent] = []
        for raw_id, raw_fields in entries:
            entry_id = _decode_str(raw_id)
            if last_event_id and entry_id == last_event_id:
                continue
            fields = {_decode_str(k): _decode_str(v) for k, v in raw_fields.items()}
            event_type = fields.get("event", "error")
            raw_data = fields.get("data", "{}")
            try:
                parsed_data = json.loads(raw_data)
            except json.JSONDecodeError:
                parsed_data = {"raw": raw_data}
            events.append(StreamEvent(event_id=entry_id, event_type=event_type, data=parsed_data))
        return events

    async def subscribe(
        self,
        task_id: str,
        *,
        last_event_id: str | None = None,
        heartbeat_seconds: float = 15.0,
        poll_interval_seconds: float = 0.25,
    ) -> AsyncGenerator[dict[str, Any]]:
        """Replay missed events from Last-Event-ID, then stream live events with heartbeats."""
        cursor = last_event_id or "0-0"

        history = await self.get_history(task_id, last_event_id=last_event_id)
        for item in history:
            cursor = item.event_id
            yield {
                "id": item.event_id,
                "event": item.event_type,
                "data": json.dumps(item.data, default=str),
            }
            if item.event_type in TERMINAL_EVENTS:
                return

        last_heartbeat = time.monotonic()
        key = self.stream_key(task_id)
        block_ms = max(50, int(poll_interval_seconds * 1000))

        while True:
            response = await self.redis.xread({key: cursor}, count=50, block=block_ms)
            if response:
                for _, entries in response:
                    for raw_id, raw_fields in entries:
                        entry_id = _decode_str(raw_id)
                        cursor = entry_id
                        fields = {_decode_str(k): _decode_str(v) for k, v in raw_fields.items()}
                        event_type = fields.get("event", "error")
                        raw_data = fields.get("data", "{}")
                        yield {
                            "id": entry_id,
                            "event": event_type,
                            "data": raw_data,
                        }
                        last_heartbeat = time.monotonic()
                        if event_type in TERMINAL_EVENTS:
                            return
            else:
                now = time.monotonic()
                if now - last_heartbeat >= heartbeat_seconds:
                    yield {"comment": "heartbeat"}
                    last_heartbeat = now
                await asyncio.sleep(0)


class TaskRunLock:
    """Per-task Redis mutex ensuring only one graph run per task_id is active at a time."""

    def __init__(self, redis_client: Redis, *, ttl_seconds: int = 300) -> None:
        self.redis = redis_client
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def lock_key(task_id: str) -> str:
        return f"triagent:lock:{task_id}"

    async def acquire(self, task_id: str) -> str | None:
        """Acquire lock and return owner token, or None if already held."""
        token = str(uuid.uuid4())
        acquired = await self.redis.set(
            self.lock_key(task_id),
            token,
            nx=True,
            ex=self.ttl_seconds,
        )
        return token if acquired else None

    async def release(self, task_id: str, token: str) -> bool:
        """Release lock only if still owned by token."""
        key = self.lock_key(task_id)
        try:
            released = await self.redis.eval(_RELEASE_LOCK_LUA, 1, key, token)
            return bool(released)
        except Exception:
            # Fallback if script execution is unavailable on minimal test doubles
            current = await self.redis.get(key)
            if current is not None and _decode_str(current) == token:
                await self.redis.delete(key)
                return True
            return False


class TaskStateStore:
    """Redis hash storing lightweight task metadata and approval guard flags."""

    def __init__(self, redis_client: Redis, *, ttl_seconds: int = 86400) -> None:
        self.redis = redis_client
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def meta_key(task_id: str) -> str:
        return f"triagent:task:{task_id}"

    async def create(self, task_id: str, incident_input: str) -> None:
        key = self.meta_key(task_id)
        await self.redis.hset(
            key,
            mapping={
                "task_id": task_id,
                "status": "running",
                "incident_input": incident_input,
                "pending_mutation": "",
                "final_report": "",
                "error": "",
                "decided_pause_id": "",
                "current_pause_id": "",
            },
        )
        await self.redis.expire(key, self.ttl_seconds)

    async def update(self, task_id: str, **fields: Any) -> None:
        key = self.meta_key(task_id)
        encoded: dict[str, str] = {}
        for field_name, value in fields.items():
            if value is None:
                encoded[field_name] = ""
            elif isinstance(value, (dict, list)):
                encoded[field_name] = json.dumps(value, default=str)
            else:
                encoded[field_name] = str(value)
        if encoded:
            await self.redis.hset(key, mapping=encoded)
            await self.redis.expire(key, self.ttl_seconds)

    async def get(self, task_id: str) -> dict[str, Any] | None:
        key = self.meta_key(task_id)
        raw = await self.redis.hgetall(key)
        if not raw:
            return None
        decoded = {_decode_str(k): _decode_str(v) for k, v in raw.items()}
        pending_raw = decoded.get("pending_mutation", "")
        pending_mutation = json.loads(pending_raw) if pending_raw else None
        return {
            "task_id": decoded.get("task_id", task_id),
            "status": decoded.get("status", "running"),
            "incident_input": decoded.get("incident_input", ""),
            "pending_mutation": pending_mutation,
            "final_report": decoded.get("final_report") or None,
            "error": decoded.get("error") or None,
            "current_pause_id": decoded.get("current_pause_id") or "",
            "decided_pause_id": decoded.get("decided_pause_id") or "",
        }
