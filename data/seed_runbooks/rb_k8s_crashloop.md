---
doc_id: RB-K8S-005
service: payments-service
title: Kubernetes CrashLoopBackOff (OOMKilled / Startup Misconfiguration)
severity: sev1
tags: [kubernetes, crashloopbackoff, oomkilled, exit-137, payments-service]
---

# Runbook RB-K8S-005: Kubernetes CrashLoopBackOff Investigation

## Symptoms
- Pods in deployment `payments-service` cycle through `Running -> Error / OOMKilled -> CrashLoopBackOff`.
- `kubectl describe pod` shows `Last State: Terminated, Reason: OOMKilled, Exit Code: 137` OR `Exit Code: 1` with `KeyError` / `RuntimeError` during startup.
- Readiness probes fail continuously and rollout stalls (`ProgressDeadlineExceeded`).

## Root Cause Checklist
1. Distinguish Exit Code 137 (OOMKilled) from Exit Code 1 (application crash / missing Secret or ConfigMap key).
2. Inspect recent commits in `payments-service` touching `src/payments/loader.py`, startup bootstrap, or Kubernetes memory limits.
3. For Exit Code 137: look for unbounded eager preloading of full datasets/ledgers into memory during startup or missing pagination.
4. For Exit Code 1: check required environment secrets (`STRIPE_WEBHOOK_SECRET`, `PAYMENTS_SIGNING_KEY`) referenced at import or startup time.

## Immediate Mitigation
- Execute `kubectl rollout undo deployment/payments-service` if CrashLoopBackOff started immediately after a new image tag.
- If OOMKilled under legitimate traffic growth, temporarily increase container memory limit while deploying streaming/paginated fix.

## Permanent Remediation
- Replace eager full-table loading in `payments-service/src/payments/loader.py` with bounded cursor pagination (`chunk_size=500`) and LRU cache cap.
- Validate required Kubernetes Secret keys in CI deployment manifests before rollout.
