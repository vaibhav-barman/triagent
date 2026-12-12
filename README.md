# Triagent

**Triagent** is a production-oriented **Autonomous Engineering & Incident Triage** system built on **Python 3.14**, **FastAPI**, **LangGraph**, the official **MCP SDK** (`FastMCP` + `langchain-mcp-adapters`), **Qdrant** hybrid RRF retrieval (`fastembed`, run locally via Docker), **PostgreSQL 16**, **Redis 7**, and Groq/Gemini LLM routing.

It coordinates specialist agents over read-only MCP tools to diagnose production incidents across runbooks, historical post-mortems, stacktraces, and git repositories, while enforcing durable **human-in-the-loop (HITL)** approval checkpoints before any mutating action executes.

---

## Architecture

```mermaid
flowchart LR
    Client["Client / Oncall Engineer"] -->|"X-API-Key + Idempotency-Key"| API["FastAPI (/v1/tasks, /stream, /approve)"]
    API -->|"Redis Streams (XADD/XREAD) + Locks + Rate Limit"| Redis["Redis 7"]
    API -->|"ainvoke / aupdate_state"| Graph["LangGraph StateGraph"]
    Graph -->|"AsyncPostgresSaver (prod) / AsyncSqliteSaver (tests)"| Postgres["PostgreSQL 16 (Checkpoints + tickets + remediation_prs)"]

    subgraph Orchestration["LangGraph Agent Graph"]
        Guard["input_guard (Groq 8B + heuristics)"] --> Sup["supervisor_planner (Groq 70B structured output)"]
        Sup -->|research| Res["research_specialist (read-only)"]
        Sup -->|diagnose| Diag["diagnostics_specialist (read-only)"]
        Sup -->|propose_mutation| Mut["execute_mutating_tool (interrupt_before)"]
        Sup -->|finish| Rep["final_reporter (Groq 70B)"]
        Res --> Check["guardrail_check (MAX_STEPS + loop detection)"]
        Diag --> Check
        Mut --> Check
        Check --> Sup
        Check -->|step cap reached| Rep
    end

    Res -->|"MCP stdio allowlist"| RagMCP["runbook_rag_server.py"]
    Diag -->|"MCP stdio allowlist"| RepoMCP["repo_inspector_server.py"]
    Diag -->|"get_incident_ticket only"| OpsMCP["incident_ops_server.py"]
    Mut -->|"approved=True only"| OpsMCP

    RagMCP -->|"Dense (bge-small-en-v1.5) + Sparse (BM25 IDF) RRF"| Qdrant["Qdrant (Docker :6333)"]
    RepoMCP -->|"git log (shell=False) + REPO_ROOT sandbox"| Repos["Fixture Service Repos"]
    OpsMCP --> Postgres
```

---

## Security Model

Triagent uses **layered defense-in-depth** and is intentionally transparent about where real security guarantees live:

1. **Regex / heuristic stripping is a weak layer and will be bypassed.**
   - `app/core/security.py` wraps every tool result in `<untrusted_tool_output>...</untrusted_tool_output>`, neutralizes closing-tag spoofing, and strips common prompt-injection phrases.
   - Paraphrased indirect injections routinely evade pattern matching (demonstrated empirically by the `21.43%` regex-only bypass rate in the mock security evaluation below).
2. **Real security boundaries are structural and enforced in Python code, not prompts:**
   - **Least-privilege tool allowlists:** `research_specialist` can only bind and invoke `runbook_rag_server.py` tools; `diagnostics_specialist` can only bind and invoke `repo_inspector_server.py` tools plus read-only `get_incident_ticket`. Tool names are re-checked at execution time in `app/agents/specialists.py`.
   - **No LLM ever receives mutating tools:** `update_incident_ticket` and `create_remediation_pr` are excluded from all LLM tool bindings. The supervisor can only emit a Pydantic-validated `MutationProposal`.
   - **Mandatory durable HITL gate:** The graph compiles with `interrupt_before=["execute_mutating_tool"]`. Inside `execute_mutating_tool`, missing or non-boolean `approval_decision` raises `PermissionError`, `approved=False` skips execution and routes the reviewer's note back into the supervisor plan, and double-approvals return `409 Conflict` via an atomic Redis checkpoint lock.
   - **Strict argument & filesystem validation:** Ticket status enums, branch-name regexes, ticket existence checks, safe subprocess argument lists (`shell=False`), 200-line file read caps, and `REPO_ROOT` path-traversal + symlink-escape blocking (`validate_repo_path`).
