# Observability: traces, metrics, health, alerts and SLOs

Everything here is **measured in the running process or read from the database**. Values that come from the DEMO / SYNTHETIC dataset or from mock adapters are labelled (`is_mock_data`, `is_mock`). Nothing is a hard-coded number.

## Traces

- `packages/observability/telemetry.py` records spans in the OpenTelemetry data model with W3C `traceparent`. The API accepts an incoming `traceparent` or `X-Correlation-ID` and returns both headers.
- The trace id is derived from the **correlation id**. The id is stored on every audit event and outbox event, and the relay and workers restore it when they deliver an event, so one claim request is one trace across the API, agents, adapters, outbox and consumers.
- Spans exist for `http.request`, `agent.execute`, `model.generate`, `adapter.call` and `outbox.consume`. `GET /api/v1/operations/traces/{correlation_id}` returns the spans of this instance (managers, auditors, admins).
- To ship spans to a collector, call `register_span_exporter(fn)` at startup with an OTLP exporter. Spans are already redacted when they reach it. No exporter is bundled, and database and object-store calls are not traced yet.

## Redaction

Span attributes and metric labels pass through `redact_attribute`. Keys that name free text, prompts, documents, contact or account details, health data, payloads or tokens are replaced with `[REDACTED]`. String values are masked for phone numbers, e-mail, PAN, Aadhaar, UPI handles, IFSC codes and long digit runs, and cut to 160 characters. Metric labels are limited to route templates, agent names and outcomes, never ids or free text. `tests/integration/test_telemetry.py` plants sensitive values in a claim and scans spans, metrics and alert output.

## Metrics

`GET /api/v1/operations/metrics` (Prometheus text) has the tenant gauges (claims by status, agent executions, deliveries, outbox, dead letters, circuit state) plus:

| Metric | Meaning |
|---|---|
| `motorclaim_http_requests_total`, `motorclaim_http_request_duration_seconds` | Requests and latency by route template and status class |
| `motorclaim_agent_runs_total`, `motorclaim_agent_run_duration_seconds` | Agent success, timeout, abstention (needs_human) and latency |
| `motorclaim_model_calls_total` | Model gateway calls and outages |
| `motorclaim_adapter_calls_total`, `motorclaim_adapter_call_duration_seconds` | Adapter calls and latency |
| `motorclaim_signal_*` | Queue depth and oldest task age, outbox lag, SLA breaches, payment pending age, unreconciled payments, stalled claims, agent failure rate, adapters down |

Request, agent, model and adapter series are per API instance since start. Not yet published: token cost per call, OCR and vision quality, and claim stage latency distributions (the existing cost and SLA reports cover them from the database).

## Integration health

`IntegrationAdapterRegistry.health_report()` now returns, per adapter, the status judged from the last 15 minutes of real calls (error rate 20% degraded, 50% down), p50 and p95 latency, call count, breaker state, a readiness probe, `is_mock` and `source` (`measured_calls` or `readiness_probe_only`). Sandbox adapters run in the same process, so their probe proves wiring, not network health. Real adapters must implement the same recording.

## Alerts

`GET /api/v1/operations/alerts` evaluates `governance/alert_rules.json` for the caller's tenant. Every firing alert shows its value, source, freshness, owner, escalation role, SLO and runbook link. Ops alerts are visible to claims managers, auditors and admins. The fraud-queue alert is visible to SIU investigators, auditors and admins only, and the signal is hidden from everyone else.

