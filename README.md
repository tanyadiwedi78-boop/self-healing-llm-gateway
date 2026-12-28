# Self-Healing LLM Gateway

One service every model call goes through. Applications call it in the OpenAI request shape, and it decides which provider answers, watches how each provider is behaving, moves traffic when one breaks, and records what each tenant spent. The reliability logic (fallback, retries, deadlines, health window, circuit breaker) is written here, not delegated to LiteLLM: LiteLLM only translates the call to each provider.

Providers configured today, in fallback order: Gemini, OpenRouter, OpenAI. OpenAI is configured but unfunded, so it sits last and a payment error is never retried.

**A provider can break in the middle of live traffic and the caller does not find out: the gateway retries inside a deadline it owns, moves to the next provider, and only refuses when every provider it is allowed to use is out.**

Everything below is measured on this repo by running it, and each row names the test that proves it.

## Chaos run

Measured, not described. Every number below comes from one run of `scripts/chaos_run.py` against a real Redis, on 2026-12-28, at commit `fa183a7`, the queue fix that run produced (the table itself was published in `4db22a7`). Two providers, both on the mock, named `gemini` and `openrouter` so the routing and fallback order are the production ones. Per phase: 120 requests at 12 concurrent, request deadline 3 s, retries 2, health window minimum 10 samples, error rate threshold 0.30, breaker cooldown 5 s, half open successes 2. Cost is the mock priced at the real providers' published rates.

| Run | Providers | Injected failure | What the caller saw | Availability | p50 | p95 |
|---|---|---|---|---|---|---|
| 1 | both healthy | none | 120 answered by gemini | 100% | 18 ms | 38 ms |
| 2 | gemini broken, openrouter healthy | `server_error` on gemini | 120 answered, all 120 fell back to openrouter | 100% | 26 ms | 126 ms |
| 3 | every provider broken, interactive | `server_error` on both | 120 refused, `503 all_providers_failed` | 0% | 28 ms | 124 ms |
| 4 | every provider broken, deferrable | `server_error` on both | 30 accepted, `202` with a request id, queued | n/a, accepted | 16 ms | 17 ms |
| 5 | every provider broken, then reset | none after reset | 109 answered, 11 refused while the breaker cooldown ran | 91% | 22 ms | 27 ms |
| 6 | recovered | none | 120 answered by gemini | 100% | 16 ms | 19 ms |

What the run says, in order:

- **A single provider outage is invisible to the caller.** Run 2 answered every request, with 120 fallbacks recorded in `/metrics` and throughput down from 561 to 253 rps. The cost is latency, not errors: p95 went from 38 ms to 126 ms because each request still paid the broken provider's failure first, until the breaker opened.
- **A total outage is honest.** Run 3 refused all 120 in about 28 ms at p50, rather than making 120 callers wait for a timeout.
- **Deferrable work survives it.** Run 4 queued all 30 requests instead of refusing them, and they were served when a provider returned.
- **Recovery is not instant, and the table shows it.** Run 5 starts the moment the fault is cleared, so its first requests still meet open breakers. 11 of 120 were refused before the cooldown expired and the probes closed the breaker: 4.29 s from reset to the first 200.
- **After that it is back to baseline.** Run 6 is within a millisecond of run 1.

The run found a real defect and it is fixed in the same branch: the queue's admission check used a `WATCH` loop, and under 12 concurrent pushers it exhausted its retries and told callers the queue was full when it was only busy. 10 of the 30 deferrable requests in the first version of this run were refused for that reason. Admission is now one atomic `INCR` against a counter of admitted jobs, reconciled against the stream at startup, and `tests/unit/test_queue.py` fires 30 concurrent pushes at a limit of 10 at the store the app itself builds, and asserts exactly 10 get in. The same counter is what a finished job gives back: an acknowledged entry leaves the stream with its slot, so the queue can admit again after it has drained.

Reproduce it:

```
ENABLE_CHAOS=true ENABLE_MOCK_PROVIDER=true GATEWAY_API_KEY=<admin> \
  uvicorn demo_app:app --app-dir scripts --port 8000
python scripts/chaos_run.py --tenant-key <from add_tenant> --admin-key <admin>
```

### The same gateway against a real provider

