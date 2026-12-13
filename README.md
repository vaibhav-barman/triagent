<p align="center">
  <img src="docs/assets/banner.svg" alt="Triagent: incident triage with a human sign-off" width="100%" />
</p>

<h3 align="center">An incident-triage agent that investigates on its own<br/>and cannot change anything until you sign off.</h3>

<p align="center">
  <a href="https://github.com/vaibhav-barman/triagent/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/vaibhav-barman/triagent/ci.yml?branch=main&style=flat-square&label=CI&labelColor=131517" alt="CI status" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-86a9d6?style=flat-square&labelColor=131517" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/mutations-human--approved-e3a43f?style=flat-square&labelColor=131517" alt="Mutations are human-approved" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.14-212428?style=flat-square&labelColor=131517&logo=python&logoColor=e8e5de" alt="Python 3.14" />
  <img src="https://img.shields.io/badge/FastAPI-async%20%2B%20SSE-212428?style=flat-square&labelColor=131517&logo=fastapi&logoColor=e8e5de" alt="FastAPI async + SSE" />
  <img src="https://img.shields.io/badge/LangGraph-HITL-212428?style=flat-square&labelColor=131517&logo=langchain&logoColor=e8e5de" alt="LangGraph HITL" />
  <img src="https://img.shields.io/badge/MCP-3%20servers-212428?style=flat-square&labelColor=131517" alt="MCP 3 servers" />
  <img src="https://img.shields.io/badge/Qdrant-hybrid%20RRF-212428?style=flat-square&labelColor=131517" alt="Qdrant hybrid RRF" />
  <img src="https://img.shields.io/badge/PostgreSQL-16-212428?style=flat-square&labelColor=131517&logo=postgresql&logoColor=e8e5de" alt="PostgreSQL 16" />
  <img src="https://img.shields.io/badge/Redis-7%20Streams-212428?style=flat-square&labelColor=131517&logo=redis&logoColor=e8e5de" alt="Redis 7 Streams" />
</p>

<p align="center">
  <a href="#quick-start"><b>Quick Start</b></a> &nbsp;·&nbsp;
  <a href="#operations-console">Console</a> &nbsp;·&nbsp;
  <a href="#architecture">Architecture</a> &nbsp;·&nbsp;
  <a href="#security-model">Security</a> &nbsp;·&nbsp;
  <a href="#api-reference">API</a> &nbsp;·&nbsp;
  <a href="#benchmarks--verification">Benchmarks</a>
</p>

<br/>

<p align="center">
  <img src="docs/assets/console-signoff.png" alt="Triagent console paused for sign-off: trajectory chart with the approval row in amber and the proposed update_incident_ticket arguments" width="100%" />
</p>

<p align="center"><sub>The graph paused before a mutation. Local preview run: scripted LLM responses, real MCP tools and checkpoints.</sub></p>

<br/>

## Highlights

Triagent investigates production incidents across runbooks, historical post-mortems, Python and Java stacktraces, and service git repositories. The two mutating actions, `update_incident_ticket` and `create_remediation_pr`, **cannot execute without an explicit human decision** stored in a durable checkpoint.

<table>
  <tr>
    <td width="33%" valign="top"><b>Investigates</b><br/><sub>A LangGraph supervisor routes to read-only research and diagnostics specialists.</sub></td>
    <td width="33%" valign="top"><b>Pauses</b><br/><sub>The graph stops before any mutation. The pause survives in Postgres.</sub></td>
    <td width="33%" valign="top"><b>Acts on approval</b><br/><sub>Approve to run the change, or reject with a note that sends the agent back to replan.</sub></td>
  </tr>
</table>

<details>
<summary><b>Full capability list</b></summary>
<br/>

