---
doc_id: RB-DB-001
service: orders-api
title: PostgreSQL Connection Pool Exhaustion
severity: sev1
tags: [postgres, sqlalchemy, pgbouncer, pool-exhaustion, orders-api]
---

# Runbook RB-DB-001: PostgreSQL Connection Pool Exhaustion

## Symptoms
- Application logs emit `sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached, connection timed out`.
- HTTP 503 / 504 spikes on `orders-api` endpoints (`POST /orders`, `GET /orders/{id}`).
- `pg_stat_activity` shows high counts of sessions stuck in `idle in transaction`.
- Database CPU remains moderate while application request latency climbs past 30s.

## Root Cause Checklist
1. Inspect recent commits in `orders-api` touching `src/db/pool.py` or `src/orders/repository.py`.
2. Check for database sessions acquired without a context manager or missing `session.close()` on exception paths.
3. Verify external HTTP calls are not executed while holding an open database transaction.
4. Confirm PgBouncer `default_pool_size` and SQLAlchemy `pool_size` / `max_overflow` / `pool_pre_ping` settings.

## Immediate Mitigation
- Terminate transactions stuck in `idle in transaction` older than 5 minutes via `pg_terminate_backend(pid)`.
- Enable PgBouncer transaction pooling if currently set to session pooling.
- Scale down runaway batch workers sharing the same DB role.

## Permanent Remediation
- Ensure all DB sessions use `with session_factory() as session:` and release connections before external I/O.
- Set `idle_in_transaction_session_timeout = '30s'` on the `orders_app` Postgres role.
- Open a remediation PR fixing the leaked connection path and add a regression test asserting checked-out pool count returns to zero on error.
