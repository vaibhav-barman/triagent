---
doc_id: PM-2025-053
runbook_id: RB-KAFKA-004
service: billing-worker
error_signature: "org.apache.kafka.clients.consumer.CommitFailedException: Offset commit cannot be completed"
date: 2025-06-18
severity: sev2
---

# Post-Mortem PM-2025-053: Billing Worker Kafka Consumer Lag & Rebalance Storm

## Summary
On 2025-06-18, `billing-worker` consumer group `billing-invoice-processors` accumulated 140,000 messages of lag over 90 minutes, delaying invoice dispatch.

## Error Signature
`org.apache.kafka.clients.consumer.CommitFailedException: Offset commit cannot be completed since the consumer is not part of an active group`

## Root Cause
A malformed enterprise invoice triggered an unbounded `while (true)` retry loop in `billing-worker/src/main/java/com/triagent/billing/InvoiceConsumer.java`. Processing exceeded `max.poll.interval.ms` (300s), causing Kafka coordinator eviction, partition rebalance storms, and repeated redelivery of the same poison-pill record.

## Resolution
- Followed `RB-KAFKA-004`: bounded retries to 3 attempts and routed failed records to `billing.invoices.dlq`.
- Reduced `max.poll.records` to 50 and added consumer poll duration alerting.
