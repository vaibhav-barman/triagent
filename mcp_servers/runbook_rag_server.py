"""Standalone MCP stdio server providing hybrid Qdrant RRF retrieval over runbooks and incidents."""

import hashlib
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from fastembed import SparseTextEmbedding, TextEmbedding
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from qdrant_client import QdrantClient, models

from app.core.config import get_settings
from scripts.seed import (
    DENSE_MODEL_NAME,
    DENSE_VECTOR_SIZE,
    PAST_INCIDENTS_COLLECTION,
    RUNBOOKS_COLLECTION,
    SPARSE_MODEL_NAME,
    seed_qdrant,
)

mcp = FastMCP("runbook-rag")

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


@dataclass(slots=True)
class _DeterministicSparse:
    indices: Any
    values: Any


class _FloatListWrapper:
    """Array-like wrapper exposing .tolist() matching fastembed return types."""

    def __init__(self, values: list[float] | list[int]) -> None:
        self._values = values

    def tolist(self) -> list[float] | list[int]:
        return list(self._values)


class DeterministicDenseEmbedder:
    """Explicit test-only 384-dim dense embedder used when offline deterministic mode is enabled."""

    def __init__(self, dim: int = DENSE_VECTOR_SIZE) -> None:
        self.dim = dim

    def _embed_one(self, text: str) -> _FloatListWrapper:
        vec = [0.0] * self.dim
        tokens = _TOKEN_RE.findall(text.lower())
        if not tokens:
            return _FloatListWrapper(vec)
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return _FloatListWrapper([v / norm for v in vec])

    def embed(self, documents: list[str]) -> list[_FloatListWrapper]:
        return [self._embed_one(doc) for doc in documents]

    def query_embed(self, query: str) -> list[_FloatListWrapper]:
        return [self._embed_one(query)]


class DeterministicSparseEmbedder:
    """Explicit test-only BM25-style sparse embedder for offline deterministic Qdrant RRF tests."""

    _VOCAB_MOD = 65536

    def _embed_one(self, text: str) -> _DeterministicSparse:
        tokens = _TOKEN_RE.findall(text.lower())
        counts = Counter(tokens)
        bucket: dict[int, float] = {}
        for tok, freq in counts.items():
            digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest()
            idx = int.from_bytes(digest, "big") % self._VOCAB_MOD
            bucket[idx] = bucket.get(idx, 0.0) + (1.0 + math.log(freq))
        ordered = sorted(bucket.items())
        return _DeterministicSparse(
            indices=_FloatListWrapper([i for i, _ in ordered]),
            values=_FloatListWrapper([v for _, v in ordered]),
        )

    def embed(self, documents: list[str]) -> list[_DeterministicSparse]:
        return [self._embed_one(doc) for doc in documents]

    def query_embed(self, query: str) -> list[_DeterministicSparse]:
        return [self._embed_one(query)]