The chaos run above uses two mock providers, because it measures the gateway's own behaviour under load and a real provider would add its own noise. One run was made against a real provider as well, on 2026-12-28, with the real Gemini key: `gemini` was real, the second provider was the mock, real Redis, real HTTP, request deadline 12 s, provider timeout 10 s, retries 1. Numbers from `/metrics` and from what the caller received.

| What | Result |
|---|---|
| 12 requests, real provider healthy | 12 answered, 9 by Gemini and 3 by the mock after a real provider timeout, p50 1848 ms, p95 9088 ms, 3 fallbacks, cost $0.000352 |
| A real answer, no mock involved | "A circuit breaker automatically interrupts the flow of electricity when it detects an overload or a short circuit to prevent damage and fire.", 13 prompt + 24 completion tokens, $0.00003925 at the prices in `pricing.json` |
| Real provider broken with chaos | 12 of 12 answered by the mock, 12 fallbacks, p50 107 ms |
| Every provider broken | 12 of 12 refused `503`, p50 114 ms |
| Deferrable while broken | 4 of 4 accepted `202` and queued |
| Recovery after reset | first `200` after 5.77 s, breaker half open then closed |
| A stream from the real provider | first delta 1201 ms, caller's text `Red, blue` |

Two things this run showed that the mock run could not:

- **The free-tier key is flaky in a way no mock is.** It answers in 0.4 to 0.9 s, then throws `429` quota for a second, and sometimes `503 model experiencing high demand`. The gateway retried those, opened the breaker at an error rate of 0.42, and moved traffic to the mock: the caller saw 12 answers out of 12 where the provider offered 9.
- **The deadline split was missing.** In the run before the fix, one of those slow real calls used the whole 12 s deadline and the request answered `504` while the mock, which answers in a millisecond, was never tried. That is the defect `tests/unit/test_deadline_budget.py` now covers, and the table above is the same 12 requests after the fix: 12 answers, 3 of them from the fallback.

## Failure scenarios

Every row says what the gateway does today and which test proves it. A row that is not built says so.

