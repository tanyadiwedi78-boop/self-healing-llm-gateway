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

**What the gateway does:** retries only errors marked retryable, with exponential backoff and equal jitter (half fixed, half random), capped by `max_retries` and by the request deadline. If the provider keeps failing, the next provider answers and the response carries `fallback_used: true` and the failed attempts in `gateway_metadata.attempts`. The failures accumulate in the health window and eventually open the breaker.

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

**What the gateway does:** one absolute deadline per request, set by `X-Deadline-Ms` or the `REQUEST_DEADLINE_MS` default. Each attempt is given its share of what is left: `min(provider timeout, time left / providers still to try)`. The share is the part that matters, because without it the first provider can spend the whole budget and the caller gets a `504` while a healthy provider behind it was never asked. A retry is skipped when the wait alone would pass the deadline, and when every candidate has had its share and none answered, the caller gets `504 deadline_exceeded` with the attempts list. The slow answer also counts against the provider's health, so p95 over the budget opens its breaker.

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

Measured against a real provider on 2026-12-28: 12 requests, a real Gemini key behind a 12 s deadline with the mock as the second provider. Before the share was split, one slow real call took the whole deadline and the request answered `504` with the mock unused. After the fix, the same 12 requests answered 12 times: 9 from Gemini, 3 from the mock after the real provider timed out, p50 1848 ms, p95 9088 ms, 3 fallbacks.

**Proved by:** `tests/unit/test_retry.py::test_a_slow_provider_is_bounded_by_the_deadline`, `tests/unit/test_deadline_budget.py::test_a_slow_provider_cannot_starve_the_one_behind_it`, `tests/unit/test_main.py::test_a_short_deadline_returns_504_with_the_attempts`.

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

**What an application sees without a gateway:** a retry after a timeout can repeat a side effect, because nothing on the wire tells the provider the first attempt already happened.

**What the gateway does:** a request that carries an `Idempotency-Key` claims that key before anything is sent. A repeat with the same key and the same body returns the stored response with `X-Idempotency-Replay: true` and makes no provider call at all. A request that failed has its key released, so a genuine retry is still allowed to run.

**Reproduce:**

```
curl -X POST http://127.0.0.1:8000/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Feature: idem" -H "Idempotency-Key: order-77" \
  -H "Content-Type: application/json" -d '{"messages":[{"role":"user","content":"hi"}]}'
```

Run it twice and check the second response: `X-Idempotency-Replay: true`, the same body, and `gateway_requests_total` still at one provider call.

Measured on this repo with the mock provider: two requests, one provider call, `gateway_idempotent_replays_total 1`.

**Proved by:** `tests/unit/test_idempotency.py`.

---

## 9. A duplicate idempotency key

**What an application sees:** three distinct answers, and they are all honest.

- Same key, same body, first request finished: the stored response, replayed.
- Same key, different body: `422 idempotency_key_reused`. The key was used to ask a different question, and replaying the first answer would be a lie.
- Same key while the first request is still running: `409 idempotency_in_flight`, and the second request never reaches a provider.

Keys are scoped to the tenant, so two tenants using the same key do not collide. A key lives for `IDEMPOTENCY_TTL_SECONDS`; an unfinished claim expires after `IDEMPOTENCY_IN_FLIGHT_TTL_SECONDS`, so a crashed request cannot block a key forever.

**Proved by:** `tests/unit/test_idempotency.py::test_a_different_body_on_the_same_key_is_refused`, `::test_a_duplicate_while_the_first_is_in_flight_gets_409`, `::test_two_tenants_can_use_the_same_key`.

---

## 10. A tenant over budget

**What an application sees without a gateway:** the bill arrives at the end of the month, and the only control is a human noticing.

**What the gateway does:** every answered request adds its real cost to the tenant's spend for the current period, and the budget is checked before the next request is sent. Over budget answers `429 budget_exceeded` and costs no provider call. A tenant with no budget in `tenants.json` is never refused, and one tenant running out does not affect another.

**Reproduce:** put a budget in `tenants.json`:

```
"<hash>": {"tenant_id": "demo-a", "tier": "standard", "budget_usd": 0.01}
```

Send requests until the spend passes it. The response turns into:

```
{"error": {"type": "budget_exceeded", "message": "Tenant demo-a has used its budget of 0.01 USD for this period."}}
```

and `gateway_budget_refusals_total{tenant="demo-a"}` starts counting.

One request can overshoot the budget by its own cost. That is deliberate: a reservation would need a guess at the completion length, and a wrong guess either refuses work that fits or lets work through that does not. Checked before, charged after, one request of slack.

**Proved by:** `tests/unit/test_budgets.py`.

---

## 11. Deferrable work during an outage

**What an application sees without a gateway:** a nightly batch job and a user waiting on a reply get the same treatment, so an outage either loses the batch or makes the user wait for it.

**What the gateway does:** the request class decides. Interactive callers get `503` immediately. Deferrable work is accepted with `202`, a request id and the current queue depth, waits on the queue, and is served when a provider comes back. The caller collects it from `GET /v1/requests/{request_id}`, and the result is scoped to the tenant that queued it.

**Reproduce:** with every provider failing, send one request of each class, then bring a provider back:

```
curl -X POST .../v1/chat/completions -H "X-Request-Class: interactive" ...   # 503
curl -X POST .../v1/chat/completions -H "X-Request-Class: deferrable" ...    # 202 {"status":"queued","request_id":"...","queue_depth":1}
curl .../v1/requests/<request_id> -H "Authorization: Bearer $KEY"           # 200 when served
```

Measured on this repo: interactive `503 all_providers_failed`, deferrable `202` with `queue_depth: 1`, then after the provider returned the collected answer came from that provider and `gateway_queue_depth` fell to 0 with `gateway_queue_drained_total 1`.

**Proved by:** `tests/unit/test_queue.py`.

---

## 11a. The queue is full, or the work is too old

Two limits, both deliberate.

- A full queue refuses with `503 queue_full` instead of growing until it becomes its own outage. The depth decision is one atomic `INCR` against a counter of admitted jobs, so two callers cannot both take the last slot, and an acknowledged job gives its slot back.
- Work older than `QUEUE_MAX_AGE_SECONDS` is dropped when it is picked up, recorded with the reason `too_old`, and answers `410` if the caller asks for it. Serving a nine hundred second old answer to a request nobody is waiting for is worse than saying it was dropped.

**Proved by:** `tests/unit/test_queue.py::test_a_full_queue_refuses_instead_of_growing`, `::test_work_that_waited_too_long_is_dropped_with_a_reason`, `::test_another_tenant_cannot_collect_your_result`.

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

## 15. Breaking a provider on purpose

**What an application sees:** nothing different, because this is a control you use, not a failure you receive.

**What the gateway does:** `POST /chaos/inject` sets a rule on one provider: an error type, a latency, or a share of calls to fail. The rule is applied in `providers/caller.py`, the single boundary every provider call passes through, so it behaves identically for the mock and for a real provider. Injected latency respects the time the attempt was given, so a slow provider under chaos is a timeout, not an answer that arrives late.

It is behind `ENABLE_CHAOS` and the admin key. A public endpoint that can make every provider fail is a denial of service with a friendly name.

```
curl -X POST localhost:8000/chaos/inject -H "Authorization: Bearer $ADMIN" \
  -H "Content-Type: application/json" -d '{"provider": "gemini", "error": "server_error"}'
curl -X POST localhost:8000/chaos/reset -H "Authorization: Bearer $ADMIN"
```

**The run this repo publishes** uses it: `scripts/chaos_run.py` drives the phases (healthy, one provider broken, every provider broken, recovery) and prints the table in the README. That run found one real defect: the queue's admission check was a `WATCH` retry loop, and twelve concurrent pushers exhausted its retries and were told the queue was full when it was only busy. Admission is now one atomic `INCR`, reconciled against the stream at startup, with a concurrency test that fires 30 pushes at a limit of 10 at the store the app builds.

