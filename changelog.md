# Changelog - Self-Healing LLM Gateway

All notable changes to this project will be documented in this file.

## [Unreleased] - 2026-10-15

### The deferrable queue is a Redis Stream now (2026-12-28, branch `step18-queue-wired`)

A list queue lost the job with the worker: `LPOP` takes it, and a process that dies holding it leaves nothing behind. The queue is now a Redis Stream with a consumer group, and the guarantee is at-least-once.

- `XADD` on admit, `XREADGROUP` to take, `XACK` only after the result is recorded, `XAUTOCLAIM` to claim an entry a dead consumer left pending after `QUEUE_CLAIM_IDLE_MS`.
- Every job carries its own key, `gw:job:{request_id}`, claimed with `SET NX` before `handle_chat`. A second delivery replays the stored result; a redelivered entry takes the claim over, because the idle window is the lease.
- Past `QUEUE_MAX_DELIVERIES` a job goes to `gw:queue:dead` with a reason and is acknowledged, so a poison job cannot loop.
- Proven in the request path, not in isolation: two real gateway processes share one real Redis. The first takes a job and is killed while holding it; the second claims the entry and the caller's `GET /v1/requests/{id}` answers `200` with the completion instead of `404`. A job delivered twice bills the provider once, counted in Redis across processes.

Suite 184 → 186.


### Load test with an injected outage (2026-12-28, branch `step16-load-outage`)

`scripts/load_run.py` runs four phases of the same traffic through the real gateway and a real Redis: baseline, one provider returning 5xx, every provider returning 5xx, then a clean gateway once the fault is cleared. Each phase starts from a flushed Redis and a fresh process, so a phase measures its own fault.

Measured: baseline 120/120 at p50 69.6 ms and p95 210.1 ms; one provider down 120/120 at p50 101.0 ms and p95 276.9 ms; every provider down 0/120, all `503`, p95 298.2 ms; after the fault cleared 120/120 at p95 226.4 ms.

The load is synthetic and the README says so in those words: the providers are mocks, because a free-tier key cannot take this rate. The gateway code, HTTP path, breaker, health window and Redis are real.


### Breaker and health keyed by provider and model (2026-12-28, branch `step15-model-breakers`)

State was keyed by provider name alone, so one retired or rate limited model took every other model on that account out of service with it.

- `provider_key()` in `app/storage/health_state.py` is `name:model`; the health window, the breaker hash and the half-open probe all use it. Metrics and log lines stay labelled by provider name so the dashboards do not churn.
- Client-side failures were already excluded: `bad_request` and `content_filter` carry `counts_against_provider: false` and are raised before any health record. `tests/unit/test_model_breakers.py` now pins it: five 400s leave the breaker closed with zero samples, while five 5xx or five timeouts open it.
- Migration: none needed. Old `gw:breaker:{provider}` and `gw:health:{provider}` keys are not read, so after an upgrade every breaker starts closed and the window empty, the same as a fresh Redis.

Five tests in `tests/unit/test_model_breakers.py`. Suite 177 → 182.


### Atomic budget reservation (2026-12-28, branch `step14-budget-reservation`)

Check-then-spend was a race: two workers could both read a total with room for one request and both charge after it.

- `reserve()` is one Lua script in Redis: read the period's total, compare with the budget, increment, in a single step. `settle()` replaces the reservation with the real cost and refunds the difference.
- The reservation is the request's worst case (prompt tokens plus the completion cap at the provider's price), so a request that could overshoot is refused rather than allowed to.
- The stream path reserves in the router before the response starts, so a refusal is still a 429 rather than an error inside a stream.
- `tests/integration/test_multi_worker_redis.py` starts a real redis-server and two real processes: with room for one reservation, exactly one is admitted; one idempotency key gets one `claimed` and one `conflict`; one half-open probe goes to one process.
- `tests/unit/test_budgets.py` is rewritten around reservations: the refund is asserted, and a concurrent pair is asserted to admit exactly one.

Suite 173 → 177, including 3 integration tests against a real Redis server.


### Hedging, with the cost measured instead of hidden (2026-12-28, branch `step13-hedging`)

`X-Hedge: on` sends one buffered request to two providers, keeps the first good answer and cancels the other. Off by default and refused with a 400 when `HEDGE_ENABLED` is false, so a caller is never told it got protection it did not get.

- The race is real: the loser is cancelled, not awaited. Measured on 40 synthetic requests at 8 concurrent, p95 fell from 383.8 ms to 164.8 ms, and the slowest request from 394.6 ms to 172.6 ms, at 80 provider calls instead of 40.
- The cost is reported honestly. A loser that finished has its tokens and money counted exactly. A loser that was cancelled is reported as unknown, because the provider may still bill it and the gateway has no token count. 40 of 40 losers in the run were cancelled, so the run reports `hedge_waste_known: false`, not zero.
- The losing call is charged to the tenant's budget, since the money is spent either way.
- Hedging a stream is not built, and the README says why.

