---
doc_id: RB-KAFKA-004
service: billing-worker
title: Kafka Consumer Lag Spike & Rebalance Storm
severity: sev2
tags: [kafka, consumer-lag, rebalance, commit-failed, billing-worker]
---

# Runbook RB-KAFKA-004: Kafka Consumer Lag Spike & Rebalance Storm

## Symptoms
- Prometheus alert `KafkaConsumerGroupLagHigh` fires for group `billing-invoice-processors` (lag > 50,000 messages across partitions).
- Worker logs emit `org.apache.kafka.clients.consumer.CommitFailedException: Offset commit cannot be completed since the consumer is not part of an active group for auto partition assignment`.
- Repeated `Revoking previously assigned partitions` / `Successfully joined group` cycles every 5 minutes.

## Root Cause Checklist
1. Inspect recent commits in `billing-worker` touching `InvoiceConsumer.java` or consumer configuration.
2. Check whether per-record processing exceeds `max.poll.interval.ms` due to unbounded synchronous retries on poison-pill messages.
3. Verify `max.poll.records` batch size is bounded so a full batch completes well within `max.poll.interval.ms`.

## Immediate Mitigation
- Route failing poison-pill records to dead-letter topic `billing.invoices.dlq` after bounded retry attempts (max 3).
- Temporarily decrease `max.poll.records` from 500 to 50 and increase `max.poll.interval.ms` if downstream payment provider latency is elevated.

## Permanent Remediation
- Cap retry attempts in `InvoiceConsumer.processRecord()` and publish unrecoverable records to `billing.invoices.dlq`.
- Add circuit breaker metrics and alert when poll-loop duration exceeds 50% of `max.poll.interval.ms`.
