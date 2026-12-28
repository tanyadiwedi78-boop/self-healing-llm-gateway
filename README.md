# Self-Healing LLM Gateway

One service every model call goes through. Applications call it in the OpenAI request shape, and it decides which provider answers, watches how each provider is behaving, moves traffic when one breaks, and records what each tenant spent. The reliability logic (fallback, retries, deadlines, health window, circuit breaker) is written here, not delegated to LiteLLM: LiteLLM only translates the call to each provider.

Providers configured today, in fallback order: Gemini, OpenRouter, OpenAI. OpenAI is configured but unfunded, so it sits last and a payment error is never retried.

## The request path

```
POST /v1/chat/completions
  -> tenant from the API key        app/core/auth.py
  -> feature, request class, deadline, request id    app/middleware/auth.py
  -> the request class picks the order           app/routing/router.py
  -> for each provider in that order:
       breaker says open?          skip, count circuit_open        app/health/breaker.py
       call with retries inside the deadline                      app/resilience/retry.py
         retry only retryable errors, jittered backoff, bounded
       record the outcome in the health window                    app/health/window.py
       window over threshold? open the breaker
  -> response with provider, latency, cost and every failed attempt
  -> every step counted in /metrics            app/observability/metrics.py
```

Health and breaker state live in Redis, shared by every worker and kept across restarts. When Redis is unreachable the gateway keeps serving with per process state and says so on `/health/ready`.

## How the code is organised

One package per question. If you cannot say which question a file answers, it is in the wrong place.

```
app/
  main.py            the app object: routers, /metrics, stores, queue worker
  core/              what every request shares: settings, error taxonomy, auth, logging
  middleware/        per request metadata: feature, class, deadline, idempotency key, request id
  schemas/           the request and response shapes
  providers/         how a call reaches a provider: registry, LiteLLM client, mock, models
  routing/           who should serve this request class, in what order
  resilience/        how long we may keep trying: retries, jitter, the deadline
  health/            is this provider well: the rolling window, the breaker, and the recorder
  storage/           where state lives and how workers share it: Redis client, health, idempotency
  queue/             what happens to work that can wait: the deferrable queue and its worker
  observability/     what we measure: every series /metrics exposes
  routers/           the HTTP surface: chat and health, plus marked placeholders
  services/          the request loop itself, and cost from pricing.json
docs/failures.md     one section per failure, with the command that reproduces it
scripts/add_tenant.py  add a tenant, print its key once
```

The rules that keep it split: `providers/litellm_client.py` is the only file that imports LiteLLM (a test enforces it), `services/gateway_service.py` owns the order of decisions in a request, and nothing outside `storage/` knows whether state is in Redis or in memory.

## Failure scenarios

Every row says what the gateway does today and which test proves it. A row that is not built says so.