Ten tests in `tests/unit/test_hedging.py`. Suite 163 → 173.


### Streamed cost from the provider's own usage block (2026-12-28, branch `step12-stream-usage`)

Every streamed answer used to be priced from characters/4 and reported as if that were the cost.

- The gateway asks for usage on the final chunk and reads it. Real Gemini does send it: a streamed prose answer reported 8 prompt and 3 completion tokens, and a streamed tool call 77 and 17, both `usage_source: provider`.
- When a provider sends nothing, the cost is an estimate, and the answer says `usage_source: estimated` and `usage_is_estimated: true`.
- The metadata chunk now carries the token counts and their source; `/metrics` counts reported and estimated streams, tokens and cost separately.
- Streamed requests are charged to the tenant's budget. Before this, a stream was free: the spend was never added.
- `as_dict` now handles SDK objects that are neither dicts nor pydantic models, which is how a provider's usage object can arrive.

Seven tests in `tests/unit/test_stream_usage.py`. Suite 156 → 163.


### Agent traffic: tool calls restart instead of continuing (2026-12-28, branch `step11-tool-calls`)

The gateway only understood prose. An agent sends `tools`, gets back a tool call, and sends the tool's result as a `tool` message addressed by `tool_call_id`; none of that survived the request schema, so a tool call was silently dropped at the edge.

- Tools, `tool_choice`, `tool_calls` and tool-result messages now pass through to the provider and back out to the caller unchanged.
- A streamed tool call is buffered until one provider finishes it. A break throws the partial call away and the next provider starts the same call from the original request, so the caller can never receive a fragment, a stitched object, or a call whose arguments do not parse.
- Prose keeps the continuation behaviour: nothing about the streaming path changed for a request without tools.
- A provider whose arguments are not valid JSON is treated as failed and recorded against its health, rather than believed.
- `gateway_tool_call_restarts_total{provider}` counts restarts.

Eight tests in `tests/unit/test_tool_calls.py`; six of them fail on `step10-deadline-and-drop`. Suite 148 → 156.


### Fixed after a run against a real provider (2026-12-28)

A run with one real provider (Gemini, free tier) and the mock as the second found two defects that no mock run had reached.

| Defect | What it looked like | Fix |
|---|---|---|
| A slow provider could eat the whole deadline | One real call hung until its 10 s provider timeout against a 12 s deadline, leaving nothing for the second provider. The caller got `504` while the mock, which answers in a millisecond, was never asked. | Each attempt now gets its share of what is left: `time left / providers still to try`. The last candidate always keeps a slice. `tests/unit/test_deadline_budget.py` fails without the fix and passes with it. |
| A `drop_after` chaos rule never reached the stream | A rule carrying both an `error` and a `drop_after` raised at the caller boundary, so the stream failed at token zero and the continuation path was unreachable through `/chaos/inject`. | `chaos.apply` leaves a `drop_after` rule to the stream, and the drop raises the error type the rule named. `tests/unit/test_chaos_drop.py`. |

Correction to the streaming record: the earlier claim that a mid-stream drop had been shown over HTTP was only ever true with mock providers, and only when the rule carried no `error`. Against a real provider it had not been run at all. It has now: two real tokens, the drop, then the mock finished the answer, with the partial text appearing once. The README and `docs/failures.md` say which parts are proven with a real provider and which are still not.

Also measured in that run: 12 requests, real provider healthy, 12 answered (9 real, 3 from the mock after a real timeout), p50 1848 ms, p95 9088 ms, $0.000352; a real answer costing $0.00003925 at the prices in `pricing.json`; a real stream with a 1201 ms first delta.

# Design Decisions

| # | Decision | Why |
|---|----------|-----|
| 1 | LiteLLM is used only as a translator (`acompletion`, `num_retries=0`, no Router) | Retry, fallback, health, and breaker logic are the core of the project, so they are our own code |
| 2 | Three providers: OpenAI, Groq, Gemini | Failover needs at least two alternatives, and hedging needs a third. Updated 2026-12-28: the set is Gemini, OpenRouter and OpenAI. Groq is gone, OpenRouter took its place, and OpenAI sits last because it is configured but unfunded. |
| 3 | Health window is time-based (60s), not count-based | Old samples must not affect health during quiet periods |
| 4 | Minimum 10 samples before error rate can trip the breaker | One failed request out of one must not open the breaker |
| 5 | Errors carry `counts_against_provider` | A bad request from a user must not make a provider look unhealthy |
| 6 | Tenant identity comes from the API key, never from a header | Cost attribution cannot be faked |
| 7 | `feature` is restricted to a safe pattern | It is a Prometheus label, and unbounded values would break metrics |
| 8 | Cost is calculated from our own `pricing.json` | No dependency on a library for a core feature |

