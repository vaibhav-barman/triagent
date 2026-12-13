# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Python 3.14 managed with `uv`. CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs exactly these four checks. All of them must pass:

```bash
uv sync --frozen                                   # install (dev group included)
uv run ruff check .                                # lint (line-length 100, rules E,F,I,B,UP)
uv run pytest -v                                   # all tests (asyncio_mode=auto)
uv run python evals/run_agent_evals.py --mock      # 15-scenario triage eval, scripted LLM
uv run python evals/security_evals.py --mock       # prompt-injection eval, reports ASR
```

Single test: `uv run pytest tests/test_hitl_workflow.py::test_name -v`

Tests need no external services. They use fakeredis, `AsyncSqliteSaver`, a seeded SQLite DB in place of Postgres, in-memory Qdrant (`QDRANT_URL=:memory:`) and deterministic embeddings (`TRIAGENT_TEST_DETERMINISTIC_EMBEDDINGS=1`). All of this is wired up by the `mcp_env` fixture in [tests/conftest.py](tests/conftest.py), which also calls `clear_settings_cache()` and `runbook_rag_server.reset_backend()`. Do the same in any new test that changes env-driven settings.

Running locally:
```bash
docker compose up -d postgres redis qdrant
uv run python scripts/seed.py            # idempotent; --repos / --postgres / --qdrant for one target
uv run uvicorn app.main:app --reload --port 8000   # UI at /, docs at /docs, dev key: dev-triagent-key-1
```

## Architecture

A LangGraph supervisor graph triages incidents. Its tools come from three MCP stdio servers. A durable human-in-the-loop (HITL) gate guards every mutating action. `SPEC.md`, if present locally, is the original build spec; it is gitignored, so don't rely on it existing.

**Graph** ([app/agents/graph.py](app/agents/graph.py)): `input_guard` → `supervisor_planner` → one of `research_specialist` / `diagnostics_specialist` / `execute_mutating_tool` / `final_reporter`. Specialist and mutation nodes go through `guardrail_check`, which enforces `MAX_STEPS` and the repeated-`(tool, args_hash)` loop warning, then return to the supervisor. State lives in [app/agents/state.py](app/agents/state.py). Keep `tool_history` entries as dicts, not tuples, so checkpoints serialize.

**MCP tools**: [graph.py](app/agents/graph.py) `load_mcp_tool_registry` starts each server in [mcp_servers/](mcp_servers/) as a subprocess (`sys.executable <server>.py`, cwd = project root, env passed through). `ToolRegistry` in [app/agents/specialists.py](app/agents/specialists.py) sorts the tools into the `RESEARCH_ALLOWED_TOOLS`, `DIAGNOSTICS_ALLOWED_TOOLS` and `MUTATING_ALLOWED_TOOLS` allowlists. `incident_ops_server` supports both `postgresql://` and `sqlite:///` `DATABASE_URL`s; tests use the SQLite one.

**Security invariants (structural; don't weaken them):**
- Mutating tools (`update_incident_ticket`, `create_remediation_pr`) are never bound to an LLM. The supervisor can only emit a Pydantic `MutationProposal`. Only `execute_mutating_tool` calls those tools.
- The graph is compiled with `interrupt_before=["execute_mutating_tool"]`. The node itself raises `PermissionError` unless `approval_decision["approved"]` is a bool. If it is `False`, the tool is skipped and the reviewer note goes back to the supervisor.
- Specialists re-check tool names against their allowlist before executing.
- Every tool output passes through `sanitize_tool_output()` ([app/core/security.py](app/core/security.py)). That regex layer is best-effort only; the README and evals say so openly.
- `CHECKPOINTER=postgres|sqlite` is chosen explicitly in `create_checkpointer`. Never add a silent fallback.
- `read_code_file` is capped at 200 lines and blocks traversal and symlink escape outside `REPO_ROOT`. Subprocesses use `shell=False`.

**LLM routing** ([app/core/llm_router.py](app/core/llm_router.py)): Groq is primary (`openai/gpt-oss-120b` for planner/diagnostics, `openai/gpt-oss-20b` for the guard); `LLM_PRIMARY_PROVIDER=gemini` makes Gemini primary. `tenacity` retries 429, timeout and connection errors, then the router moves to the next model in `_model_chain` (either provider can be the fallback; 404 and 5xx move on at once). Each switch is published as a `model_fallback` event through `router.on_fallback`, wired in `app/main.py`. Evals and tests inject a scripted `LLMRouter`.

**API** ([app/main.py](app/main.py)): `create_app(...)` accepts injected redis, LLM router, tool registry, checkpointer and health probes, which is how tests build the app. The lifespan starts Redis, Qdrant, the MCP sessions and the checkpointer, then compiles the graph into `app.state.runtime` (`AppRuntime`). Graph runs happen in background tasks keyed by `thread_id = task_id`, with a Redis run lock per task. Events go to one Redis Stream per task through `TaskEventBus` ([app/core/events.py](app/core/events.py)). SSE replays them from `Last-Event-ID`. `/approve` takes an atomic decision lock (a second decision returns 409), then calls `aupdate_state` and `ainvoke(None)`. `/v1/*` routes require `X-API-Key`, with a per-key rate limit and `Idempotency-Key` middleware ([app/api/idempotency.py](app/api/idempotency.py)). [app/api/routes/ui.py](app/api/routes/ui.py) serves the static Operations Console in [app/ui/](app/ui/) through an explicit asset allowlist.

**Operations Console** ([app/ui/](app/ui/)): plain HTML/CSS/JS with no build step. Every new served file (including fonts in `app/ui/fonts/`) must be added to `_STATIC_ASSETS` in [ui.py](app/api/routes/ui.py), and the console must not load third-party CDN assets (a test checks this). In [app.js](app/ui/app.js), `plotEvent()` maps SSE events to the trajectory chart's rows: when the backend adds an event type or node name, update `NODE_ROW` / `plotEvent` and `describeEvent` together. The visual system is recorded in `DESIGN.md` (colors, type, the amber-only-for-sign-off rule) and the product brief in `PRODUCT.md`. Read both before changing the UI.

## Conventions

- Python 3.14 / PEP 649: never add `from __future__ import annotations`. A test checks that the TypedDict and Pydantic hints resolve.
- Settings come from `get_settings()` (cached pydantic-settings, reads `.env`).
- Logging uses `structlog` JSON. Bind context such as `task_id` and node name instead of formatting it into messages.
- README benchmark numbers must come from real runs. Label results mock or live, and never report a live result that wasn't run.
