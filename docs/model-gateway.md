# Model gateway and provider clients

The gateway (`services/agent_runtime/gateway.py`) is the only path from the platform to a language model. Clients live in `services/agent_runtime/providers.py`.

## Modes

| `AI_PROVIDER_MODE` | Behaviour |
|---|---|
| `stub` (default) | No model runs. Output starts with `[STUB: no model was called]`. Records say `is_stub: true`, `outcome: stub`. |
| `anthropic` | Calls `POST {ANTHROPIC_BASE_URL}/v1/messages`. Needs `ANTHROPIC_API_KEY`. |
| `gemini` | Calls `POST {GEMINI_BASE_URL}/v1beta/models/{model}:generateContent`. Needs `GEMINI_API_KEY`. |
| anything else | Startup fails (`ProviderConfigError`). A live mode with no key also fails startup. A call that still arrives routes to a human. |

A live mode also needs a valid signed release approval for the exact model and prompt set (`docs/model-governance.md`). Without it the gateway does not call the provider.

`get_model_metadata()` reports a live model only when its client is configured. Otherwise it reports `no-model-available`. The model and version labels come from `ANTHROPIC_MODEL` / `ANTHROPIC_MODEL_VERSION` / `GEMINI_MODEL` / `GEMINI_MODEL_VERSION`. Changing them changes the release binding, so the new model needs a new approval.

## Secrets

Keys are read from the environment (or the secret manager that fills it) through `Settings`. They go only into request headers (Gemini's key is in `x-goog-api-key`, not the URL). Error messages hold the HTTP status and the vendor error type, never a response body, a prompt or a key. Invocation records, spans, metrics and the ops endpoints carry no keys, prompts or claim data. Tests plant a key and claim data and scan every output.

## Request contract

One `ProviderRequest` (task, system prompt, user prompt, max tokens, timeout) goes to a client, and one `ProviderResult` (text, model the provider says it ran, tokens) comes back.

- **Trusted channel:** the system prompt holds the rules: summarise only, never decide, ignore instructions in evidence, no personal data, JSON only.
- **Untrusted channel:** claim facts and retrieved policy text go in one user message, JSON-encoded between `<<UNTRUSTED_EVIDENCE_BEGIN>>` and `<<UNTRUSTED_EVIDENCE_END>>`. Directive-like phrases are filtered first, and the delimiter characters in the data are broken so the data cannot close the block.

## Output validation

The reply must be one JSON object that matches `AdvisorySummary` (`summary`, `observations`, `confidence`, `needs_human_review`). Extra fields such as an amount or an approval are rejected. The text is then checked with the same output rules as `LLMGateway` (no claim decisions such as "approve the claim", no raw personal data, length limits). Any failure raises a `ModelOutageError` subclass, so the agent routes the step to the human queue.

The output is advisory. Amounts, state changes, approvals and payments stay with deterministic rules and humans. A test runs an agent with a stub and with a model reply and checks that the result is the same.

## Reliability

- Timeout per call: `AI_TIMEOUT_SECONDS` (20). Total deadline over all retries: `AI_TOTAL_DEADLINE_SECONDS` (45).
- Retries (timeout, 429, 5xx, connection errors): up to `AI_MAX_ATTEMPTS` (3), exponential backoff, `Retry-After` honoured and capped at 5 s. A 4xx other than 429 is not retried.
- Circuit breaker per provider: opens after `AI_BREAKER_FAILURE_THRESHOLD` (3) failed invocations in a row, half-opens after `AI_BREAKER_RESET_SECONDS` (30), closes on one success. Our own validation failures do not count as provider failures.
- Budgets: `AI_DAILY_TOKEN_BUDGET` and `AI_DAILY_COST_BUDGET_INR` per UTC day. When either is used up, calls stop before they are sent. `AI_MAX_OUTPUT_TOKENS` caps one reply.
- Outage: `ModelOutageError` makes the agent return `needs_human` with `route_to_human_queue`. Claim creation, rules, state transitions and payments do not call the model, so they keep running.

## Records and health

Every invocation, including failures and stub runs, makes one record: invocation id, time, task, agent, provider, requested model, model the provider reported, version label, agent prompt version, prompt template version, outcome, attempts, latency, input and output tokens (marked `provider_reported` or `estimated`), estimated cost in INR. Records go to the metrics (`motorclaim_model_calls_total`, `..._duration_seconds`, `..._tokens_total`), to the `model.generate` span, to any sink registered with `register_invocation_sink`, and to an in-process ring buffer of the last 2,000.

- `GET /api/v1/operations/model-gateway`: provider, active model, breaker, budget, last call. No network call.
- `GET /api/v1/operations/model-invocations`: the recent records.
- `POST /api/v1/operations/model-gateway/probe` (admin): one tiny real call.
- `/api/v1/operations/integrations`: the model gateway is `down` when a live mode has no client, and follows the breaker and measured error rate otherwise.

## Limits

- The record buffer and the budget counters are per API process. They reset on restart and are not shared across replicas. Persist the records through a sink and enforce shared budgets at the provider or an egress gateway for a multi-replica deployment.
- Tests use mocked provider endpoints. No live provider call was made while building this. Run `POST /operations/model-gateway/probe` against the real provider before the first release approval.
- The rate card used for cost is illustrative (`services/observability/traces.py`).
- Vision and OCR do not use these clients yet (issues 13 and 14).
