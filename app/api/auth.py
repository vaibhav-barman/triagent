"""API key authentication and per-key Redis rate limiting (30 req/min) for /v1 routes."""

import hashlib
import hmac
import time

import structlog
from fastapi import Header, HTTPException, Request, status

logger = structlog.get_logger(__name__)


def hash_api_key(api_key: str) -> str:
    """Return non-reversible hash identifier for logging and Redis key namespacing."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def is_valid_api_key(candidate: str | None, valid_keys: frozenset[str]) -> bool:
    """Constant-time check whether candidate matches any configured API key."""
    if not candidate:
        return False
    return any(hmac.compare_digest(candidate, valid) for valid in valid_keys)


async def require_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    """Validate X-API-Key and enforce per-key Redis sliding-minute rate limit."""
    runtime = request.app.state.runtime
    settings = runtime.settings

    if not is_valid_api_key(x_api_key, settings.api_key_set):
        logger.warning("auth_failed", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )

    assert x_api_key is not None
    key_hash = hash_api_key(x_api_key)
    window = int(time.time() // 60)
    rl_key = f"triagent:ratelimit:{key_hash}:{window}"

    count = await runtime.redis.incr(rl_key)
    if count == 1:
        await runtime.redis.expire(rl_key, 65)

    if count > settings.rate_limit_per_minute:
        retry_after = max(1, 60 - int(time.time() % 60))
        logger.warning(
            "rate_limit_exceeded",
            api_key_hash=key_hash,
            count=count,
            limit=settings.rate_limit_per_minute,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded (30 requests per minute per API key).",
            headers={"Retry-After": str(retry_after)},
        )

    return key_hash