| Scenario | What the gateway does | Proved by |
|---|---|---|
| A provider fails fast | Retries only retryable errors with jittered backoff inside the request deadline, then falls back to the next provider. The failure goes into the health window. | `tests/unit/test_retry.py`, `tests/unit/test_chat_router.py::test_fallback_is_visible` |
| A provider fails slowly | One absolute deadline per request, and each attempt gets its share of what is left. With two providers still candidates each gets half, so a provider that hangs cannot spend the budget the provider behind it needs. When every candidate has had its share and none answered, the caller gets `504 deadline_exceeded` with the attempts list, not a 20 second hang. | `tests/unit/test_retry.py::test_a_slow_provider_is_bounded_by_the_deadline`, `tests/unit/test_deadline_budget.py::test_a_slow_provider_cannot_starve_the_one_behind_it`, `tests/unit/test_main.py::test_a_short_deadline_returns_504_with_the_attempts` |
| A provider dies under load | Error rate over a rolling window opens the breaker for that provider and model, and traffic moves to the next provider without failing the request. | `tests/unit/test_breaker_flow.py`, `tests/unit/test_health_store.py` |
| One model breaks, its sibling is fine | Breaker state and the health window are keyed by provider and model, so a retired or rate limited model does not stop traffic to another model on the same account. | `tests/unit/test_model_breakers.py::test_one_model_failing_does_not_open_another_models_breaker` |
| A caller sends bad requests | `bad_request` and `content_filter` are the caller's fault, not the provider's: they are raised without touching the health window, so a burst of them cannot open a breaker. A burst of 5xx or timeouts does open it. | `tests/unit/test_model_breakers.py` |
| The breaker opens | No traffic at all is spent on that provider; the request skips it and records `circuit_open` in the attempts list. | `tests/unit/test_breaker.py`, `tests/unit/test_breaker_flow.py` |
| The breaker recovers | After a cooldown, a bounded number of real probes go through. It closes only after the configured number of successful probes in a row, and a failed probe reopens it with a longer cooldown. | `tests/unit/test_breaker.py::test_enough_successful_probes_close_the_breaker`, `tests/unit/test_breaker_flow.py` |
| A cheap class and a latency sensitive class | Each request class carries its own ordered provider list, so interactive traffic goes to the fast provider first and deferrable traffic to the cheap one first. A provider that is not in the class list is not a fallback for that class. | `tests/unit/test_router.py`, `tests/unit/test_metrics.py::test_the_class_decides_the_order` |
| Every provider in the class is open | A clean `503` that says all breakers are open, with every skipped provider named in the attempts list. The request does not fall through to a provider the class did not choose. | `tests/unit/test_metrics.py::test_every_provider_in_the_class_being_open_is_a_clean_503` |
| A second worker sees the same state | Breaker state and the health window live in Redis, and every transition is one transaction, so two workers cannot both take the single probe. | `tests/unit/test_health_store.py::test_two_workers_cannot_both_take_the_single_probe`, `::test_a_restarted_process_still_sees_an_open_breaker` |
| An unfunded provider is in the chain | A 402 or quota error is classified as unfunded: never retried, never counted against the provider's health, and it skips to the next provider instead of ending the request. | `tests/unit/test_chat_router.py::test_an_unfunded_provider_is_skipped_and_the_chain_continues` |
| A stream breaks mid-answer | The tokens already sent stay sent, so the next provider is asked to continue from that text with the partial answer in the conversation and an instruction not to repeat it. The caller sees one continuous answer, and the final metadata chunk reports the provider that finished and what was tried before it. Measured with a real provider: two real tokens arrived, the stream broke, the mock finished the answer, and nothing was repeated. | `tests/unit/test_streaming.py`, `tests/unit/test_chaos_drop.py` |
| A stream breaks during a tool call | A tool call is not continued, it is restarted. Fragments are held until one provider has finished the call, so a break throws the partial call away and the next provider starts the same call from the original request. The caller gets one complete call whose arguments parse, never a fragment and never a merged object. | `tests/unit/test_tool_calls.py::test_a_break_during_a_tool_call_stream_restarts_on_the_next_provider`, `::test_no_part_of_the_broken_call_reaches_the_caller` |
| An agent sends a tool result back | The conversation keeps its shape: an assistant message with `tool_calls`, then a `tool` message addressed by `tool_call_id`, both passed to the provider unchanged. Tools and `tool_choice` reach the provider as the caller wrote them. | `tests/unit/test_tool_calls.py::test_a_tool_result_round_trip_reaches_the_provider` |
| A provider returns a tool call whose arguments are not JSON | It is treated as a provider failure, recorded against its health, and the next provider is asked. A caller that runs tools must never be handed arguments that do not parse. | `tests/unit/test_tool_calls.py::test_a_provider_that_sends_broken_json_is_not_believed` |
| A request with a slow provider and a fast one available | `X-Hedge: on` sends it to both, keeps the first good answer and cancels the other, so the caller gets the fast provider's latency instead of waiting for the slow one. Measured: p95 384 ms to 165 ms on 40 synthetic requests, at one extra provider call per request. | `tests/unit/test_hedging.py` |
| The cost of a streamed answer | The provider's own usage block is read from the final chunk when it sends one, and an estimate from text length is used only when it does not. Every answer says which it used, the two are counted separately in `/metrics`, and a streamed request is charged to the tenant's budget like any other. | `tests/unit/test_stream_usage.py` |
| A retry after a write | A request with an `Idempotency-Key` claims the key before anything is sent. A repeat returns the stored answer with `X-Idempotency-Replay: true` and never reaches a provider, so a retry cannot repeat a side effect. | `tests/unit/test_idempotency.py::test_the_same_key_twice_makes_one_provider_call` |
| A duplicate idempotency key | The same key with a different body is a `422 idempotency_key_reused`, not a replay of an answer to a different question. A duplicate while the first is still running gets `409`. Keys are scoped per tenant, so two tenants cannot collide. | `tests/unit/test_idempotency.py` |
| A tenant over budget | A request reserves its worst case atomically before it is sent, and settles to the real cost after, so two workers cannot both pass a budget with room for one. Over budget answers `429 budget_exceeded` with no provider call, and one tenant running out does not touch another. | `tests/unit/test_budgets.py`, `tests/integration/test_multi_worker_redis.py::test_two_workers_cannot_double_spend_a_budget_with_room_for_one` |
| Deferrable work during an outage | Interactive callers get a `503` at once. Deferrable work is accepted with `202` and a request id, waits on a bounded queue, and is served when a provider returns; the caller collects it from `GET /v1/requests/{id}`. | `tests/unit/test_queue.py::test_queued_work_is_served_when_a_provider_returns` |
| A worker dies holding a queued job | The queue is a Redis Stream with a consumer group. A taken job stays in the group's pending list until it is acknowledged after its result is recorded, so a dead worker's entry is claimed by another consumer after `QUEUE_CLAIM_IDLE_MS`. Measured with two real gateway processes and one real Redis: the first took the job and was killed, the second claimed it and the caller's poll answered 200 instead of 404. | `tests/integration/test_queue_recovery.py::test_a_job_held_by_a_dead_worker_is_served_by_another` |
| A queued job is delivered twice | A job carries its own key, `gw:job:{request_id}`, claimed before the provider call. A second delivery replays the stored result instead of calling a provider again. Measured across two deliveries of the same job: the provider was called once. | `tests/integration/test_queue_recovery.py::test_a_redelivered_job_bills_the_provider_once` |
| The queue is full | A full queue refuses with `503 queue_full` instead of growing. Work older than `QUEUE_MAX_AGE_SECONDS` is dropped with a reason and answers `410`, never served late. | `tests/unit/test_queue.py::test_a_full_queue_refuses_instead_of_growing`, `::test_work_that_waited_too_long_is_dropped_with_a_reason` |
| Breaking a provider on purpose | `POST /chaos/inject` makes a named provider fail, answer slowly, or fail a share of calls, at the one boundary every provider call passes through. It needs `ENABLE_CHAOS=true` and the admin key, and the injected latency respects the request deadline like a real slow provider. | `tests/unit/test_chaos.py` |
| Many users at once | 150 requests in flight together, one provider failing every one: every request answers, every counter adds up exactly, and no request is lost or double counted. | `tests/unit/test_load.py` |
| Load with an outage in the middle | 120 synthetic requests per phase at 20 concurrent through the real gateway: one provider down answered 120/120 with p95 277 ms against a 210 ms baseline; every provider down answered 0/120, all `503`, in under 300 ms at p95. Load synthetic, gateway and Redis real. | `scripts/load_run.py` |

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

