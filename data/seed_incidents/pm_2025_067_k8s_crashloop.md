---
doc_id: PM-2025-067
runbook_id: RB-K8S-005
service: payments-service
error_signature: "CrashLoopBackOff OOMKilled Exit Code 137 MemoryError"
date: 2025-08-09
severity: sev1
---

# Post-Mortem PM-2025-067: Payments Service Kubernetes CrashLoopBackOff (OOMKilled)

## Summary
On 2025-08-09, canary rollout of `payments-service` entered `CrashLoopBackOff` within 25 seconds of pod start across all 6 replicas (`Reason: OOMKilled, Exit Code: 137`).

## Error Signature
`CrashLoopBackOff: Last State Terminated Reason OOMKilled Exit Code 137 (MemoryError in preload_ledger)`

## Root Cause
`payments-service/src/payments/loader.py` added `preload_full_ledger()` during app startup to warm settlement caches, fetching all 4.5M historical rows into an in-memory Python list that exceeded the pod's 512MiB cgroup limit.

## Resolution
- Executed `kubectl rollout undo deployment/payments-service` per `RB-K8S-005`.
- Replaced eager full-table preload with bounded streaming pagination (`chunk_size=500`) and a 10,000-entry LRU cache.
