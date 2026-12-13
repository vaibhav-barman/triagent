"""Application configuration and structured JSON logging setup."""

import logging
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

import structlog
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM providers & model overrides
    llm_primary_provider: Literal["groq", "gemini"] = "groq"
    groq_api_key: str = ""
    gemini_api_key: str = ""
    groq_primary_model: str = "llama-3.3-70b-versatile"
    groq_fast_model: str = "llama-3.1-8b-instant"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"

    # Vector DB (Local Docker Qdrant by default; set QDRANT_API_KEY only if using auth/Cloud)
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""

    # Persistence & messaging
    database_url: str = "postgresql://triagent:triagent@localhost:5432/triagent"
    redis_url: str = "redis://localhost:6379/0"

    # Auth & rate limits
    api_keys: str = "dev-triagent-key-1"
    rate_limit_per_minute: int = Field(default=30, ge=1)
    idempotency_ttl_seconds: int = Field(default=86400, ge=60)

    # Explicit LangGraph checkpointer selection (never falls back silently)
    checkpointer: Literal["postgres", "sqlite"] = "postgres"
    sqlite_checkpoint_path: str = "triagent_checkpoints.sqlite"

    # Agent & MCP safety settings
    repo_root: str = "data/sample_repos"
    max_steps: int = Field(default=10, ge=1, le=50)
    sse_heartbeat_seconds: float = Field(default=15.0, gt=0.05)
    log_level: str = "INFO"

    @property
    def api_key_set(self) -> frozenset[str]:
        """Return non-empty API keys parsed from comma-separated API_KEYS."""
        return frozenset(key.strip() for key in self.api_keys.split(",") if key.strip())

    @property
    def repo_root_path(self) -> Path:
        """Resolved Path to REPO_ROOT."""
        return Path(self.repo_root).resolve(strict=False)


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structlog for JSON structured logging with contextvars."""
    level = getattr(logging, log_level.upper(), logging.INFO)

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
        force=True,
    )

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings()


def clear_settings_cache() -> None:
    """Reset cached settings (primarily for test isolation)."""
    get_settings.cache_clear()