| Alert | Fires when | Owner | Escalates to |
|---|---|---|---|
| ALERT-STALLED-CLAIMS | an open claim has not moved for 24 hours | claims manager | admin |
| ALERT-SLA-BREACH | an open SLA timer is breached | claims manager | admin |
| ALERT-QUEUE-BACKLOG | the oldest open human task is 24 hours old | claims manager | admin |
| ALERT-OUTBOX-LAG | the oldest open outbox event is over 5 minutes old | admin | admin |
| ALERT-DLQ-OPEN | a dead-letter record is open | admin | admin |
| ALERT-PROVIDER-OUTAGE | an adapter is down or the model gateway is in fallback | admin | admin |
| ALERT-PAYMENT-RECON | a payment is unreconciled for over 24 hours | finance approver | admin |
| ALERT-PAYMENT-PENDING | a payment has been pending for over an hour | finance approver | claims manager |
| ALERT-AGENT-TIMEOUTS | over 10% of the last hour's agent runs failed or timed out (10+ runs) | admin | admin |
| ALERT-API-ERRORS | over 2% of requests are 5xx (50+ requests) | admin | admin |
| ALERT-SIU-BACKLOG | a fraud alert waited over 72 hours | SIU investigator | claims manager |

Severity: **critical** needs an acknowledgement within 15 minutes in business hours; **warning** is handled the same working day. There is no paging or e-mail integration yet; the endpoint and the Prometheus gauges are the integration points, so wire them to your alert manager and put the owner role in the routing key.

## SLOs

| Id | Objective |
|---|---|
| SLO-API-AVAIL | 99.5% of requests are not 5xx over 30 days |
| SLO-API-LATENCY | 95% of requests finish within 2.5 s |
| SLO-OUTBOX-LAG | the oldest open outbox event is under 5 minutes |
| SLO-SLA-BREACH | no open SLA timer stays breached without an escalation |
| SLO-PAYMENT-RECON | every uncertain payment is reconciled within 24 hours |

## Runbooks

Verify recovery for every alert by reloading `GET /api/v1/operations/alerts` and checking that the alert has gone and its source value is below the threshold.

### Alert: stalled claims
Open the claims list filtered to non-closed claims not updated in 24 hours. Check the claim's state and open tasks, assign the claim or complete the blocking task, then reopen the alerts view.

### Alert: SLA breach
Open the SLA view, find the breached timer and its owner role, act on the claim or record the approved pause reason, and confirm the escalation task exists. Recovery: the timer is completed or paused.

### Alert: queue backlog
List open human tasks oldest first. Reassign tasks from absent users and escalate the oldest to the escalation role. Recovery: the oldest open task is under 24 hours old.

### Alert: outbox lag
Check that the relay is running (`/api/v1/operations/outbox/health`, the `relay` service). Restart it if it is not. If a consumer is failing, read the delivery error and fix or replay it. Recovery: the oldest open event age falls under 300 seconds.

### Alert: DLQ open
Open the dead-letter list, fix the cause, then replay or close each record with a reason. Recovery: no open records.

### Alert: provider outage
Open the integration health list: see which adapter is down and its breaker state. For the model gateway, check whether the outage flag is the simulation switch. Agents route to humans while it lasts. After the provider recovers, the breaker closes on the next successful call. Recovery: the adapter shows healthy.

### Alert: payment recon
Take the payment's gateway reference to the bank or gateway console, confirm the real outcome, reconcile through the finance workflow. Never retry with a new idempotency key before the first attempt is confirmed. Recovery: no payment is in a reconcile status for over 24 hours.

### Alert: payment pending
Check the gateway reference. If the gateway answered, record the result. If not, wait for the 24-hour reconciliation window and do not pay twice.

### Alert: agent failures
Open the agent traces, group the failures by agent and error message, and check the model gateway and prompt or rule changes. Recovery: the failure rate in the last hour is under 10%.

### Alert: API errors
Find the failing routes in `motorclaim_http_requests_total{status_class="5xx"}`, then trace one failing request by its correlation id. Roll back the last deployment if it started after a release.

### Alert: SIU backlog
The SIU lead assigns the waiting alerts to investigators. An alert only informs an investigator; it never rejects a claim or holds a payment by itself.

## Not covered yet

Trace export to a collector, database and object-store spans, durable metric storage across restarts, token cost and OCR/vision quality metrics, alert paging, and a dashboard UI (the endpoints return the data).
