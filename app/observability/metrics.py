"""What the gateway measures about itself.

Every series here exists to answer one question a chaos run asks: what changed
when a provider broke, and what did the gateway do about it. The labels are
bounded on purpose (provider, request class, error type, tenant, feature), since
an unbounded label turns a metric into a memory leak.
"""

from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter(
    "gateway_requests_total",
    "Provider attempts by outcome.",
    ["provider", "request_class", "status"],
)

ERRORS = Counter(
    "gateway_errors_total",
    "Provider failures by error type.",
    ["provider", "error_type"],
)

FALLBACKS = Counter(
    "gateway_fallbacks_total",
    "Requests answered by something other than the first choice.",
    ["request_class"],
)

BREAKER_OPENS = Counter(
    "gateway_breaker_opens_total",
    "Times a provider's breaker moved from closed to open.",
    ["provider"],
)

COST = Counter(
    "gateway_cost_usd_total",
    "Cost of answered requests, in USD.",
    ["tenant", "feature"],
)

LATENCY = Histogram(
    "gateway_latency_ms",
    "End to end request latency in milliseconds.",
    ["provider", "request_class"],
    buckets=(5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10_000, 30_000),
)

BREAKER_STATE = Gauge(
    "gateway_breaker_state",
    "Breaker state: 0 closed, 1 half open, 2 open.",
    ["provider"],
)

QUEUE_DEPTH = Gauge(
    "gateway_queue_depth",
    "Deferrable jobs waiting to be served.",
)

QUEUE_ENQUEUED = Counter(
    "gateway_queue_enqueued_total",
    "Deferrable jobs put on the queue because no provider could serve them.",
)

QUEUE_DRAINED = Counter(
    "gateway_queue_drained_total",
    "Deferrable jobs served from the queue.",
)

QUEUE_DROPPED = Counter(
    "gateway_queue_dropped_total",
    "Deferrable jobs dropped without being served.",
    ["reason"],
)

IDEMPOTENT_REPLAYS = Counter(
    "gateway_idempotent_replays_total",
    "Requests answered from a stored idempotent response instead of a provider.",
)

BUDGET_REFUSALS = Counter(
    "gateway_budget_refusals_total",
    "Requests refused because the tenant had used its budget.",
    ["tenant"],
)

TOOL_CALL_RESTARTS = Counter(
    "gateway_tool_call_restarts_total",
    "A streamed tool call thrown away and started again on the next provider.",
    ["provider"],
)

STREAM_USAGE = Counter(
    "gateway_stream_usage_total",
    "Streamed requests by where their token counts came from.",
    ["source"],
)

STREAM_TOKENS = Counter(
    "gateway_stream_tokens_total",
    "Tokens on the stream path, reported by the provider or estimated.",
    ["source", "kind"],
)

STREAM_COST = Counter(
    "gateway_stream_cost_usd_total",
    "Cost of streamed requests in USD, by where the token counts came from.",
    ["source"],
)

HEDGED = Counter(
    "gateway_hedged_requests_total",
    "Requests sent to more than one provider at once, by the provider that won.",
    ["winner"],
)

HEDGE_CANCELLED = Counter(
    "gateway_hedge_cancelled_total",
    "Hedged calls cancelled because another provider answered first.",
    ["provider"],
)

HEDGE_LOSER_TOKENS = Counter(
    "gateway_hedge_loser_tokens_total",
    "Tokens spent on answers that lost the race, where the count was known.",
    ["provider"],
)

HEDGE_LOSER_COST = Counter(
    "gateway_hedge_loser_cost_usd_total",
    "Money spent on answers that lost the race, where the count was known.",
    ["provider"],
)

STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}


def record_attempt(provider: str, request_class: str, status: str) -> None:
    REQUESTS.labels(provider=provider, request_class=request_class, status=status).inc()


def record_error(provider: str, error_type: str) -> None:
    ERRORS.labels(provider=provider, error_type=error_type).inc()


def record_fallback(request_class: str) -> None:
    FALLBACKS.labels(request_class=request_class).inc()


def record_breaker_open(provider: str) -> None:
    BREAKER_OPENS.labels(provider=provider).inc()


def record_cost(tenant: str, feature: str, cost_usd: float) -> None:
    COST.labels(tenant=tenant, feature=feature).inc(cost_usd)


def observe_latency(provider: str, request_class: str, latency_ms: float) -> None:
    LATENCY.labels(provider=provider, request_class=request_class).observe(latency_ms)


def set_breaker_state(provider: str, state: str) -> None:
    BREAKER_STATE.labels(provider=provider).set(STATE_VALUES.get(state, 0))


def set_queue_depth(depth: int) -> None:
    QUEUE_DEPTH.set(depth)


def record_queue_enqueued() -> None:
    QUEUE_ENQUEUED.inc()


def record_queue_drained() -> None:
    QUEUE_DRAINED.inc()


def record_queue_dropped(reason: str) -> None:
    QUEUE_DROPPED.labels(reason=reason).inc()


def record_idempotent_replay() -> None:
    IDEMPOTENT_REPLAYS.inc()


def record_budget_refusal(tenant: str) -> None:
    BUDGET_REFUSALS.labels(tenant=tenant).inc()


def record_tool_call_restart(provider: str) -> None:
    TOOL_CALL_RESTARTS.labels(provider=provider).inc()


def record_hedge(winner: str, losers: list[dict], extra_tokens: int, extra_cost: float) -> None:
    HEDGED.labels(winner=winner).inc()

    completed = [entry for entry in losers if entry["state"] == "completed" and entry["result"] is not None]

    for entry in losers:
        if entry["state"] == "cancelled":
            HEDGE_CANCELLED.labels(provider=entry["provider"]).inc()
        if entry["state"] == "completed" and entry["result"] is not None:
            result = entry["result"]
            HEDGE_LOSER_TOKENS.labels(provider=entry["provider"]).inc(
                result.prompt_tokens + result.completion_tokens
            )
            if extra_cost and completed:
                HEDGE_LOSER_COST.labels(provider=entry["provider"]).inc(extra_cost / len(completed))


def record_stream_usage(source: str, prompt_tokens: int, completion_tokens: int, cost_usd: float) -> None:
    STREAM_USAGE.labels(source=source).inc()
    STREAM_TOKENS.labels(source=source, kind="prompt").inc(prompt_tokens)
    STREAM_TOKENS.labels(source=source, kind="completion").inc(completion_tokens)
    STREAM_COST.labels(source=source).inc(cost_usd)