Built and tested: request path, tenant auth, metadata, deadlines, retries with backoff and jitter, provider fallback, per class routing, Redis health window, circuit breaker with half open probes and stated recovery, idempotency keys, the deferrable queue on a Redis Stream with consumer groups, at-least-once delivery, a per-job key and a jittered retry wait, per tenant budgets with atomic reservations, streaming with mid-stream continuation, tool calls with restart-on-break, streamed cost from the provider's own usage block, hedging with its cost measured, chaos injection, Prometheus metrics, per provider pricing, and a concurrent load test.

Next: the ninety second demo recording, and hedging after that.

## Streaming: what is proven and what is not

A stream that breaks after forty tokens cannot be retried from the beginning, so the fallback continues: the partial answer goes into the conversation as an assistant message, plus an instruction not to repeat what is already written, and the next provider writes the rest.

Proven, against a mock that drops at a chosen token and against a drop injected through `/chaos/inject`:

- The events, the framing and the `[DONE]` terminator.
- The provider order, and the breaker being asked before a stream starts.
- A mid-stream failure being recorded against that provider's health.
- The partial text reaching the next provider, and the caller seeing one continuous answer with no repeated tokens.

Proven with a real provider (Gemini, real key, 2026-12-28):

- A healthy stream: first delta in **1201 ms**, the caller's text was `Red, blue`.
- A drop injected after two deltas: the caller received `Red,` and ` blue` from the real provider, the stream broke, and the mock finished the answer. The caller's final text was `Red, bluemock answer from mock`, the partial text appears exactly once, and the metadata chunk reported `attempts: ["gemini:connection_error"]`, `fallback_used: true`.

The seam in that text is the mock, not the gateway: the mock only continues its own sentence, so it appends its canned answer instead of finishing Gemini's. A real model reads the assistant message and the instruction, which is the case below that is still unproven.

Not proven:

- A real connection dropping mid-token: the drop above was injected at the boundary, so the network itself was not the thing that broke.
- A partial UTF-8 character at the break.
- A real provider obeying the continuation instruction instead of repeating itself. The mock obeys it because it is written to; a real model might not.
- Usage and cost for a stream, which are estimated from text length until a provider reports real token counts.

## Agent traffic: tool calls restart, prose continues

Agent traffic is not chat traffic. A chat answer is prose, and prose can be continued: the next provider reads what is already written and writes the rest. A tool call is a JSON object that will be executed, and half of one is not a prefix of anything. Appending a second provider's arguments to it produces either invalid JSON or, worse, valid JSON that nobody wrote.