class HybridRagBackend:
    """Manages Qdrant client and dense+sparse embedders for RRF hybrid search."""

    def __init__(
        self,
        *,
        client: QdrantClient | None = None,
        dense_model: Any | None = None,
        sparse_model: Any | None = None,
    ) -> None:
        self._client = client
        self._dense_model = dense_model
        self._sparse_model = sparse_model

    def _use_deterministic_test_embedders(self) -> bool:
        return os.environ.get("TRIAGENT_TEST_DETERMINISTIC_EMBEDDINGS", "").strip() == "1"

    def get_embedders(self) -> tuple[Any, Any]:
        if self._dense_model is None or self._sparse_model is None:
            if self._use_deterministic_test_embedders():
                self._dense_model = DeterministicDenseEmbedder()
                self._sparse_model = DeterministicSparseEmbedder()
            else:
                self._dense_model = TextEmbedding(model_name=DENSE_MODEL_NAME)
                self._sparse_model = SparseTextEmbedding(model_name=SPARSE_MODEL_NAME)
        return self._dense_model, self._sparse_model

    def get_client(self) -> QdrantClient:
        if self._client is not None:
            return self._client

        settings = get_settings()
        qdrant_url = os.environ.get("QDRANT_URL", settings.qdrant_url).strip()
        qdrant_api_key = os.environ.get("QDRANT_API_KEY", settings.qdrant_api_key).strip()

        if not qdrant_url:
            raise RuntimeError(
                "QDRANT_URL is not configured. Set QDRANT_URL (e.g. http://localhost:6333 "
                "for local Docker Qdrant, or ':memory:' explicitly in isolated tests)."
            )

        if qdrant_url == ":memory:":
            self._client = QdrantClient(location=":memory:")
            dense_model, sparse_model = self.get_embedders()
            seed_qdrant(
                ":memory:",
                client=self._client,
                dense_model=dense_model,
                sparse_model=sparse_model,
            )
        else:
            self._client = QdrantClient(
                url=qdrant_url,
                api_key=qdrant_api_key or None,
                check_compatibility=False,
            )
        return self._client

    def hybrid_search(
        self,
        collection_name: str,
        query_text: str,
        *,
        service: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Execute dense + sparse prefetch fused via Reciprocal Rank Fusion (RRF)."""
        if not query_text or not query_text.strip():
            raise ValueError("Search query must be non-empty.")

        client = self.get_client()
        dense_model, sparse_model = self.get_embedders()

        dense_vec = next(iter(dense_model.query_embed(query_text))).tolist()
        sparse_raw = next(iter(sparse_model.query_embed(query_text)))
        sparse_vec = models.SparseVector(
            indices=sparse_raw.indices.tolist(),
            values=sparse_raw.values.tolist(),
        )

        query_filter: models.Filter | None = None
        if service and service.strip():
            query_filter = models.Filter(
                must=[
                    models.FieldCondition(
                        key="service",
                        match=models.MatchValue(value=service.strip()),
                    )
                ]
            )

        response = client.query_points(
            collection_name=collection_name,
            prefetch=[
                models.Prefetch(
                    query=dense_vec,
                    using="dense",
                    filter=query_filter,
                    limit=max(limit * 2, 10),
                ),
                models.Prefetch(
                    query=sparse_vec,
                    using="sparse",
                    filter=query_filter,
                    limit=max(limit * 2, 10),
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            query_filter=query_filter,
            limit=limit,
            with_payload=True,
        )

        results: list[dict[str, Any]] = []
        for point in response.points:
            payload = point.payload or {}
            results.append(
                {
                    "doc_id": str(payload.get("doc_id", point.id)),
                    "title": str(payload.get("title", "")),
                    "service": str(payload.get("service", "")),
                    "text": str(payload.get("text", "")),
                    "score": round(float(point.score), 6),
                }
            )
        return results


_backend = HybridRagBackend()


def configure_backend(backend: HybridRagBackend) -> None:
    """Swap the module-level RAG backend (used by tests for dependency injection)."""
    global _backend
    _backend = backend


def reset_backend() -> None:
    """Reset the module-level RAG backend to lazy defaults."""
    global _backend
    _backend = HybridRagBackend()


@mcp.tool(
    annotations=ToolAnnotations(
        title="Search Runbooks",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def search_runbooks(query: str, service: str | None = None) -> list[dict[str, Any]]:
    """Hybrid dense+sparse RRF search over operational runbooks, optionally filtered by service."""
    return _backend.hybrid_search(
        RUNBOOKS_COLLECTION,
        query,
        service=service,
        limit=5,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Search Past Incidents",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def search_past_incidents(error_signature: str) -> list[dict[str, Any]]:
    """Hybrid dense+sparse RRF search over historical incident post-mortems."""
    return _backend.hybrid_search(
        PAST_INCIDENTS_COLLECTION,
        error_signature,
        service=None,
        limit=5,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
