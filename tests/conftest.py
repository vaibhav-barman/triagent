"""Shared pytest fixtures for Triagent test suites."""

import os
from pathlib import Path

import fakeredis.aioredis
import pytest

from app.core.config import clear_settings_cache
from mcp_servers import runbook_rag_server
from scripts.seed import seed_sample_repos, seed_sqlite_db


@pytest.fixture
def seeded_repos(tmp_path: Path) -> Path:
    """Create isolated fixture git repositories under a temporary REPO_ROOT."""
    repo_root = tmp_path / "sample_repos"
    seed_sample_repos(repo_root)
    return repo_root


@pytest.fixture
def seeded_sqlite_url(tmp_path: Path) -> str:
    """Create an isolated SQLite database seeded with all 15 incident tickets."""
    db_path = tmp_path / "triagent_test.sqlite"
    seed_sqlite_db(db_path)
    return f"sqlite:///{db_path}"


@pytest.fixture
def fake_redis() -> fakeredis.aioredis.FakeRedis:
    """Provide an in-memory async Redis double supporting Streams, Hashes, and Locks."""
    return fakeredis.aioredis.FakeRedis(decode_responses=False)


@pytest.fixture
def mcp_env(
    seeded_repos: Path,
    seeded_sqlite_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    """Environment dict configured for isolated MCP stdio server subprocesses."""
    env = os.environ.copy()
    env.update(
        {
            "REPO_ROOT": str(seeded_repos),
            "DATABASE_URL": seeded_sqlite_url,
            "QDRANT_URL": ":memory:",
            "TRIAGENT_TEST_DETERMINISTIC_EMBEDDINGS": "1",
            "CHECKPOINTER": "sqlite",
            "API_KEYS": "test-api-key-1,test-api-key-2",
        }
    )
    for key in (
        "REPO_ROOT",
        "DATABASE_URL",
        "QDRANT_URL",
        "TRIAGENT_TEST_DETERMINISTIC_EMBEDDINGS",
        "CHECKPOINTER",
        "API_KEYS",
    ):
        monkeypatch.setenv(key, env[key])
    clear_settings_cache()
    runbook_rag_server.reset_backend()
    return env
