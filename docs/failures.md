# Failure scenarios

One section per scenario. Each says what a real application sees, what the gateway does instead, and the exact command that reproduces it.

The mock provider is what makes these reproducible without a provider account: `ENABLE_MOCK_PROVIDER=true` adds a provider named `mock` that can be told to fail, to be slow, or to answer.

Set up once:

```
pip install -r requirements.txt
python scripts/add_tenant.py demo-a standard      # prints the API key once
export ENABLE_MOCK_PROVIDER=true
uvicorn app.main:app
```

Every command below assumes `KEY=<the key add_tenant printed>`.

---

## 1. A provider fails fast

**What an application sees without a gateway:** the first 429 or 500 becomes a failed request in the product, and every later request pays the same failure again.

**What the gateway does:** retries only errors marked retryable, with exponential backoff and full jitter, capped by `max_retries` and by the request deadline. If the provider keeps failing, the next provider answers and the response carries `fallback_used: true` and the failed attempts in `gateway_metadata.attempts`. The failures accumulate in the health window and eventually open the breaker.

**Reproduce:** the mock provider's behaviour is set inside the app process, so start the app through a two line launcher:

```
# launcher.py
from app.providers import mock
mock.set_behavior("mock", error="server_error")
from app.main import app  # noqa: E402
```

```
ENABLE_MOCK_PROVIDER=true uvicorn launcher:app --port 8099
```

Then send one request:

```
curl -X POST http://127.0.0.1:8099/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-Feature: fast-fail" \
  -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'
```

The log for that one request:

```
provider_retry provider=mock attempt=0 error_type=server_error delay_ms=805
provider_retry provider=mock attempt=1 error_type=server_error delay_ms=159
provider_failed provider=mock error_type=server_error
```

Three attempts, two different waits (the jitter), then a clean `503 all_providers_failed` with `attempts: ["mock:server_error"]` when no provider is left.

**Proved by:** `tests/unit/test_retry.py`, `tests/unit/test_chat_router.py`.

---

## 2. A provider fails slowly

This is the failure that hurts most, because nothing looks like an error. The provider accepts the connection and answers after eight seconds, or never answers at all.

**What an application sees without a gateway:** a request that hangs for as long as the provider takes, then a timeout, and a retry that hangs again. One slow provider turns into thirty seconds of a user waiting.

**What the gateway does:** one absolute deadline per request, set by `X-Deadline-Ms` or the `REQUEST_DEADLINE_MS` default. Each attempt is given `min(provider timeout, time left)`, a retry is skipped when the wait alone would pass the deadline, and a provider that uses the whole budget answers `504 deadline_exceeded` with the attempts list. The slow answer also counts against the provider's health, so p95 over the budget opens its breaker.

**Reproduce:** a provider that needs eight seconds, against a half second deadline:

```
# launcher.py
from app.providers import mock
mock.set_behavior("mock", latency_ms=8000)
from app.main import app  # noqa: E402
```

```
ENABLE_MOCK_PROVIDER=true uvicorn launcher:app --port 8099
curl -X POST http://127.0.0.1:8099/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-Feature: slow" -H "X-Deadline-Ms: 500" \
  -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'
```

Measured on this repo: `504` in **0.51s** for a provider that needed 8s, with `attempts: ["mock:deadline"]`.

**Proved by:** `tests/unit/test_retry.py::test_a_slow_provider_is_bounded_by_the_deadline`, `tests/unit/test_main.py::test_a_short_deadline_returns_504_with_the_attempts`.

---

## 3. A provider dies under load

**What an application sees without a gateway:** every request tries the dead provider first, pays its failure, and moves on. Latency doubles and error rates climb even though a healthy provider is available.

**What the gateway does:** every call outcome goes into a rolling time window per provider: samples, errors by type, p50, p95, p99. When the window has enough samples and the error rate passes the threshold, or p95 passes the latency budget, the breaker opens. From then on the router does not spend a request on that provider at all; the request skips it and records `circuit_open`.

**Reproduce:** with the mock provider and `HEALTH_MIN_SAMPLES=3`:

```
export HEALTH_MIN_SAMPLES=3 ERROR_RATE_THRESHOLD=0.5 MAX_RETRIES=0
```

Three failing requests fill the window and open the breaker. The fourth request answers from the second provider with `attempts: ["mock:circuit_open"]`.

**Proved by:** `tests/unit/test_breaker_flow.py`, `tests/unit/test_health_store.py`, `tests/unit/test_health_window.py`.

---

## 4. The breaker opens

**What an application sees:** nothing, if another provider is healthy. The response carries the provider that actually answered and the reason the first one was skipped.

**What the gateway does:** a call to an open breaker is not made. The attempts list says `circuit_open`, which is different from `server_error`: one means the provider was tried and failed, the other means it was not tried at all. The distinction matters when reading the logs of an incident.

**Reproduce:** the same three requests as above, then inspect:

```
curl -s http://127.0.0.1:8000/health/ready
# {"status":"ready","enabled_providers":2,"store":"redis","open_breakers":1}
```

**Proved by:** `tests/unit/test_breaker.py`, `tests/unit/test_breaker_flow.py::test_the_breaker_opens_moves_traffic_and_recovers`.

---

## 5. The breaker recovers

**What an application sees without a gateway:** either the provider is used forever (and fails), or a hand restart is needed to try it again.

**What the gateway does:** while open, a provider gets no traffic until the cooldown has passed. Then exactly `circuit_half_open_max_calls` probes are allowed through as real requests. The breaker closes only after `circuit_half_open_successes` successful probes in a row. A failed probe reopens it immediately with a doubled cooldown, capped by `circuit_max_cooldown_seconds`, so a flapping provider gets quieter over time instead of being hammered.