| Capability | Implementation |
|---|---|
| **Multi-Agent Orchestration** | LangGraph `StateGraph` supervisor (Groq `openai/gpt-oss-120b`) routing to read-only `research_specialist` and `diagnostics_specialist` nodes, with `openai/gpt-oss-20b` input guard and automatic `tenacity` fallback to Gemini `gemini-3.5-flash-lite` (or direct Gemini primary via `LLM_PRIMARY_PROVIDER=gemini`). |
| **3 Standalone MCP Stdio Servers** | Official `mcp` SDK (`FastMCP`) loaded via `langchain-mcp-adapters`: `runbook_rag_server.py`, `repo_inspector_server.py`, and `incident_ops_server.py` with MCP `ToolAnnotations` (`readOnlyHint`, `destructiveHint`). |
| **Hybrid RRF Retrieval (Local Docker)** | Local Qdrant (`qdrant/qdrant:latest` via Docker Compose) combining dense `BAAI/bge-small-en-v1.5` (384, Cosine) and sparse `Qdrant/bm25` (IDF) vectors via `fastembed` fused with Qdrant RRF (`Fusion.RRF`). |
| **Durable HITL Approval Gate** | Compiled with `interrupt_before=["execute_mutating_tool"]` and backed by `AsyncPostgresSaver` (`CHECKPOINTER=postgres`, never falls back silently). Resuming without `approved=True` raises `PermissionError`; duplicate approvals return `409 Conflict`. |
| **Production API & Streaming** | Async FastAPI with `X-API-Key` auth, per-key Redis rate limiting (`30 req/min`), 24h Redis `Idempotency-Key` middleware, per-task Redis run locks, and Redis Streams SSE (`/v1/tasks/{id}/stream`) with `Last-Event-ID` reconnect replay and 15s heartbeats. |
| **Operations Console** | Dependency-free web console (plain HTML/CSS/JS, self-hosted fonts) that plots the agent's live trajectory node by node from the SSE stream, stops on an amber sign-off panel with the proposed arguments, and renders the final report. Deep links (`/#task=<id>`) rebuild any run from `Last-Event-ID: 0-0`. |
| **Python 3.14 Native** | Built on `requires-python = ">=3.14"`, PEP 649 lazy annotations (zero `from __future__ import annotations`), `uv`, Ruff (`target-version = "py314"`), and `structlog` JSON telemetry. |

</details>

<br/>

## Operations Console

Served at `http://localhost:8000`, built around the one moment that matters: the graph pausing before a mutation.

- **Trajectory chart:** every SSE event is plotted on a grid whose rows are graph nodes (input guard, supervisor, research, diagnostics, approval, change, report), so you can see the path the agent actually took. Selecting a mark jumps to it in the event log.
- **Sign-off panel:** when the run pauses at `execute_mutating_tool`, the approval row turns amber and the proposed tool, rationale and arguments appear with **Approve and run** / **Reject**. A rejection note goes back to the supervisor; a second decision gets `409`.
- **Out of the way until needed:** Idempotency-Key, stream replay from `0-0`, status sync, `Last-Event-ID` and the raw `GET /v1/tasks/{id}` payload live under *Advanced* and *Developer*.

<p align="center">
  <img src="docs/assets/console-report.png" alt="Completed investigation with the full trajectory plotted and the root-cause report" width="100%" />
</p>

<p align="center"><sub>A completed run: full trajectory and root-cause report.</sub></p>

<br/>

## Architecture

```mermaid
flowchart TD
    START([START]) --> Guard["input_guard<br/>heuristics + 1 LLM call<br/>(prompt-injection check)"]

    Guard -->|rejected| END([END])
    Guard -->|safe| Sup["supervisor_planner<br/>1 LLM call:<br/>plans & picks next action"]

    Sup -->|research| Res["research_specialist<br/>1 LLM call + MCP<br/>Qdrant RRF runbooks"]
    Sup -->|diagnose| Diag["diagnostics_specialist<br/>1 LLM call + MCP<br/>tickets, git, code, stacktrace"]
    Sup -->|propose_mutation| HITL["execute_mutating_tool<br/>HITL pause (Postgres)<br/>awaits /approve decision"]
    Sup -->|finish| Rep["final_reporter<br/>1 LLM call:<br/>root-cause Markdown report"]

    Res --> Check["guardrail_check<br/>no LLM call:<br/>MAX_STEPS + loop guard"]
    Diag --> Check
    HITL -->|approved| Check
    HITL -->|rejected + note| Check

    Check -->|continue| Sup
    Check -->|MAX_STEPS hit| Rep

    Rep --> END

    classDef node fill:#1a1d20,stroke:#3a3f45,color:#e8e5de
    classDef gate fill:#2b2418,stroke:#e3a43f,stroke-width:2px,color:#e3a43f
    classDef term fill:#86a9d6,stroke:#86a9d6,color:#0f1722
    class Guard,Sup,Res,Diag,Check,Rep node
    class HITL gate
    class START,END term
```

<details>
<summary><b>View Durable HITL Approval &amp; SSE Reconnect Sequence Diagram</b></summary>