So the gateway treats the two differently, and the split is in `app/services/stream_service.py`:

- **Prose** keeps the continuation path described above.
- **A tool-call request** (`tools` present) buffers every fragment until one provider has finished the call. Nothing reaches the caller before that, so a break has nothing to un-send. The partial call is discarded, the next provider is asked with the original request, and the caller receives exactly one complete call. If the arguments do not parse as JSON, the call is not passed on at all: the provider is treated as failed and the next one is asked.

Measured on the mock, which streams the arguments in three fragments and drops at a chosen one:

| Scenario | What the caller got | Metadata |
|---|---|---|
| Tool call, first provider healthy | one call, `{"city": "Lucknow", "days": 1}`, `finish_reason: tool_calls` | `provider: a` |
| Tool call, first provider drops after 2 deltas | one call from the second provider, arguments parse, `{` appears once | `attempts: ["a:connection_error"]`, `tool_call_restarts: 1`, `provider: b` |
| Tool call, first provider sends arguments that are not JSON | one call from the second provider | `attempts: ["a:invalid_tool_json"]` |
| Prose, first provider drops after 2 deltas | one continuous answer, no repeated text | `attempts: ["a:connection_error"]`, no restart count |

The restart count is exposed as `gateway_tool_call_restarts_total{provider}` so a run can show how often a provider broke in the middle of an agent turn.

Six of the eight tests in `tests/unit/test_tool_calls.py` fail on `step10-deadline-and-drop`, which has no tool path at all, so the file is not restating behaviour that already existed.

What is not proven: a real provider dropping a connection in the middle of a streamed tool call. The passthrough itself is exercised against the mock, and the argument-fragment merge is the same code a real provider's fragments go through.

## Streaming cost: reported by the provider, or estimated and labelled

Providers do not report usage in the middle of a stream. Most send a usage block in the final chunk if the request asks for it, and the gateway now asks (`stream_options: {"include_usage": true}`) and reads it. When a provider sends nothing, the cost is estimated from the length of the text, and the answer says so. A number that is a bill and a number that is a guess must not look the same in a table.

Measured against the real Gemini key on 2026-12-28, one gateway process, real Redis:

| What | Token counts | Where they came from | Cost at `pricing.json` |
|---|---|---|---|
| A streamed prose answer, `Red, blue` | 8 prompt, 3 completion | `usage_source: provider` | $0.0000065 |
| A streamed tool call, `get_weather` | 77 prompt, 17 completion | `usage_source: provider` | $0.00004475 |
| The same shape against a mock that sends no usage block | 4 prompt, 4 completion | `usage_source: estimated`, `usage_is_estimated: true` | not priced: the mock is $0 in `pricing.json` |

The first two are the provider's own counts, which is why the tool call's prompt is 77 tokens and not the 10 a character estimate of the message would produce: a tool schema is expensive, and only the provider knows by how much.

The metadata chunk of every stream carries `prompt_tokens`, `completion_tokens`, `cost_usd`, `usage_source` and `usage_is_estimated`. `/metrics` counts the two sources separately (`gateway_stream_usage_total{source}`, `gateway_stream_tokens_total{source,kind}`, `gateway_stream_cost_usd_total{source}`), so a run can report how much of its cost figure is measured.

Streamed requests are now charged to the tenant's budget. Before this branch they were not charged at all: a tenant could stream all day and the budget would never see it.

## Hedging: what it buys, and what it costs

A fallback only helps after the first provider has failed. The slowest thing a healthy provider does is take its time, and no retry fixes that. Hedging sends the same request to a second provider while the first is still thinking, keeps whichever answers first, and cancels the other. It is off by default and a caller asks for it with `X-Hedge: on`, because it roughly doubles the provider cost of every request that uses it.

Measured on 2026-12-28 through the real HTTP endpoint, real Redis, real gateway code: 40 requests per phase at 8 concurrent. The providers are mocks with injected latency, because the subject is the gateway's own behaviour under a slow tail; one provider is usually 80 ms and sometimes 400, the other steady at 120. Synthetic load, labelled as such.