**Reproduce:** run the live sequence used to verify this branch. With `CIRCUIT_RECOVERY_TIMEOUT_SECONDS=8` and the mock provider:

```
provider a fails, three requests   -> 200 from b, then state open
one more request                   -> attempts ["a:circuit_open"]
restart the app, same Redis        -> ready still reports open_breakers: 1
wait 8s, a healthy                 -> probe answers from a, state half_open
next request                       -> state closed
```

**Proved by:** `tests/unit/test_breaker.py`, `tests/unit/test_breaker_flow.py`.

---

## 6. A second worker sees the same state

**What an application sees without a gateway, or with per process state:** two workers disagree about whether a provider is down, so half the traffic keeps hitting it, and a restart forgets the outage entirely.

**What the gateway does:** health windows and breaker state live in Redis behind one pooled connection created in the app lifespan. Every breaker transition is a single transaction over the breaker key, so two workers cannot both take the one probe slot. A restarted worker reads the same state.

**Reproduce:** the restart step in section 5. The state survives because it was never in the process.

**Proved by:** `tests/unit/test_health_store.py::test_a_restarted_process_still_sees_an_open_breaker`, `::test_two_workers_cannot_both_take_the_single_probe`.

---

## 7. An unfunded provider is in the chain

**What an application sees without a gateway:** a 402 from a provider with no credit looks like any other provider error, so the caller retries it, and every retry costs a request and fails the same way.

**What the gateway does:** a 402 or a quota error is an `UnfundedProviderError`: never retried, never counted against the provider's health, and it skips to the next provider instead of ending the request. OpenAI is in this state on purpose: configured, last in the chain, and unfunded.

**Reproduce:** `tests/unit/test_chat_router.py::test_an_unfunded_provider_is_skipped_and_the_chain_continues` sends one request where the first provider answers a quota error, and asserts the second provider answers with `attempts: ["openai:quota_exceeded"]`.

**Proved by:** `tests/unit/test_chat_router.py`, `tests/unit/test_registry.py::test_the_unfunded_provider_is_last`.

---

## 8. A retry after a write

**Not built.** Today a retry can repeat a side effect: the gateway retries a retryable error whether or not the request is safe to repeat, and the `Idempotency-Key` header is read and then ignored. This is the failure the architecture file itself calls out, and it is step 6 of the plan. Nothing in this repo claims otherwise, and there is no test to point at.

---

## 9. A duplicate idempotency key

**Not built.** The header is parsed into `RequestMetadata.idempotency_key` and nothing reads it. A duplicate key today makes a second provider call.

---

## 10. A tenant over budget

**Not built.** Cost per request is calculated from `pricing.json` and returned in `gateway_metadata.cost_usd`, but it is not stored, aggregated or enforced. A tenant cannot be stopped today; there is no admission check and no budget error.

---

## 11. The queue is full

**Not built.** There is no queue. A deferrable request behaves exactly like an interactive one: it fails fast when every provider is degraded, instead of waiting for one to recover.

---

## 12. Many users at once

**Built and tested.** 150 requests in flight at the same time, with one provider failing every one of them. Every request answers from the healthy provider, each provider receives exactly 150 calls, and the request, error and latency counters each move by exactly 150. Nothing is lost, nothing is counted twice.

**Proved by:** `tests/unit/test_load.py`.

What is still missing at this scale is a real Redis under the same load: the test runs on the in process store so it needs no server. That belongs with the chaos run, where a real Redis is in the loop and the pool can be checked for leaks.

---

## 13. A cheap class and a latency sensitive class

**What an application sees without a gateway:** every caller shares one fallback order, so a nightly batch job and a user waiting on a reply are routed the same way. One of them is always paying the wrong cost.

**What the gateway does:** the request class comes from `X-Request-Class` and each class has its own ordered list. Shipped defaults: `interactive` starts with Gemini (fastest), `deferrable` starts with OpenRouter (cheapest). The list is the set: a provider that is enabled but not listed for the class is not a fallback for it, and the gateway logs that it was skipped for that class.

**Reproduce:** send the same body twice, once per class, and compare `gateway_metadata.provider`:

```
curl -X POST http://127.0.0.1:8000/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Feature: routing" -H "X-Request-Class: interactive" \
  -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'

curl -X POST http://127.0.0.1:8000/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Feature: routing" -H "X-Request-Class: deferrable" \
  -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'
```

**Proved by:** `tests/unit/test_router.py`, `tests/unit/test_metrics.py::test_the_class_decides_the_order`.

---

## 14. Every provider in the class is open

**What an application sees:** a `503` whose message says every provider for this request class is unavailable because all breakers are open, and whose attempts list names each skipped provider with `circuit_open`. It is a clean, readable failure, and it is the same answer for every caller in that class until a breaker heals.

**What the gateway does not do:** fall through to a provider the class never chose. Routing narrows the set; the breaker can only remove from it, never add.

**Proved by:** `tests/unit/test_metrics.py::test_every_provider_in_the_class_being_open_is_a_clean_503`.

---

## 15. What the metrics show

`GET /metrics` carries one series per fact a chaos run needs: `gateway_requests_total{provider, request_class, status}`, `gateway_errors_total{provider, error_type}`, `gateway_fallbacks_total{request_class}`, `gateway_breaker_opens_total{provider}`, `gateway_breaker_state{provider}` (0 closed, 1 half open, 2 open), `gateway_latency_ms{provider, request_class}` as a histogram, and `gateway_cost_usd_total{tenant, feature}`.

p50 and p95 come from the histogram:

```
histogram_quantile(0.95, sum by (le, provider) (rate(gateway_latency_ms_bucket[1m])))
```

**Proved by:** `tests/unit/test_metrics.py`, `tests/unit/test_load.py`.