| Scenario | What the gateway does | Proved by |
|---|---|---|
| A provider fails fast | Retries only retryable errors with jittered backoff inside the request deadline, then falls back to the next provider. The failure goes into the health window. | `tests/unit/test_retry.py`, `tests/unit/test_chat_router.py::test_fallback_is_visible` |
| A provider fails slowly | One absolute deadline per request, and each attempt gets only the time that is left. A provider that eats the budget answers `504 deadline_exceeded`, not a 20 second hang. | `tests/unit/test_retry.py::test_a_slow_provider_is_bounded_by_the_deadline`, `tests/unit/test_main.py::test_a_short_deadline_returns_504_with_the_attempts` |
| A provider dies under load | Error rate over a rolling window opens that provider's breaker, and traffic moves to the next provider without failing the request. | `tests/unit/test_breaker_flow.py`, `tests/unit/test_health_store.py` |
| The breaker opens | No traffic at all is spent on that provider; the request skips it and records `circuit_open` in the attempts list. | `tests/unit/test_breaker.py`, `tests/unit/test_breaker_flow.py` |
| The breaker recovers | After a cooldown, a bounded number of real probes go through. It closes only after the configured number of successful probes in a row, and a failed probe reopens it with a longer cooldown. | `tests/unit/test_breaker.py::test_enough_successful_probes_close_the_breaker`, `tests/unit/test_breaker_flow.py` |
| A cheap class and a latency sensitive class | Each request class carries its own ordered provider list, so interactive traffic goes to the fast provider first and deferrable traffic to the cheap one first. A provider that is not in the class list is not a fallback for that class. | `tests/unit/test_router.py`, `tests/unit/test_metrics.py::test_the_class_decides_the_order` |
| Every provider in the class is open | A clean `503` that says all breakers are open, with every skipped provider named in the attempts list. The request does not fall through to a provider the class did not choose. | `tests/unit/test_metrics.py::test_every_provider_in_the_class_being_open_is_a_clean_503` |
| A second worker sees the same state | Breaker state and the health window live in Redis, and every transition is one transaction, so two workers cannot both take the single probe. | `tests/unit/test_health_store.py::test_two_workers_cannot_both_take_the_single_probe`, `::test_a_restarted_process_still_sees_an_open_breaker` |
| An unfunded provider is in the chain | A 402 or quota error is classified as unfunded: never retried, never counted against the provider's health, and it skips to the next provider instead of ending the request. | `tests/unit/test_chat_router.py::test_an_unfunded_provider_is_skipped_and_the_chain_continues` |
| A retry after a write | A request with an `Idempotency-Key` claims the key before anything is sent. A repeat returns the stored answer with `X-Idempotency-Replay: true` and never reaches a provider, so a retry cannot repeat a side effect. | `tests/unit/test_idempotency.py::test_the_same_key_twice_makes_one_provider_call` |
| A duplicate idempotency key | The same key with a different body is a `422 idempotency_key_reused`, not a replay of an answer to a different question. A duplicate while the first is still running gets `409`. Keys are scoped per tenant, so two tenants cannot collide. | `tests/unit/test_idempotency.py` |
| A tenant over budget | **Not built.** Cost is calculated per response and returned, but never stored, aggregated or enforced. | none yet |
| Deferrable work during an outage | Interactive callers get a `503` at once. Deferrable work is accepted with `202` and a request id, waits on a bounded queue, and is served when a provider returns; the caller collects it from `GET /v1/requests/{id}`. | `tests/unit/test_queue.py::test_queued_work_is_served_when_a_provider_returns` |
| The queue is full | A full queue refuses with `503 queue_full` instead of growing. Work older than `QUEUE_MAX_AGE_SECONDS` is dropped with a reason and answers `410`, never served late. | `tests/unit/test_queue.py::test_a_full_queue_refuses_instead_of_growing`, `::test_work_that_waited_too_long_is_dropped_with_a_reason` |
| Many users at once | 150 requests in flight together, one provider failing every one: every request answers, every counter adds up exactly, and no request is lost or double counted. | `tests/unit/test_load.py` |

## Chaos run table

<!-- Filled in when the chaos endpoint exists (step 8). Do not fill this by hand from a demo. -->

| Run | Providers | Injected failure | Result | Availability |
|---|---|---|---|---|
| | | | | |

## Running it

```
pip install -r requirements.txt
python scripts/add_tenant.py demo-a standard     # prints the key once, stores only the hash
ENABLE_MOCK_PROVIDER=true uvicorn app.main:app
```

Then:

```
curl -X POST http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer <key from add_tenant>" \
  -H "X-Feature: demo" \
  -H "X-Deadline-Ms: 5000" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"hello"}]}'
```

`ENABLE_MOCK_PROVIDER=true` answers from a mock provider that can be told to fail, so the failure paths can be shown without a provider account. `docs/failures.md` has one section per scenario with the command that reproduces it.

## Status

Built and tested: request path, tenant auth, metadata, deadlines, retries with backoff and jitter, provider fallback, per class routing, Redis health window, circuit breaker with half open probes and stated recovery, idempotency keys, the deferrable queue with result collection, Prometheus metrics, per provider pricing, and a concurrent load test.

Next, in order: per tenant budgets, the chaos endpoint and streaming fallback, then the demo recording.

## Known trade-offs

- The chat endpoint does not declare a `response_model`. A deferrable request can answer `202` with a queue acknowledgement instead of a completion, so an accurate schema would be a union, and a tight schema that describes only the happy path would lie. Loose beats wrong for now.
- The class list is the set a class may use. A newly enabled provider is invisible to every class until it is added to `REQUEST_CLASS_PREFERENCES`, which is deliberate: no silent fallthrough to a provider the class never chose.
- A queued job is retried once per poll, not with its own backoff. The poll interval is the retry cadence.
- The concurrent load test runs on the in process store, so it needs no Redis server. A load run against a real Redis, with the pool checked for leaks, belongs with the chaos run.
- The model ids in `config.py` are unverified against the live providers. Prices come from the published pages recorded in `pricing.json`.
- Hedged requests are described in `architecture.md` and not built. They are the next optimisation after the chaos endpoint, since hedging roughly doubles spend and needs the cost budget first.

## Metrics

`GET /metrics` exposes, per provider and per request class: request attempts by outcome, errors by type, fallbacks, breaker opens, breaker state as a gauge, request latency as a histogram (p50 and p95 through `histogram_quantile`), cost by tenant and feature, queue depth, jobs enqueued, drained and dropped by reason, and idempotent replays. That is the set a chaos run is read from, so the before and after table is measured rather than described.
