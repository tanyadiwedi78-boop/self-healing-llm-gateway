# Changelog - Self-Healing LLM Gateway

All notable changes to this project will be documented in this file.

## [Unreleased] - 2026-10-15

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

