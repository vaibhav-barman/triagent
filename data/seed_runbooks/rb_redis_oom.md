---
doc_id: RB-REDIS-002
service: session-cache
title: Redis Out-of-Memory (OOM) Eviction & Maxmemory Saturation
severity: sev1
tags: [redis, oom, maxmemory, ttl, session-cache]
---

# Runbook RB-REDIS-002: Redis Out-of-Memory (OOM) Saturation

## Symptoms
- Application throws `redis.exceptions.ResponseError: OOM command not allowed when used memory > 'maxmemory'`.
- `session-cache` login and token-refresh writes fail with HTTP 500 while read paths partially succeed.
- Redis `INFO memory` reports `used_memory` >= `maxmemory` and `evicted_keys` remains `0` under `maxmemory-policy noeviction`.

## Root Cause Checklist
1. Inspect recent commits in `session-cache` touching `src/cache/store.py` or key-serialization helpers.
2. Check for `redis.set(...)` calls written without an `ex` / `px` TTL argument, creating immortal keys.
3. Run `redis-cli --bigkeys` and sample `TTL <key>` to identify key prefixes returning `-1` (no expiration).
4. Verify `maxmemory-policy` is `volatile-lru` or `allkeys-lru` for pure cache clusters (never `noeviction` for ephemeral sessions).

## Immediate Mitigation
- Temporarily raise `maxmemory` by 25% if host RAM headroom allows, or switch cache-only shards to `volatile-lru`.
- Run bounded `SCAN` cleanup targeting orphaned session keys (`session:ephemeral:*`) with `TTL == -1` and apply `EXPIRE 1800`.

## Permanent Remediation
- Restore mandatory TTL (`ex=SESSION_TTL_SECONDS`) on all session and rate-limit writes in `session-cache/src/cache/store.py`.
- Add unit tests verifying every `set` call sets a positive TTL <= 86400s.
- Configure memory utilization alert at 75% `used_memory / maxmemory`.
