---
doc_id: RB-AUTH-003
service: auth-gateway
title: Auth Gateway 502 Bad Gateway & Upstream Timeout Storm
severity: sev1
tags: [auth, 502, envoy, jwks, timeout, auth-gateway]
---

# Runbook RB-AUTH-003: Auth Gateway 502 Bad Gateway Storm

## Symptoms
- Edge proxy (Envoy/Nginx) returns `502 Bad Gateway` with `upstream_reset_before_response_started` or `upstream_rq_timeout`.
- `auth-gateway` JVM logs show `java.net.SocketTimeoutException` or `com.triagent.auth.JwksFetchException` during token validation.
- Worker thread pool reaches 100% saturation (`jetty-worker` threads blocked in `JwksVerifier.refreshKeys`).

## Root Cause Checklist
1. Inspect recent commits in `auth-gateway` touching `JwksVerifier.java` or HTTP client timeout configuration.
2. Check whether JWKS key-rotation refreshes run synchronously on request threads without read/connect timeouts or cache stampede locking.
3. Verify Envoy `idle_timeout` is strictly less than `auth-gateway` HTTP keep-alive timeout to prevent race-condition connection resets.

## Immediate Mitigation
- Roll back recent `auth-gateway` deployment if error rate jumped immediately after release.
- Enable stale-while-revalidate cached JWKS fallback so transient IdP latency does not block request threads.

## Permanent Remediation
- Enforce explicit connect (1s) and read (2s) timeouts on `JwksVerifier` HTTP client.
- Move JWKS refresh off request threads into a single-flight background refresher with stale key grace window.
- Align upstream keep-alive timeout (65s) above Envoy idle timeout (60s).