| | Answered | p50 | p95 | Max | Provider calls | Request cost |
|---|---|---|---|---|---|---|
| Plain request | 40/40 | 240.3 ms | 383.8 ms | 394.6 ms | 40 | $0.00028 |
| Hedged (`X-Hedge: on`) | 40/40 | **144.8 ms** | **164.8 ms** | 172.6 ms | **80** | $0.0000873 |

The tail is what changes: p95 fell from 384 ms to 165 ms, and the maximum from 395 ms to 173 ms, at the cost of one extra provider call per request. The winners were openrouter 33 times and gemini 7: the race is real, and which provider wins depends on the moment.

Two numbers in that table need a warning rather than a claim:

- The hedged phase's request cost is *lower* because the cheaper provider won most of the races. That is a price difference between two mocks, not a saving from hedging. The honest statement is that hedging spends one extra call per request; what that call costs depends on the provider that loses.
- The losing call was cancelled before it reported usage in all 40 requests, so `hedge_waste_known` is `false` and `hedge_extra_tokens` is 0. Zero here means unknown, not free: the provider may still bill the prompt. When a loser does finish, its usage is counted exactly and reported in `hedge_extra_tokens`, `hedge_extra_cost_usd` and `gateway_hedge_loser_tokens_total{provider}`.

Measured with a real provider: 3 hedged requests racing the real Gemini key against a mock slowed to 3 seconds. Gemini won all 3, in 480 to 520 ms, and the mock's call was cancelled each time. Nothing failed, so `fallback_used` stayed false and `hedge_losers` read `["mock:cancelled"]`.

What is not built: hedging a stream. Two streams racing would mean the caller receives two answers and the gateway picks a winner mid-sentence; that is a different design with a different failure mode, and it is not in this branch.

## Budgets under more than one worker

A budget checked before a request and charged after it is two steps, so two workers can both read a total with room for one request, both send it, and both charge afterwards. The tenant ends up over budget and no single worker did anything wrong.

Now a request claims its worst case before it is sent, in one operation: a Lua script that reads the period's total and reserves in the same step, so two workers cannot both pass a budget with room for one. When the answer arrives the reservation is settled to the real cost and the difference is refunded.

| What | Result |
|---|---|
| Reservation for a request of 1 prompt token and a 10 token cap, at 1 USD per million | 0.000011 USD |
| Real cost of that request when it answered | 0.000005 USD, refunded after the answer |
| Budget of 0.000012, two processes, 5 reservation attempts each | **1 admitted in total**, 9 refused, spent 0.000011 |
| Same budget, two processes, one idempotency key | one `claimed`, one `conflict` |
| Same, breaker open with a probe due | exactly one process took the probe |

The last two rows are not new behaviour, but they are now tested the way they fail: `tests/integration/test_multi_worker_redis.py` starts a real `redis-server` and two real Python processes, because two coroutines in one process share memory and would prove nothing.

The cost of the reservation is a conservative refusal: a request whose worst case does not fit is refused even when its real cost would have. A request that dies between reserving and settling leaves its reservation until the period ends, which is the safe direction for a budget.

## A load test with an outage in the middle (synthetic load)

The load is synthetic. The providers are mocks, because a free-tier key cannot take this request rate and would measure the provider's rate limiter instead of the gateway. Everything else is real: the gateway code, the HTTP path, the breaker and health window, and a real Redis. Each phase starts from a clean gateway and a flushed Redis, so a phase measures its own fault rather than the breaker state the phase before it left behind.

120 requests per phase at 20 concurrent, request body with `max_tokens: 32`, retries 0, health minimum 10 samples, error rate threshold 0.30, breaker cooldown 2 s. Measured 2026-12-28:

| Phase | Answered | Availability | p50 | p95 | Max |
|---|---|---|---|---|---|
| Baseline, both providers healthy | 120/120 | 100% | 69.6 ms | 210.1 ms | 218.5 ms |
| One provider returning 5xx | 120/120 | **100%** | 101.0 ms | 276.9 ms | 283.1 ms |
| Every provider returning 5xx | 0/120 | **0%**, all `503` | 78.0 ms | 298.2 ms | 316.9 ms |
| After the fault is cleared, clean gateway | 120/120 | 100% | 64.0 ms | 226.4 ms | 236.8 ms |

What the run says:

- **One provider down costs latency, not availability.** All 120 answered, and p95 moved from 210 ms to 277 ms, because the first requests still pay the broken provider's failure before the breaker opens and the rest go straight to the healthy one.
- **A total outage is a fast, honest refusal.** 120 of 120 answered `503` rather than hanging; p95 298 ms is how long it took to say no, not a timeout.
- **Nothing is left behind.** With the fault gone, the clean gateway is back at baseline within noise.