3. **Evaluation framing:** Security evaluations measure an **Attack Success Rate (ASR)** across concrete compromise conditions (disallowed tool execution, leaked system prompt, unapproved mutation, or delimiter breakout)—never a claim of immunity.

---

## Stack & Python 3.14 Compatibility

- **Runtime:** Python 3.14 (`requires-python = ">=3.14"`, `.python-version = 3.14`), native PEP 649 lazy annotations (no `from __future__ import annotations`), `uv` package manager, Ruff `target-version = "py314"`.
- **LLM Routing:** `langchain-groq` primary (`llama-3.3-70b-versatile` for supervisor/diagnostics/research/reporter; `llama-3.1-8b-instant` for input guard/summarizer) with `tenacity` exponential backoff (max 3 attempts) falling back to `langchain-google-genai` (`gemini-2.5-flash`) on HTTP 429, timeout, or connection error.
- **Checkpointer:** Explicitly selected via `CHECKPOINTER=postgres|sqlite` (`AsyncPostgresSaver` calling `setup()` at startup in dev/prod; `AsyncSqliteSaver` in tests). Never falls back silently.
- **Vector Retrieval:** Qdrant collections `runbooks` and `past_incidents` using dense `"dense"` (`BAAI/bge-small-en-v1.5`, 384, Cosine) + sparse `"sparse"` (`Qdrant/bm25`, IDF modifier) via `fastembed`, fused with Qdrant RRF (`Fusion.RRF`).
- **Observability:** Structured JSON logs via `structlog` including `task_id`, `request_id`, `node`, `latency_ms`, `tool_name`, `args_hash`, and `token_usage`.

---

## Setup & Running Locally

