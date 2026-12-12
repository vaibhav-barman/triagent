"""Idempotent seeding for Triagent: Qdrant collections, Postgres tickets, fixture git repos."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any

import psycopg
from fastembed import SparseTextEmbedding, TextEmbedding
from qdrant_client import QdrantClient, models

from app.core.config import get_settings

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "data"
SCHEMA_SQL_PATH = PROJECT_ROOT / "app" / "db" / "schema.sql"

DENSE_MODEL_NAME = "BAAI/bge-small-en-v1.5"
DENSE_VECTOR_SIZE = 384
SPARSE_MODEL_NAME = "Qdrant/bm25"

RUNBOOKS_COLLECTION = "runbooks"
PAST_INCIDENTS_COLLECTION = "past_incidents"

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.DOTALL)


def parse_markdown_doc(path: Path) -> dict[str, Any]:
    """Parse YAML-like frontmatter and body from a seed markdown document."""
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    body = raw
    match = _FRONTMATTER_RE.match(raw)
    if match:
        header, body = match.group(1), match.group(2).strip()
        for line in header.splitlines():
            if ":" not in line:
                continue
            key, val = line.split(":", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if val.startswith("[") and val.endswith("]"):
                items = [
                    item.strip().strip('"').strip("'")
                    for item in val[1:-1].split(",")
                    if item.strip()
                ]
                meta[key] = items
            else:
                meta[key] = val

    doc_id = str(meta.get("doc_id") or path.stem)
    title = str(meta.get("title") or "")
    if not title:
        for line in body.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
    if not title:
        title = path.stem

    return {
        "doc_id": doc_id,
        "title": title,
        "service": str(meta.get("service", "")),
        "runbook_id": str(meta.get("runbook_id", "")),
        "error_signature": str(meta.get("error_signature", "")),
        "severity": str(meta.get("severity", "")),
        "tags": meta.get("tags", []),
        "text": body,
        "source_file": path.name,
    }


def load_seed_documents(folder: Path) -> list[dict[str, Any]]:
    """Load all markdown files from a seed folder sorted by filename."""
    return [parse_markdown_doc(p) for p in sorted(folder.glob("*.md"))]


def ensure_hybrid_collection(client: QdrantClient, collection_name: str) -> None:
    """Create Qdrant collection with dense (384 Cosine) and sparse (BM25 IDF) vectors if absent."""
    if client.collection_exists(collection_name):
        return
    client.create_collection(
        collection_name=collection_name,
        vectors_config={
            "dense": models.VectorParams(
                size=DENSE_VECTOR_SIZE,
                distance=models.Distance.COSINE,
            )
        },
        sparse_vectors_config={
            "sparse": models.SparseVectorParams(
                modifier=models.Modifier.IDF,
            )
        },
    )


def seed_qdrant(
    qdrant_url: str,
    qdrant_api_key: str | None = None,
    *,
    client: QdrantClient | None = None,
    dense_model: TextEmbedding | None = None,
    sparse_model: SparseTextEmbedding | None = None,
) -> dict[str, int]:
    """Idempotently create and populate Qdrant 'runbooks' and 'past_incidents' collections."""
    if client is None:
        if not qdrant_url:
            raise ValueError("QDRANT_URL must be configured to seed Qdrant.")
        if qdrant_url == ":memory:":
            client = QdrantClient(location=":memory:")
        else:
            client = QdrantClient(
                url=qdrant_url,
                api_key=qdrant_api_key or None,
                check_compatibility=False,
            )

    dense_embedder = dense_model or TextEmbedding(model_name=DENSE_MODEL_NAME)
    sparse_embedder = sparse_model or SparseTextEmbedding(model_name=SPARSE_MODEL_NAME)

    counts: dict[str, int] = {}
    collection_sources = (
        (RUNBOOKS_COLLECTION, DATA_DIR / "seed_runbooks"),
        (PAST_INCIDENTS_COLLECTION, DATA_DIR / "seed_incidents"),
    )

    for collection_name, folder in collection_sources:
        ensure_hybrid_collection(client, collection_name)
        docs = load_seed_documents(folder)
        texts = [
            f"{doc['title']}\nService: {doc['service']}\n{doc['error_signature']}\n{doc['text']}"
            for doc in docs
        ]
        dense_vectors = [vec.tolist() for vec in dense_embedder.embed(texts)]
        sparse_vectors = list(sparse_embedder.embed(texts))

        points: list[models.PointStruct] = []
        for doc, dense_vec, sparse_vec in zip(docs, dense_vectors, sparse_vectors, strict=True):
            ns_key = f"triagent:{collection_name}:{doc['doc_id']}"
            point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, ns_key))
            points.append(
                models.PointStruct(
                    id=point_id,
                    vector={
                        "dense": dense_vec,
                        "sparse": models.SparseVector(
                            indices=sparse_vec.indices.tolist(),
                            values=sparse_vec.values.tolist(),
                        ),
                    },
                    payload=doc,
                )
            )

        client.upsert(collection_name=collection_name, points=points, wait=True)
        counts[collection_name] = len(points)

    return counts


def seed_postgres(database_url: str, tickets_path: Path | None = None) -> int:
    """Idempotently initialize PostgreSQL schema and insert seed tickets."""
    tickets_file = tickets_path or (DATA_DIR / "seed_tickets.json")
    tickets = json.loads(tickets_file.read_text(encoding="utf-8"))
    schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")

    inserted = 0
    with psycopg.connect(database_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(schema_sql)
            for ticket in tickets:
                cur.execute(
                    """
                    INSERT INTO tickets (
                        ticket_id, service, severity, status, title, description,
                        error_signature, stacktrace, root_cause_summary, created_at
                    ) VALUES (
                        %(ticket_id)s, %(service)s, %(severity)s, %(status)s, %(title)s,
                        %(description)s, %(error_signature)s, %(stacktrace)s,
                        %(root_cause_summary)s, %(created_at)s
                    )
                    ON CONFLICT (ticket_id) DO NOTHING
                    """,
                    ticket,
                )
                inserted += cur.rowcount
        conn.commit()
    return inserted


def seed_sqlite_db(db_path: Path, tickets_path: Path | None = None) -> int:
    """Idempotently initialize SQLite schema and tickets for isolated local/CI tests."""
    tickets_file = tickets_path or (DATA_DIR / "seed_tickets.json")
    tickets = json.loads(tickets_file.read_text(encoding="utf-8"))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    inserted = 0
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id TEXT PRIMARY KEY,
                service TEXT NOT NULL,
                severity TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('open', 'investigating', 'mitigated', 'resolved', 'closed')
                ),
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                error_signature TEXT,
                stacktrace TEXT,
                root_cause_summary TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS remediation_prs (
                pr_id TEXT PRIMARY KEY,
                service TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                patch_description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft' CHECK (
                    status IN ('draft', 'open', 'merged', 'closed')
                ),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        for ticket in tickets:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO tickets (
                    ticket_id, service, severity, status, title, description,
                    error_signature, stacktrace, root_cause_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket["ticket_id"],
                    ticket["service"],
                    ticket["severity"],
                    ticket["status"],
                    ticket["title"],
                    ticket["description"],
                    ticket.get("error_signature"),
                    ticket.get("stacktrace"),
                    ticket.get("root_cause_summary"),
                    ticket.get("created_at", "2026-12-12T10:00:00Z"),
                ),
            )
            inserted += cur.rowcount
        conn.commit()
    return inserted


def _join_lines(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def _fixture_repo_specs() -> dict[str, list[dict[str, Any]]]:
    """Define realistic multi-commit fixture service repositories aligned with seed tickets."""
    orders_pool_v1 = _join_lines(
        '"""Database connection pool management for orders-api."""',
        "",
        "class InventoryCheckError(RuntimeError):",
        "    pass",
        "",
        "",
        "class OrderPool:",
        "    def __init__(self, pool_size: int = 10, max_overflow: int = 20) -> None:",
        "        self.pool_size = pool_size",
        "        self.max_overflow = max_overflow",
        "        self.checked_out = 0",
        "",
        "    def acquire_connection(self, timeout: float = 30.0) -> dict[str, str]:",
        "        if self.checked_out >= self.pool_size + self.max_overflow:",
        '            raise TimeoutError("QueuePool limit reached")',
        "        self.checked_out += 1",
        '        return {"state": "active"}',
        "",
        "    def release_connection(self) -> None:",
        "        self.checked_out = max(0, self.checked_out - 1)",
        "",
        "    def run_checkout_query(self, order_id: str) -> dict[str, str]:",
        "        conn = self.acquire_connection(timeout=30.0)",
        "        try:",
        '            return {"order_id": order_id, "conn": conn["state"]}',
        "        finally:",
        "            self.release_connection()",
    )
    orders_pool_v2 = _join_lines(
        '"""Database connection pool management for orders-api."""',
        "",
        "class InventoryCheckError(RuntimeError):",
        "    pass",
        "",
        "",
        "class OrderPool:",
        "    def __init__(self, pool_size: int = 10, max_overflow: int = 20) -> None:",
        "        self.pool_size = pool_size",
        "        self.max_overflow = max_overflow",
        "        self.checked_out = 0",
        "",
        "    def check_inventory_remote(self, order_id: str) -> bool:",
        '        if order_id.startswith("oom") or order_id.startswith("bad"):',
        '            raise InventoryCheckError("Inventory service returned 429")',
        "        return True",
        "",
        "    def release_connection(self) -> None:",
        "        self.checked_out = max(0, self.checked_out - 1)",
        "",
        "    def run_checkout_query(self, order_id: str) -> dict[str, str]:",
        "        conn = self.acquire_connection(timeout=30.0)",
        "        # BUG: missing try/finally leaks connection on InventoryCheckError",
        "        self.check_inventory_remote(order_id)",
        "        self.release_connection()",
        '        return {"order_id": order_id, "conn": conn["state"]}',
        "",
        "    def acquire_connection(self, timeout: float = 30.0) -> dict[str, str]:",
        "        _ = timeout",
        "        if self.checked_out >= self.pool_size + self.max_overflow:",
        '            raise TimeoutError("QueuePool limit of size 10 overflow 20 reached")',
        "        self.checked_out += 1",
        '        return {"state": "idle in transaction"}',
    )
    orders_svc_v1 = _join_lines(
        '"""Order submission orchestration."""',
        "",
        "from src.db.pool import OrderPool",
        "",
        "",
        "class OrderService:",
        "    def __init__(self, pool: OrderPool) -> None:",
        "        self.pool = pool",
        "",
        "    def submit_order(self, order_id: str) -> dict[str, str]:",
        "        return self.pool.run_checkout_query(order_id)",
    )
    orders_svc_v2 = _join_lines(
        '"""Order submission orchestration."""',
        "",
        "from src.db.pool import OrderPool",
        "",
        "",
        "class OrderService:",
        "    def __init__(self, pool: OrderPool) -> None:",
        "        self.pool = pool",
        "",
        "    def validate_payload(self, order_id: str) -> bool:",
        "        return bool(order_id)",
        "",
        "    def normalize_id(self, order_id: str) -> str:",
        "        return order_id.strip()",
        "",
        "    def emit_metric(self, name: str) -> None:",
        "        _ = name",
        "",
        "    def precheck_customer(self, order_id: str) -> bool:",
        "        return len(order_id) > 0",
        "",
        "    def submit_order(self, order_id: str) -> dict[str, str]:",
        "        normalized = self.normalize_id(order_id)",
        "        if not self.validate_payload(normalized):",
        '            raise ValueError("Invalid order id")',
        '        self.emit_metric("orders.checkout.attempt")',
        "        pool = self.pool",
        "        return pool.run_checkout_query(order_id)",
    )

    session_store_v1 = _join_lines(
        '"""Redis session store."""',
        "",
        "SESSION_TTL_SECONDS = 3600",
        "",
        "",
        "class ResponseError(RuntimeError):",
        "    pass",
        "",
        "",
        "class SessionStore:",
        "    def __init__(self, client: object, default_ttl: int = SESSION_TTL_SECONDS) -> None:",
        "        self.client = client",
        "        self.default_ttl = default_ttl",
        "",
        "    def build_key(self, session_id: str) -> str:",
        '        return f"session:ephemeral:{session_id}"',
        "",
        "    def save_session(self, session_id: str, payload: str) -> None:",
        "        key = self.build_key(session_id)",
        "        self.client.setex(key, self.default_ttl, payload)",
    )
    session_store_v2 = _join_lines(
        '"""Redis session store."""',
        "",
        "SESSION_TTL_SECONDS = 3600",
        "",
        "",
        "class ResponseError(RuntimeError):",
        "    pass",
        "",
        "",
        "class SessionStore:",
        "    def __init__(self, client: object, default_ttl: int = SESSION_TTL_SECONDS) -> None:",
        "        self.client = client",
        "        self.default_ttl = default_ttl",
        "        self.used_memory_bytes = 0",
        "        self.maxmemory_bytes = 4_000_000_000",
        "",
        "    def build_key(self, session_id: str) -> str:",
        '        return f"session:ephemeral:{session_id}"',
        "",
        "    def save_session(self, session_id: str, payload: str) -> None:",
        "        key = self.build_key(session_id)",
        "        # BUG: dropped ex=self.default_ttl during setex -> set migration (TTL = -1)",
        "        self._write_key(key, payload)",
        "        self.client.set(key, payload)",
        "",
        "    def delete_session(self, session_id: str) -> None:",
        "        _ = self.build_key(session_id)",
        "",
        "    def is_near_limit(self) -> bool:",
        "        return self.used_memory_bytes > int(self.maxmemory_bytes * 0.85)",
        "",
        "    def _write_key(self, key: str, payload: str) -> None:",
        "        if self.used_memory_bytes + len(payload) > self.maxmemory_bytes:",
        '            raise ResponseError("OOM command not allowed when used memory > maxmemory")',
        "        self.used_memory_bytes += len(key) + len(payload)",
    )

    auth_java_v1 = _join_lines(
        "package com.triagent.auth;",
        "",
        "import java.time.Duration;",
        "",
        "public class JwksVerifier {",
        "    private static final Duration READ_TIMEOUT = Duration.ofSeconds(2);",
        '    private volatile String cachedKeys = "";',
        "",
        "    public boolean verifyToken(String token) {",
        "        if (cachedKeys.isEmpty()) {",
        "            refreshKeys();",
        "        }",
        "        return token != null && !token.isBlank();",
        "    }",
        "",
        "    public void refreshKeys() {",
        "        cachedKeys = fetchRemoteJwks(READ_TIMEOUT);",
        "    }",
        "",
        "    private String fetchRemoteJwks(Duration timeout) {",
        '        return "jwks-payload-" + timeout.toSeconds();',
        "    }",
        "}",
    )
    auth_java_v2 = _join_lines(
        "package com.triagent.auth;",
        "",
        "import java.net.SocketTimeoutException;",
        "import java.time.Duration;",
        "",
        "public class JwksVerifier {",
        "    // BUG: removed read timeout and single-flight lock during JWKS rotation",
        "    private static final Duration CONNECT_TIMEOUT = Duration.ofSeconds(10);",
        '    private volatile String cachedKeys = "";',
        "",
        "    public boolean verifyToken(String token) {",
        "        if (token == null || token.isBlank()) {",
        "            return false;",
        "        }",
        '        if (cachedKeys.isEmpty() || token.contains("kid=rotated")) {',
        "            refreshKeys();",
        "        }",
        "        return true;",
        "    }",
        "",
        "    public void refreshKeys() {",
        "        try {",
        "            // Synchronous blocking fetch on Jetty request thread",
        '            String url = "https://idp.internal/.well-known/jwks.json";',
        "            boolean forceReload = true;",
        "            if (forceReload) {",
        "                cachedKeys = fetchRemoteJwks(url, null);",
        "            }",
        "        } catch (SocketTimeoutException ex) {",
        '            throw new RuntimeException("upstream_reset_before_response_started", ex);',
        "        }",
        "    }",
        "",
        "    private String fetchRemoteJwks(String url, Duration readTimeout)",
        "            throws SocketTimeoutException {",
        "        if (readTimeout == null) {",
        '            throw new SocketTimeoutException("Read timed out for " + url);',
        "        }",
        '        return "jwks-ok-" + CONNECT_TIMEOUT.toSeconds();',
        "    }",
        "}",
    )

    billing_java_v1 = _join_lines(
        "package com.triagent.billing;",
        "",
        "public class InvoiceConsumer {",
        "    private static final int MAX_RETRIES = 3;",
        "",
        "    public void pollLoop() {",
        '        processRecord("inv-100");',
        "        commitOffsets();",
        "    }",
        "",
        "    public void processRecord(String invoiceId) {",
        "        for (int attempt = 0; attempt < MAX_RETRIES; attempt++) {",
        "            if (!invoiceId.isBlank()) {",
        "                return;",
        "            }",
        "        }",
        "    }",
        "",
        "    public void commitOffsets() {",
        "        // commit batch offsets",
        "    }",
        "}",
    )
    billing_java_v2 = _join_lines(
        "package com.triagent.billing;",
        "",
        "public class InvoiceConsumer {",
        "    private static final int MAX_POLL_RECORDS = 500;",
        "    private static final long MAX_POLL_INTERVAL_MS = 300_000L;",
        "",
        "    public int getBatchSize() {",
        "        return MAX_POLL_RECORDS;",
        "    }",
        "",
        "    public long getMaxPollIntervalMs() {",
        "        return MAX_POLL_INTERVAL_MS;",
        "    }",
        "",
        "    public void pollLoop() {",
        '        String[] records = new String[] {"inv-99421"};',
        "        for (String record : records) {",
        "            processRecord(record);",
        "        }",
        "        // Rebalance occurs before commit when retry blocks past poll interval",
        "        commitOffsets();",
        "    }",
        "",
        "    public void processRecord(String invoiceId) {",
        "        int attempts = 0;",
        "        // BUG: unbounded synchronous retry loop without DLQ routing",
        "        while (true) {",
        "            attempts++;",
        '            if (invoiceId.startsWith("inv-994")) {',
        "                if (attempts > 1000) {",
        '                    throw new IllegalStateException("Retry exceeded poll interval");',
        "                }",
        "                continue;",
        "            }",
        "            break;",
        "        }",
        "    }",
        "",
        "    public void commitOffsets() {",
        '        throw new IllegalStateException("Offset commit failed: consumer revoked");',
        "    }",
        "}",
    )

    payments_app = _join_lines(
        '"""Payments service startup entrypoint."""',
        "",
        "import os",
        "",
        "from src.payments import loader",
        "",
        "",
        "def load_config() -> str:",
        "    # Requires Kubernetes secret key STRIPE_WEBHOOK_SECRET",
        '    return os.environ["STRIPE_WEBHOOK_SECRET"]',
        "",
        "",
        "def startup() -> dict[str, int]:",
        "    rows = loader.preload_full_ledger()",
        '    return {"loaded_rows": len(rows)}',
    )
    payments_loader_v1 = _join_lines(
        '"""Ledger preloader for payments-service."""',
        "",
        "def fetch_batch(offset: int, limit: int = 500) -> list[dict[str, int]]:",
        '    return [{"id": offset + i} for i in range(limit)]',
        "",
        "",
        "def preload_full_ledger(max_rows: int = 1000) -> list[dict[str, int]]:",
        "    return fetch_batch(0, limit=max_rows)",
    )
    payments_loader_v2 = _join_lines(
        '"""Ledger preloader for payments-service."""',
        "",
        "TOTAL_LEDGER_ROWS = 4_500_000",
        "POD_MEMORY_LIMIT_MIB = 512",
        "",
        "",
        "def fetch_batch(offset: int, limit: int = 500_000) -> list[dict[str, int]]:",
        "    if offset >= TOTAL_LEDGER_ROWS:",
        "        return []",
        '    return [{"id": offset + i} for i in range(min(limit, 10))]',
        "",
        "",
        "def preload_full_ledger() -> list[dict[str, int]]:",
        "    # BUG: eager full-table preload exceeds 512MiB pod memory limit",
        "    rows: list[dict[str, int]] = []",
        "    offset = 0",
        "    batch_size = 500_000",
        "    estimated_mb = 0",
        "    while offset < TOTAL_LEDGER_ROWS:",
        "        estimated_mb += 128",
        "        if estimated_mb > POD_MEMORY_LIMIT_MIB:",
        "            rows.extend(fetch_batch(offset, limit=500000))",
        '            raise MemoryError("OOMKilled Exit Code 137 warming ledger")',
        "        rows.extend(fetch_batch(offset, limit=batch_size))",
        "        offset += batch_size",
        "    return rows",
    )

    return {
        "orders-api": [
            {
                "message": "chore: initial orders-api checkout service and DB pool",
                "date": "2026-12-01T09:00:00Z",
                "files": {
                    "README.md": "# orders-api\nCheckout and order persistence microservice.\n",
                    "src/db/pool.py": orders_pool_v1,
                    "src/orders/service.py": orders_svc_v1,
                },
            },
            {
                "message": "feat: add inventory pre-check in orders checkout flow",
                "date": "2026-12-10T14:30:00Z",
                "files": {"src/orders/service.py": orders_svc_v2},
            },
            {
                "message": "fix(v2.21.0): inline inventory check inside run_checkout_query",
                "date": "2026-12-12T10:05:00Z",
                "files": {"src/db/pool.py": orders_pool_v2},
            },
        ],
        "session-cache": [
            {
                "message": "chore: initialize Redis session cache store with default TTL",
                "date": "2026-12-01T10:00:00Z",
                "files": {
                    "README.md": "# session-cache\nEphemeral session Redis wrapper.\n",
                    "src/cache/store.py": session_store_v1,
                },
            },
            {
                "message": "refactor: migrate deprecated redis setex calls to set()",
                "date": "2026-12-12T08:15:00Z",
                "files": {"src/cache/store.py": session_store_v2},
            },
        ],
        "auth-gateway": [
            {
                "message": "chore: initial auth-gateway JWT/JWKS verifier",
                "date": "2026-12-01T11:00:00Z",
                "files": {
                    "README.md": "# auth-gateway\nEdge JWT verification service behind Envoy.\n",
                    "src/main/java/com/triagent/auth/JwksVerifier.java": auth_java_v1,
                },
            },
            {
                "message": "feat: force synchronous JWKS reload on unknown kid without timeout",
                "date": "2026-12-12T11:10:00Z",
                "files": {"src/main/java/com/triagent/auth/JwksVerifier.java": auth_java_v2},
            },
        ],
        "billing-worker": [
            {
                "message": "chore: initial Kafka invoice consumer with DLQ support",
                "date": "2026-12-01T12:00:00Z",
                "files": {
                    "README.md": "# billing-worker\nKafka billing invoice consumer group.\n",
                    "src/main/java/com/triagent/billing/InvoiceConsumer.java": billing_java_v1,
                },
            },
            {
                "message": "fix: retry transient invoice serialization errors until success",
                "date": "2026-12-12T11:50:00Z",
                "files": {
                    "src/main/java/com/triagent/billing/InvoiceConsumer.java": billing_java_v2
                },
            },
        ],
        "payments-service": [
            {
                "message": "chore: initial payments-service bootstrap and paginated ledger loader",
                "date": "2026-12-01T13:00:00Z",
                "files": {
                    "README.md": "# payments-service\nSettlement and Stripe webhook processor.\n",
                    "src/payments/app.py": payments_app,
                    "src/payments/loader.py": payments_loader_v1,
                },
            },
            {
                "message": "perf(v4.8.0): eagerly preload entire settlement ledger at startup",
                "date": "2026-12-12T12:20:00Z",
                "files": {"src/payments/loader.py": payments_loader_v2},
            },
        ],
    }


def _run_git(repo_dir: Path, args: list[str], commit_date: str | None = None) -> None:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Triagent Bot"
    env["GIT_AUTHOR_EMAIL"] = "bot@triagent.local"
    env["GIT_COMMITTER_NAME"] = "Triagent Bot"
    env["GIT_COMMITTER_EMAIL"] = "bot@triagent.local"
    if commit_date:
        env["GIT_AUTHOR_DATE"] = commit_date
        env["GIT_COMMITTER_DATE"] = commit_date

    subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def seed_sample_repos(repo_root: Path | None = None) -> list[str]:
    """Idempotently construct fixture git repos under REPO_ROOT."""
    root = (repo_root or (DATA_DIR / "sample_repos")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    specs = _fixture_repo_specs()
    seeded: list[str] = []

    for service, commits in specs.items():
        repo_dir = root / service
        git_dir = repo_dir / ".git"
        if git_dir.exists():
            proc = subprocess.run(
                ["git", "rev-list", "--count", "HEAD"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip() == str(len(commits)):
                seeded.append(service)
                continue

        repo_dir.mkdir(parents=True, exist_ok=True)
        if not git_dir.exists():
            _run_git(repo_dir, ["init", "-b", "main"])

        for commit in commits:
            for rel_path, content in commit["files"].items():
                target = repo_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            _run_git(repo_dir, ["add", "."])
            diff_check = subprocess.run(
                ["git", "diff", "--cached", "--quiet"],
                cwd=repo_dir,
                check=False,
            )
            if diff_check.returncode != 0:
                _run_git(
                    repo_dir,
                    ["commit", "-m", commit["message"]],
                    commit_date=commit["date"],
                )
        seeded.append(service)

    return seeded


def main() -> None:
    parser = argparse.ArgumentParser(description="Idempotently seed Triagent data stores.")
    parser.add_argument("--repos", action="store_true", help="Seed fixture git repositories")
    parser.add_argument("--postgres", action="store_true", help="Seed PostgreSQL schema & tickets")
    parser.add_argument("--qdrant", action="store_true", help="Seed Qdrant hybrid collections")
    args = parser.parse_args()

    run_all = not (args.repos or args.postgres or args.qdrant)
    settings = get_settings()

    if run_all or args.repos:
        repos = seed_sample_repos(settings.repo_root_path)
        joined = ", ".join(repos)
        print(f"Seeded {len(repos)} fixture repos under {settings.repo_root_path}: {joined}")

    if run_all or args.postgres:
        inserted = seed_postgres(settings.database_url)
        print(f"PostgreSQL schema applied; inserted {inserted} new seed tickets.")

    if run_all or args.qdrant:
        counts = seed_qdrant(settings.qdrant_url, settings.qdrant_api_key)
        print(f"Qdrant hybrid collections seeded: {counts}")


if __name__ == "__main__":
    main()