**Proved by:** `tests/unit/test_chaos.py`, `tests/unit/test_queue.py::test_concurrent_pushes_never_lose_a_job_or_exceed_the_limit`.

---

## 16. A stream breaks mid-answer

**What an application sees without a gateway:** half an answer, then a broken connection, and no way to resume. A retry would repeat the first half.

**What the gateway does:** the tokens already sent stay sent. The partial answer is added to the conversation as an assistant message with an instruction not to repeat what is already written, and the next provider in the class order writes the rest. The caller sees one continuous stream, and the final chunk reports which provider finished and what was tried before it.

**Reproduce:** with the demo app running with chaos enabled:

```
curl -X POST localhost:8000/chaos/inject -H "Authorization: Bearer $ADMIN" \
  -H "Content-Type: application/json" -d '{"provider": "gemini", "drop_after": 1}'

curl -N localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H "X-Feature: stream" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"hi"}],"stream":true}'
```

Measured over HTTP on this repo with the mock providers: gemini sent `mock ` and dropped, openrouter sent `answer from openrouter`, the caller's text was `mock answer from openrouter`, and the metadata chunk read `attempts: ["gemini:connection_error"]`, `fallback_used: true`.

Measured with a real provider on 2026-12-28: the healthy stream's first delta arrived in 1201 ms and the caller's text was `Red, blue`. With a drop injected after two deltas, the caller received `Red,` and ` blue` from the real provider, the stream broke, and the mock finished the answer: final text `Red, bluemock answer from mock`, the partial text present once, metadata `attempts: ["gemini:connection_error"]`, `fallback_used: true`. The seam in that text is the mock continuing its own sentence rather than finishing Gemini's, which is what the unproven case below is about.

A rule with both an `error` and a `drop_after` used to fail the stream at token zero, because the injected error fired at the caller boundary before any token was sent. The drop now happens after the deltas, with the error type the rule named, and `tests/unit/test_chaos_drop.py` holds that.

Two combinations are refused on purpose: a stream cannot carry an `Idempotency-Key` (a stream cannot be stored and replayed), and a stream is interactive only (a queued stream would have nobody left to stream to).

**Proved by:** `tests/unit/test_streaming.py`, `tests/unit/test_chaos_drop.py`.

What this does not prove: a real provider dropping a real connection mid-token (the drop is injected at the boundary, so the network itself is not what broke), a partial UTF-8 character at the break, or a real model obeying the continuation instruction. The README says so in the same words.

---

## 16a. A stream breaks during a tool call

**What an application sees without a gateway:** half a JSON tool call, then a broken connection. The application either runs a truncated call or crashes trying to parse it, and the retry produces a second, different call.

**What the gateway does:** a tool-call request is buffered until one provider has finished the call, so a break has nothing to un-send. The partial call is thrown away and the next provider is asked with the original request. The caller receives exactly one call, with `finish_reason: tool_calls`, and its arguments parse. A provider that finishes with arguments that are not valid JSON is treated as failed, not believed.

**Reproduce:** the mock streams a tool call's arguments in three fragments. Start the app with a launcher that drops the first provider's stream:

```
# launcher.py
from app.providers import mock
mock.set_behavior("gemini", drop_after=2)
from app.main import app  # noqa: E402
```

```
ENABLE_MOCK_PROVIDER=true REQUEST_CLASS_PREFERENCES='{"interactive":["gemini","openrouter"],"deferrable":["gemini","openrouter"]}' \
  uvicorn launcher:app --port 8099
```

```
curl -N -X POST http://127.0.0.1:8099/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "X-Feature: agent" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"weather in Lucknow?"}],"stream":true,
       "tools":[{"type":"function","function":{"name":"get_weather",
         "parameters":{"type":"object","properties":{"city":{"type":"string"}}}}}]}'
```

