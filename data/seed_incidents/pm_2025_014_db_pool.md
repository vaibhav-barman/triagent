---
doc_id: PM-2025-014
runbook_id: RB-DB-001
service: orders-api
error_signature: "sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached"
date: 2025-02-14
severity: sev1
---

# Post-Mortem PM-2025-014: Orders API Connection Pool Exhaustion

## Summary
On 2025-02-14, `orders-api` suffered a 28-minute outage returning HTTP 503 for 84% of checkout requests after deploy `v2.19.4` introduced an unclosed SQLAlchemy session inside `orders-api/src/db/pool.py`.

## Error Signature
`sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached, connection timed out, timeout 30.00`

## Root Cause
In `checkout_session()` (`src/db/pool.py`), an early return when inventory validation raised `InventoryCheckError` bypassed `session.close()`, leaving connections checked out in `idle in transaction` state until the entire pool (10 + 20 overflow) exhausted within 4 minutes.

## Resolution
- Followed `RB-DB-001` to terminate idle transactions and roll back `v2.19.4`.
- Refactored `src/db/pool.py` to wrap checkout in a `try/finally` context manager and set `idle_in_transaction_session_timeout = '30s'`.