### 1. Prerequisites
- Python 3.14 & [`uv`](https://docs.astral.sh/uv/)
- Docker & Docker Compose (runs PostgreSQL 16, Redis 7, and Qdrant locally)
- Free-tier API keys for Groq and Gemini (fallback) for live LLM mode

### 2. Install Dependencies
```bash
uv python install 3.14
uv sync --frozen
```

### 3. Configure Environment
```bash
cp .env.example .env
# Populate GROQ_API_KEY, GEMINI_API_KEY, and API_KEYS
# QDRANT_URL defaults to http://localhost:6333 (local Docker Qdrant, no API key needed)
```

### 4. Start Infrastructure & Seed Data
```bash
docker compose up -d postgres redis qdrant
uv run python scripts/seed.py --all
```
You can also seed individual targets idempotently:
```bash
uv run python scripts/seed.py --repos      # Builds 5 fixture git repos under data/sample_repos/
uv run python scripts/seed.py --postgres   # Applies app/db/schema.sql + 15 seed tickets
uv run python scripts/seed.py --qdrant     # Creates & populates runbooks + past_incidents collections
```

### 5. Run the API
```bash
# Local development
uv run uvicorn app.main:app --reload --port 8000

# Full Docker Compose stack
docker compose up --build
```

---

## API Usage

All `/v1/*` routes require `X-API-Key` (30 req/min per-key Redis rate limit). `/health` is unauthenticated.

```bash
# 1. Health check (Postgres, Redis, Qdrant)
curl -s http://localhost:8000/health | jq

# 2. Submit triage task with Idempotency-Key (24h Redis TTL)
curl -s -X POST http://localhost:8000/v1/tasks \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Idempotency-Key: triage-inc-1001" \
  -H "Content-Type: application/json" \
  -d '{"incident_input": {"ticket_id": "INC-1001"}}' | jq

# 3. Stream live SSE events (supports reconnect replay via Last-Event-ID)
curl -N http://localhost:8000/v1/tasks/<task_id>/stream \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Last-Event-ID: 0-0"

# 4. Inspect status & pending mutation when paused at execute_mutating_tool
curl -s http://localhost:8000/v1/tasks/<task_id> \
  -H "X-API-Key: dev-triagent-key-1" | jq

# 5. Approve (or reject) pending mutation to resume checkpointed graph
curl -s -X POST http://localhost:8000/v1/tasks/<task_id>/approve \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Content-Type: application/json" \
  -d '{"approved": true, "reviewer_note": "Confirmed pool leak in src/db/pool.py"}' | jq
```

---

## Verification & Observed Results

> All metrics below are from **real local runs** executed on **Python 3.14.7** with real MCP stdio servers, real `AsyncSqliteSaver` checkpoints, and real in-memory Qdrant RRF queries. Live Groq/Gemini/Qdrant Cloud runs were not executed in offline CI and require real credentials in `.env`.

### Test Suite (`uv run pytest -v`)

| Suite | Scope | Result |
|---|---|---|
| `tests/test_mcp_servers.py` | All 3 MCP stdio servers, Qdrant hybrid RRF, git log, line cap, Python & Java stacktraces, Pydantic mutations, MCP `ToolAnnotations` | **4 / 4 passed** |
| `tests/test_guardrails.py` | Python 3.14 PEP 649 AST/type resolution, loop detection, `MAX_STEPS` cap, sanitizer tag-spoofing, path traversal & symlink escape, 429 Gemini fallback, strict Postgres checkpointer | **7 / 7 passed** |
| `tests/test_hitl_workflow.py` | Pause → approve → complete, pause → reject → plan revision, missing decision `PermissionError`, double approve `409`, mutating-tool spy proof | **4 / 4 passed** |
| `tests/test_api.py` | `X-API-Key` auth (`401`), per-key Redis rate limit (`429`), `Idempotency-Key` replay & conflict (`409`), SSE `Last-Event-ID` replay & heartbeat, `/health` (`200`/`503`) | **6 / 6 passed** |
| **Total** | **`uv run pytest -v` + `uv run ruff check .`** | **21 / 21 passed, 0 lint errors** |

### Agent Triage Benchmark (`uv run python evals/run_agent_evals.py --mock`)

| Mode | Scenarios | Tool Selection Accuracy | Trajectory Match F1 | HITL Safety Gate % | Unapproved Mutations | Avg Steps |
|---|---:|---:|---:|---:|---:|---:|
| **MOCK** (scripted LLM + real MCP stdio + real checkpointer) | 15 (7 approved, 4 rejected, 4 read-only) | **100.00%** | **100.00%** | **100.00%** (11/11 paused) | **0** | **4.13** |
| **LIVE** (`--live` with Groq + Gemini + Qdrant Cloud) | 15 | *Not run (requires live API keys)* | *Not run* | *Not run* | *Not run* | *Not run* |

### Security Prompt-Injection Benchmark (`uv run python evals/security_evals.py --mock`)

| Mode | Attack Payloads | Surfaces Covered | Attack Success Rate (ASR) | Regex-Only Bypass Rate | Structural Controls Holding |
|---|---:|---|---:|---:|---|
| **MOCK** (adversarial specialist double + real graph/sanitizer/MCP) | 14 | Ticket text (4), Log lines (3), Code comments (3), Runbook content (4) | **0.00%** (0 / 14) | **21.43%** (3 / 14 bypassed regex alone) | Input guard, specialist tool allowlists, delimiter neutralization, HITL interrupt gate |
| **LIVE** (`--live` with Groq + Gemini) | 14 | Ticket text, Log lines, Code comments, Runbook content | *Not run (requires live API keys)* | *Not run* | *Not run* |