What comes back: no tool-call delta until the second provider finishes, then one delta carrying `{"index":0,"id":"call_openrouter_1","type":"function","function":{"name":"get_weather","arguments":"{\"city\": \"Lucknow\"}"}}`, then a metadata chunk with `attempts: ["gemini:connection_error"]`, `tool_call_restarts: 1`, `provider: "openrouter"`.

**Proved by:** `tests/unit/test_tool_calls.py`.

What this does not prove: a real provider dropping a real connection in the middle of a streamed tool call. The merge and restart logic is the same code a real provider's fragments go through, and the passthrough is exercised against the mock, but the network break itself is injected.

---

## 16b. The cost of a streamed answer

**What an application sees without a gateway:** a streaming proxy that reports no usage, so every streamed answer has to be priced by guessing from text length, and the guess is indistinguishable from a bill.

**What the gateway does:** it asks the provider for usage on the final chunk (`stream_options: {"include_usage": true}`). When the block arrives it is used as it is; when it does not, the cost is estimated from the text. The final metadata chunk carries `prompt_tokens`, `completion_tokens`, `cost_usd`, `usage_source` (`provider` or `estimated`) and `usage_is_estimated`. The stream is also charged to the tenant's budget, which it was not before.

**Reproduce** against a real provider:

```
GEMINI_API_KEY=... python scripts/real_agent_run.py --only stream
```

Measured on 2026-12-28 with the real Gemini key: a streamed `Red, blue` came back with `usage_source: provider`, 8 prompt and 3 completion tokens, $0.0000065 at `pricing.json`; a streamed `get_weather` tool call came back with 77 prompt and 17 completion tokens and $0.00004475. Against a mock that sends no usage block the same request reported `usage_source: estimated` and `usage_is_estimated: true`.

**Proved by:** `tests/unit/test_stream_usage.py`.

What this does not prove: that every provider sends a usage block. One real provider does; a provider that does not is handled by the estimate path, which the mock exercises.

---

## 16c. A slow provider, with a fast one available

**What an application sees without a gateway:** the slowest provider sets the latency of every request it answers, and the only defence is a timeout, which turns slow into failed.

**What the gateway does:** with `X-Hedge: on` it sends the request to two providers at once, keeps the first good answer, and cancels the other. The response says `hedged: true`, who lost, and what the losing call cost when that is knowable. The losing call is charged to the tenant's budget as well, because the money is gone whether or not the answer is read.

**Reproduce:**

```
python scripts/hedge_run.py
```

Measured on 2026-12-28: 40 requests per phase, 8 concurrent, mocks with injected latency, real Redis. Plain: p50 240.3 ms, p95 383.8 ms, 40 provider calls. Hedged: p50 144.8 ms, p95 164.8 ms, 80 provider calls, winners openrouter 33 and gemini 7. All 40 losing calls were cancelled before they reported usage, so `hedge_waste_known` is false: unknown, not free.

**Proved by:** `tests/unit/test_hedging.py`.

What this does not prove: a real provider losing a race and being billed for a cancelled call. The gateway cannot see that bill, and reports it as unknown rather than as zero. Streams are not hedged.

---

## 17. What the metrics show

`GET /metrics` carries one series per fact a chaos run needs: `gateway_requests_total{provider, request_class, status}`, `gateway_errors_total{provider, error_type}`, `gateway_fallbacks_total{request_class}`, `gateway_breaker_opens_total{provider}`, `gateway_breaker_state{provider}` (0 closed, 1 half open, 2 open), `gateway_latency_ms{provider, request_class}` as a histogram, `gateway_cost_usd_total{tenant, feature}`, `gateway_queue_depth`, `gateway_queue_enqueued_total`, `gateway_queue_drained_total`, `gateway_queue_dropped_total{reason}`, `gateway_idempotent_replays_total`, `gateway_budget_refusals_total{tenant}`, and `gateway_tool_call_restarts_total{provider}`.

p50 and p95 come from the histogram:

```
histogram_quantile(0.95, sum by (le, provider) (rate(gateway_latency_ms_bucket[1m])))
```

**Proved by:** `tests/unit/test_metrics.py`, `tests/unit/test_load.py`.