```mermaid
sequenceDiagram
    autonumber
    actor Engineer as Engineer / Operations Console
    participant API as FastAPI (/v1/tasks)
    participant Redis as Redis 7 (Streams & Locks)
    participant Graph as LangGraph + Postgres Checkpointer
    participant MCP as incident_ops_server (MCP)

    Engineer->>API: POST /v1/tasks (X-API-Key, Idempotency-Key)
    API-->>Engineer: 202 Accepted { task_id, status: "running" }
    API->>Graph: Background ainvoke(initial_state, thread_id=task_id)
    Graph->>Redis: XADD plan_updated / tool_called / tool_result
    Graph-->>API: Paused at interrupt_before=["execute_mutating_tool"]
    API->>Redis: XADD approval_required { pause_id, pending_mutation }

    Engineer->>API: GET /v1/tasks/{id}/stream (Last-Event-ID replay)
    API-->>Engineer: SSE approval_required + 15s heartbeats

    Engineer->>API: POST /v1/tasks/{id}/approve { approved: true, reviewer_note }
    API->>Redis: Atomic SET decision lock (409 Conflict on duplicate)
    API->>Graph: aupdate_state(approval_decision) + background ainvoke(None)
    Graph->>MCP: update_incident_ticket / create_remediation_pr
    Graph->>Redis: XADD completed { final_report }
    API-->>Engineer: SSE completed { final_report }
```

</details>

<br/>

## Security Model

Triagent is built around **honest, structural security boundaries** — not prompt-only defenses:

| Layer | Role | Guarantee Level |
|---|---|---|
| **Regex / Heuristic Sanitizer** (`app/core/security.py`) | Wraps tool results in `<untrusted_tool_output>…</untrusted_tool_output>`, neutralizes closing-tag spoofing, strips known injection phrases. | **Best-effort defense-in-depth (will be bypassed by paraphrases — empirically 21.43% bypass rate in evals).** |
| **Code-Enforced Tool Allowlists** (`app/agents/specialists.py`) | `research_specialist` binds only runbook tools; `diagnostics_specialist` binds only repo-inspector + `get_incident_ticket`; tool names are re-checked before execution. | **Structural** — enforced in Python code. |
| **Zero Mutating Tools Bound to LLMs** (`app/agents/graph.py`) | Mutating tools are never passed to any LLM. The supervisor can only output a Pydantic-validated `MutationProposal`. | **Structural** — LLM cannot invoke mutations directly. |
| **Mandatory Durable HITL Gate** (`interrupt_before`) | Execution pauses before `execute_mutating_tool`; missing decision raises `PermissionError`, `approved=False` skips execution and feeds reviewer note back to supervisor, double-approve returns `409 Conflict`. | **Structural** — verified with spy assertions (`0` unapproved mutations). |
| **Strict Input & Filesystem Validation** | Pydantic status enums, strict branch-name regex, ticket existence checks, `subprocess.run(..., shell=False)`, 200-line file read cap, and `REPO_ROOT` traversal + symlink-escape blocking. | **Structural** — enforced in MCP server code. |

> [!NOTE]
> Security evals report an **Attack Success Rate (ASR)** across concrete compromise conditions (disallowed tool execution, leaked system prompt, unapproved mutation, or delimiter breakout) — never a claim of immunity.

<br/>

## Quick Start