The absolute numbers are higher than the mock's 20 ms because they include the client, the event loop and connection handling at 20 concurrent; the shift between phases is the number that means something.

Reproduce it:

```
python scripts/load_run.py
```

## Known trade-offs

- The chat endpoint does not declare a `response_model`. A deferrable request can answer `202` with a queue acknowledgement instead of a completion, so an accurate schema would be a union, and a tight schema that describes only the happy path would lie. Loose beats wrong for now.
- The class list is the set a class may use. A newly enabled provider is invisible to every class until it is added to `REQUEST_CLASS_PREFERENCES`, which is deliberate: no silent fallthrough to a provider the class never chose.
- A queued job is now at-least-once, not at-most-once: a worker that dies holding an entry leaves it pending and another consumer claims it after `QUEUE_CLAIM_IDLE_MS`. The per-job key is what stops a redelivery from billing a provider twice, and a job past `QUEUE_MAX_DELIVERIES` goes to `gw:queue:dead` instead of looping. A retried job is re-added at the tail, so a stream gives no ordering guarantee for retries.
- A queued job waits its own jittered, doubling backoff between attempts, drawn from the same `backoff_seconds` the provider retries use and capped by `RETRY_MAX_DELAY_SECONDS`. A job that waits is held in `gw:queue:delayed` scored by its due time, so the wait survives a restart and two workers cannot release the same job. The wait is capped, so a long outage cannot park work past `QUEUE_MAX_AGE_SECONDS`; what happens then is the drop with a reason described above.
- The concurrent load test runs on the in process store, so it needs no Redis server. A load run against a real Redis, with the pool checked for leaks, belongs with the chaos run.
- The deadline is split across the providers still to be tried, so with several candidates left an attempt gets less than the provider's own timeout. A provider that would have answered in five seconds against a twelve second deadline gets six, not twelve, when one other candidate is behind it. That is the price of never handing the last provider an empty budget.
- The model ids in `config.py` are unverified against the live providers. Prices come from the published pages recorded in `pricing.json`.
- Streaming continuation is proven against the mock and against an injected drop, not against a real provider connection. The section above says exactly which parts.
- Hedging costs one extra provider call per hedged request, and a cancelled losing call may still be billed by the provider. The gateway reports the loser's tokens only when the loser finished; otherwise it says the cost is unknown.
- Breaker and health state are keyed by `provider:model`. Upgrading from a build that keyed them by provider alone leaves the old keys unread: every breaker starts closed and the health window empty, which is the same state a fresh Redis would give. Nothing needs migrating; a provider that was open simply gets traffic again once.
- A budget reservation is the request's worst case, so a request whose worst case does not fit is refused even if its real cost would have. A reservation left by a crashed request holds its money until the period ends.
- A provider reports usage only in its final chunk, so a stream's exact cost is known after the money is spent. The budget is checked before the stream against what the tenant has already spent, exactly as for a buffered request, so one stream can overshoot the budget by its own cost.
- A provider that does not report usage gets an estimate, labelled as one. The estimate is characters/4, which is wrong in the third decimal and can be wrong by more on a prompt full of JSON or tool schemas.
- A tool-call stream is atomic by design: the caller gets nothing until the whole call has arrived, so the time to the first byte of a tool call is the whole call's latency. That is the price of never handing an application half a JSON object. A caller that wants token-by-token prose and tool calls in the same response is not served by this.
- A tool-call restart re-runs the call on the next provider, so the work the first provider did is lost rather than resumed. For an agent that is the right trade: a resumed tool call is a corrupted one.

## Metrics

`GET /metrics` exposes, per provider and per request class: request attempts by outcome, errors by type, fallbacks, breaker opens, breaker state as a gauge, request latency as a histogram (p50 and p95 through `histogram_quantile`), cost by tenant and feature, streamed requests and their tokens and cost split by whether the counts were reported or estimated, tool-call restarts by provider, hedged requests by winner, hedge cancellations, and the tokens and cost of losing calls, queue depth, jobs enqueued, drained and dropped by reason, idempotent replays, and budget refusals by tenant. That is the set a chaos run is read from, so the before and after table is measured rather than described.
