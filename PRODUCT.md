# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary: people evaluating the project** (recruiters, hiring engineers, reviewers) who open the Operations Console for a few minutes to understand what Triagent does and whether it is well built. They need to see the mechanism work, not read about it.
- **Secondary: on-call engineers** triaging a production incident: start an investigation from a ticket ID or free-text alert, watch the agent gather evidence, and approve or reject any mutating action it proposes.

Priority confirmed with the owner: both audiences, demo-first.

## Product Purpose

Triagent investigates production incidents on its own. It searches runbooks and past post-mortems, inspects service git history, code and stacktraces, and writes a root-cause report. It **structurally guarantees** that no mutating action (ticket update or remediation PR) runs without an explicit human approval that is persisted in a durable checkpoint. Success means a viewer understands the "investigate → durable pause → human decision → report" loop within one session, and an operator can complete that loop without friction.

## Positioning

Safety comes from structure, not prompts: mutating tools are never bound to an LLM; the graph halts at `execute_mutating_tool` on a Postgres checkpoint; duplicate decisions return 409. The console should make this pause and decision visible as the central moment.

## Operating Context

- FastAPI serves a single-page console at `/` alongside Swagger (`/docs`) and ReDoc (`/redoc`).
- Events arrive live over SSE from Redis Streams (`plan_updated`, `tool_called`, `tool_result`, `approval_required`, `completed`, `error`), with `Last-Event-ID` replay.
- Seeded demo incidents come from `data/seed_tickets.json` (e.g. INC-1001 orders-api DB pool exhaustion), including a prompt-injection case.
- Usually viewed on a laptop/desktop; mobile must still work.

## Capabilities and Constraints

- Plain static HTML/CSS/JS, no build step or framework; assets served through an allowlist in `app/api/routes/ui.py`.
- Every current console feature stays: presets, recent tasks (localStorage), API-key setting, Idempotency-Key, SSE replay, task sync, raw task JSON inspector, health status, copy task ID/report. Developer-oriented controls may move to less prominent places.
- Dark interface is a confirmed constraint.
- Terminology: task, investigation, approval / reviewer note, mutation, supervisor, research specialist, diagnostics specialist, input guard, report.

## Brand Commitments

- Name: **Triagent**. An existing README hero banner lives at `docs/assets/banner.svg`.
- Voice: precise, engineering-literal, honest about limits (e.g. the regex sanitizer is documented as best-effort).

## Evidence on Hand

- Real benchmark results from mock-mode evals and the test suite (README). Live-LLM results were **not run** and must never be shown as numbers.
- Seed tickets, runbooks, and post-mortems in `data/` are synthetic demo material.
- Screenshots in `docs/assets/`.

## Product Principles

1. Show the mechanism: the durable pause and the human decision are the center of the experience.
2. Honest by default: no invented metrics, every status means what the backend says.
3. Demo path first, full tool underneath: one obvious way to see it work; power features stay reachable.
4. Structural over decorative: every element carries state or action.

## Accessibility & Inclusion

Keyboard-operable throughout, visible focus, WCAG AA contrast, `prefers-reduced-motion` respected, live regions for streaming status.