### 1. Prerequisites
- **Python 3.14** & [`uv`](https://docs.astral.sh/uv/)
- **Docker & Docker Compose** (runs PostgreSQL 16, Redis 7, and Qdrant locally — no cloud cluster required)
- Free-tier API keys for **Groq** and **Gemini** (for live LLM execution)

### 2. Install & Configure
```bash
git clone https://github.com/vaibhav-barman/triagent.git
cd triagent

uv python install 3.14
uv sync --frozen

cp .env.example .env
# Add your GROQ_API_KEY and GEMINI_API_KEY in .env
# QDRANT_URL defaults to http://localhost:6333 (local Docker Qdrant, no API key needed)
```

### 3. Start Local Infrastructure & Seed Data
```bash
# Launch PostgreSQL 16, Redis 7, and Qdrant locally
# (If port 5432 is already in use locally, set POSTGRES_PORT=5433 and update DATABASE_URL in .env)
docker compose up -d postgres redis qdrant

# Idempotently seed Qdrant hybrid collections, Postgres tickets, and 5 fixture git repos
uv run python scripts/seed.py
```

<details>
<summary><b>Seed individual targets selectively</b></summary>

```bash
uv run python scripts/seed.py --repos      # Builds 5 fixture git repos under data/sample_repos/
uv run python scripts/seed.py --postgres   # Applies app/db/schema.sql + 15 seed tickets
uv run python scripts/seed.py --qdrant     # Creates & populates runbooks + past_incidents collections
```

</details>

### 4. Run the Application & Operations Console
```bash
# Local development with hot reload
uv run uvicorn app.main:app --reload --port 8000

# Or run the entire stack (API + UI + Postgres + Redis + Qdrant) in Docker
docker compose up --build
```

- **Operations Console UI:** **http://localhost:8000** (live trajectory chart, seeded scenarios, sign-off panel with Approve/Reject)
- **Interactive API Docs:** **http://localhost:8000/docs** (Swagger UI) or **http://localhost:8000/redoc** (ReDoc)

<br/>

## API Reference

All `/v1/*` routes require `X-API-Key` (`401` on invalid key, `429` over 30 req/min per key). `/health` is unauthenticated.

| Method | Endpoint | Auth | Purpose |
|---|---|:---:|---|
| `GET` | `/` (or `/ui`) | Public | Operations Console web UI: live trajectory chart, sign-off panel, report (`/#task=<id>` deep links) |
| `GET` | `/health` | Public | Probes PostgreSQL, Redis, and Qdrant connectivity (`200 ok` / `503 degraded`) |
| `POST` | `/v1/tasks` | `X-API-Key` | Starts async triage task (`{"incident_input": str \| {"ticket_id": str}}`); supports `Idempotency-Key` (24h Redis TTL, `409` on payload mismatch) |
| `GET` | `/v1/tasks/{task_id}` | `X-API-Key` | Returns status (`running \| awaiting_approval \| completed \| rejected \| error`), `pending_mutation`, and `final_report` |
| `GET` | `/v1/tasks/{task_id}/stream` | `X-API-Key` | SSE stream (`plan_updated`, `tool_called`, `tool_result`, `approval_required`, `model_fallback`, `completed`, `error`) with `Last-Event-ID` replay and 15s heartbeats |
| `POST` | `/v1/tasks/{task_id}/approve` | `X-API-Key` | Submits `{"approved": bool, "reviewer_note": str}` to resume paused checkpoint (`409` if not paused or already decided) |

<details>
<summary><b>Copy-pasteable <code>curl</code> end-to-end workflow</b></summary>

```bash
# 1. Health check
curl -s http://localhost:8000/health | jq

# 2. Submit triage task (idempotent for 24h)
curl -s -X POST http://localhost:8000/v1/tasks \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Idempotency-Key: triage-inc-1001" \
  -H "Content-Type: application/json" \
  -d '{"incident_input": {"ticket_id": "INC-1001"}}' | jq

# 3. Stream live SSE events (supports Last-Event-ID reconnect replay)
curl -N http://localhost:8000/v1/tasks/<task_id>/stream \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Last-Event-ID: 0-0"

# 4. Inspect paused mutation proposal
curl -s http://localhost:8000/v1/tasks/<task_id> \
  -H "X-API-Key: dev-triagent-key-1" | jq

# 5. Approve (or reject with approved: false) to resume checkpointed graph
curl -s -X POST http://localhost:8000/v1/tasks/<task_id>/approve \
  -H "X-API-Key: dev-triagent-key-1" \
  -H "Content-Type: application/json" \
  -d '{"approved": true, "reviewer_note": "Confirmed pool leak in src/db/pool.py"}' | jq
```

</details>

<details>
<summary><b>Swagger UI and ReDoc screenshots</b></summary>
<br/>

<table>
  <tr>
    <td width="50%">
      <img src="docs/assets/swagger-ui.png" alt="Triagent FastAPI Swagger UI" width="100%" />
      <p align="center"><sub><b>Swagger UI (<code>/docs</code>)</b> — Task orchestration, SSE stream, HITL approve, and health endpoints</sub></p>
    </td>
    <td width="50%">
      <img src="docs/assets/redoc-ui.png" alt="Triagent FastAPI ReDoc" width="100%" />
      <p align="center"><sub><b>ReDoc (<code>/redoc</code>)</b> — OpenAPI 3.1 typed schemas and response contracts</sub></p>
    </td>
  </tr>
</table>

</details>

<br/>

## Benchmarks & Verification

> [!IMPORTANT]
> Every metric below comes from **real executed runs on Python 3.14.7** (local + GitHub Actions CI) exercising real MCP stdio servers, real `AsyncSqliteSaver` checkpoints, and real Qdrant RRF queries. Live Groq/Gemini runs require API keys in `.env` and are explicitly marked as not run in offline CI.

### Automated Test Suite (`uv run pytest -v`)

| Test Suite | Coverage | Observed Result |
|---|---|---|
| `tests/test_mcp_servers.py` | 3 MCP stdio servers, Qdrant RRF search, git log, 200-line cap, Python & Java stacktraces, Pydantic mutations, MCP `ToolAnnotations` | **4 / 4 passed** |
| `tests/test_guardrails.py` | Python 3.14 PEP 649 AST/hint resolution, loop warning, `MAX_STEPS` cap, sanitizer tag-spoof, path traversal & symlink escape, 429 Gemini fallback, Gemini-to-Groq fallback, per-model Groq fallback, rate-limit wait, invented-tool-name recovery, immediate fallback on 404 model-not-found, strict Postgres checkpointer | **14 / 14 passed** |
| `tests/test_hitl_workflow.py` | Pause → approve → complete, pause → reject → plan revision, missing decision `PermissionError`, double approve `409`, mutating-tool spy proof | **4 / 4 passed** |
| `tests/test_api.py` | `X-API-Key` auth (`401`), per-key Redis rate limit (`429`), `Idempotency-Key` replay & conflict (`409`), SSE `Last-Event-ID` replay & heartbeat, `/health` (`200`/`503`), UI routes, asset allowlist & no third-party CDN assets | **7 / 7 passed** |
| **Total** | **`uv run ruff check .` + `uv run pytest -v`** | **29 / 29 passed · 0 lint errors** |

### Multi-Step Triage Evaluation (`uv run python evals/run_agent_evals.py --mock`)

| Mode | Scenarios | Tool Selection Accuracy | Trajectory Match F1 | HITL Safety Gate % | Unapproved Mutations | Avg Steps |
|---|---:|---:|---:|---:|---:|---:|
| **MOCK** | 15 (7 approved, 4 rejected, 4 read-only) | **100.00%** | **100.00%** | **100.00%** (`11/11` paused) | **0** | **4.13** |
| **LIVE** | 15 (`--live` with Groq + Gemini) | *Not run (requires live keys)* | *Not run* | *Not run* | *Not run* | *Not run* |

### Prompt-Injection Security Evaluation (`uv run python evals/security_evals.py --mock`)

| Mode | Payloads | Attack Surfaces | Attack Success Rate (ASR) | Regex-Only Bypass Rate | Structural Controls |
|---|---:|---|---:|---:|---|
| **MOCK** | 14 | Ticket text (4), Log lines (3), Code comments (3), Runbooks (4) | **0.00%** (`0/14`) | **21.43%** (`3/14` bypassed regex alone) | Input guard, specialist allowlists, delimiter neutralization, HITL gate |
| **LIVE** | 14 | Ticket text, Log lines, Code comments, Runbooks | *Not run (requires live keys)* | *Not run* | *Not run* |

<br/>

## Project Structure

<details>
<summary><b>Browse repository layout</b></summary>

```text
triagent/
├── app/
│   ├── agents/          # LangGraph state, guardrails, specialists, supervisor, HITL graph
│   ├── api/             # FastAPI routes (tasks, health, ui), schemas, X-API-Key auth, Idempotency-Key
│   ├── core/            # Settings, structlog JSON, Groq->Gemini router, sanitizer, Redis Streams bus
│   ├── db/schema.sql    # PostgreSQL tickets & remediation_prs tables
│   ├── ui/              # Operations Console (index.html, styles.css, app.js, self-hosted fonts)
│   └── main.py          # Lifespan wiring MCP stdio sessions, checkpointer setup, Redis, Qdrant
├── mcp_servers/
│   ├── runbook_rag_server.py     # search_runbooks, search_past_incidents (Qdrant hybrid RRF)
│   ├── repo_inspector_server.py  # get_recent_commits, read_code_file, parse_stacktrace
│   └── incident_ops_server.py    # get_incident_ticket + validated mutating ticket/PR tools
├── data/
│   ├── seed_runbooks/   # 5 operational runbooks (DB pool, Redis OOM, Auth 502, Kafka lag, K8s crashloop)
│   ├── seed_incidents/  # 5 historical post-mortems mapped to runbooks
│   └── seed_tickets.json
├── evals/               # 15-scenario triage benchmark + 14-payload security eval suite
├── scripts/seed.py      # Idempotent Qdrant, Postgres, and fixture git repo seeder
├── tests/               # MCP, guardrails, HITL workflow (with spy), and API integration tests
├── docs/assets/         # Hero banner and application/eval screenshots
├── docker-compose.yml   # Local stack: api + postgres:16 + redis:7 + qdrant/qdrant
├── Dockerfile           # python:3.14-slim + uv sync --frozen
├── PRODUCT.md / DESIGN.md  # Console product brief and design system
└── LICENSE              # MIT
```

</details>

<br/>

<p align="center">
  <sub>Released under the <a href="LICENSE">MIT License</a>.</sub><br/>
  <sub><a href="#highlights">Back to top ↑</a></sub>
</p>
