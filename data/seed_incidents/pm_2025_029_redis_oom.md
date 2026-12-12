---
doc_id: PM-2025-029
runbook_id: RB-REDIS-002
service: session-cache
error_signature: "redis.exceptions.ResponseError: OOM command not allowed when used memory > 'maxmemory'"
date: 2025-03-29
severity: sev1
---

# Post-Mortem PM-2025-029: Session Cache Redis OOM Outage

## Summary
On 2025-03-29, user logins failed globally for 19 minutes after Redis shard `session-cache-01` hit its 4GB `maxmemory` ceiling with `maxmemory-policy noeviction`.

## Error Signature
`redis.exceptions.ResponseError: OOM command not allowed when used memory > 'maxmemory'`

## Root Cause
Commit in `session-cache/src/cache/store.py` migrated `setex()` to `set()` during a client upgrade and accidentally dropped the `ex=SESSION_TTL_SECONDS` parameter. Over 11 hours, 6.2 million ephemeral OAuth state keys accumulated with `TTL = -1`.

## Resolution
- Applied `RB-REDIS-002` `SCAN` + `EXPIRE` sweep to reclaim 2.8GB of orphaned session keys.
- Restored `ex=self.default_ttl` in `src/cache/store.py` and switched cluster policy to `volatile-lru`.
