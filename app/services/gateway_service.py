import logging
import time

from app.core.config import get_settings
from app.health import tracker
from app.observability import metrics
from app.routing import router as routing
from app.storage import spend
from app.core.exceptions import (
    AllProvidersFailedError,
    BudgetExceededError,
    DeadlineExceededError,
    GatewayError,
    ProviderError,
)
from app.providers.registry import get_enabled_providers
from app.resilience.retry import MIN_USEFUL_SECONDS, deadline_from, remaining_seconds, call_with_retries
from app.schemas.responses import (
    ChatCompletionResponse,
    ChatMessageResponse,
    ChoiceResponse,
    GatewayMetadata,
    UsageResponse,
)
from app.services import hedging
from app.services.cost_service import calculate_cost

logger = logging.getLogger(__name__)


def pick_max_tokens(requested):
    limit = get_settings().max_output_tokens
    if requested is None:
        return limit
    return min(requested, limit)


def choose_providers(meta):
    # The class decides the order. The breaker decides who is actually callable,
    # and it is asked later, once per provider.
    return routing.order(get_enabled_providers(), meta.request_class, get_settings())


def is_unfunded(error):
    # An account with no credit is our billing fact, not the provider's health.
    # Skip it and keep the chain alive instead of failing the whole request.
    return getattr(error, "unfunded", False)


def is_callers_fault(error):
    # bad request or blocked content: another provider would fail too
    if is_unfunded(error):
        return False
    return isinstance(error, ProviderError) and not error.counts_against_provider


def build_response(result, meta, attempts, start):
    cost = calculate_cost(result.model, result.prompt_tokens, result.completion_tokens)
    elapsed_ms = (time.perf_counter() - start) * 1000

    logger.info(
        f"request_ok request_id={meta.request_id} tenant={meta.tenant_id} "
        f"feature={meta.feature} provider={result.provider} cost_usd={cost} "
        f"fallback_used={len(attempts) > 0} deadline_ms={meta.deadline_ms}"
    )

    metrics.record_cost(meta.tenant_id, meta.feature, cost)
    metrics.observe_latency(result.provider, meta.request_class, elapsed_ms)
    if attempts:
        metrics.record_fallback(meta.request_class)

    return ChatCompletionResponse(
        id=f"chatcmpl-{meta.request_id}",
        created=int(time.time()),
        model=result.model,
        choices=[
            ChoiceResponse(
                message=ChatMessageResponse(content=result.content or None, tool_calls=result.tool_calls),
                finish_reason=result.finish_reason,
            )
        ],
        usage=UsageResponse(
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=result.prompt_tokens + result.completion_tokens,
        ),
        gateway_metadata=GatewayMetadata(
            provider=result.provider,
            request_id=meta.request_id,
            latency_ms=elapsed_ms,
            cost_usd=cost,
            fallback_used=len(attempts) > 0,
            attempts=attempts,
        ),
    )


async def check_budget(meta):
    """Refuse before anything is spent, not after."""
    if not meta.budget_usd:
        return

    spent = await spend.get_store().get_spent(meta.tenant_id)
    if spent < meta.budget_usd:
        return

    metrics.record_budget_refusal(meta.tenant_id)
    logger.warning(
        f"budget_exceeded request_id={meta.request_id} tenant={meta.tenant_id} "
        f"spent_usd={spent:.4f} budget_usd={meta.budget_usd:.4f}"
    )
    raise BudgetExceededError(
        f"Tenant {meta.tenant_id} has used its budget of {meta.budget_usd} USD for this period."
    )


async def handle_chat(request, meta):
    start = time.perf_counter()
    max_tokens = pick_max_tokens(request.max_tokens)

    # One absolute deadline for the whole request. Retries and fallback both
    # spend from it, so a slow provider cannot stretch the request.
    deadline_at = deadline_from(meta.deadline_ms)

    await check_budget(meta)

    providers = choose_providers(meta)
    if not providers:
        raise AllProvidersFailedError(
            f"No provider is enabled for the '{meta.request_class}' request class."
        )

    if meta.hedge:
        hedged = await handle_hedged(request, meta, deadline_at, max_tokens, providers, start)
        if hedged is not None:
            return hedged

    attempts = []   # failed tries, like "openrouter:rate_limit"

    for position, provider in enumerate(providers):
        # How many providers are still candidates, this one included. Each gets
        # a share of what is left of the deadline, so the last one is never
        # handed an empty budget by a slow one in front of it.
        candidates_left = len(providers) - position

        # Ask the breaker before spending anything on this provider.
        if not await tracker.allowed(provider.name):
            attempts.append(f"{provider.name}:circuit_open")
            metrics.record_attempt(provider.name, meta.request_class, "circuit_open")
            logger.warning(
                f"provider_skipped request_id={meta.request_id} provider={provider.name} "
                f"reason=circuit_open"
            )
            continue

        if remaining_seconds(deadline_at) <= MIN_USEFUL_SECONDS:
            attempts.append(f"{provider.name}:not_tried")
            raise DeadlineExceededError(
                "Deadline reached before every provider could be tried.",
                attempts=attempts,
            )

        try:
            result = await call_with_retries(provider, request, max_tokens, deadline_at, candidates_left)

        except DeadlineExceededError:
            # This provider used the whole budget and never answered. That is a
            # slow provider, so it counts against its health like any timeout.
            await tracker.record_failure(provider.name, "deadline")
            attempts.append(f"{provider.name}:deadline")
            metrics.record_attempt(provider.name, meta.request_class, "deadline")
            raise DeadlineExceededError(
                "Deadline reached before a provider answered.",
                attempts=attempts,
            ) from None

        except GatewayError as error:
            if is_callers_fault(error):
                raise

            attempts.append(f"{provider.name}:{error.error_type}")
            metrics.record_attempt(provider.name, meta.request_class, "error")
            metrics.record_error(provider.name, error.error_type)
            logger.warning(
                f"provider_failed request_id={meta.request_id} tenant={meta.tenant_id} "
                f"provider={provider.name} error_type={error.error_type} unfunded={is_unfunded(error)}"
            )

            # A provider that cannot be billed is not unhealthy, it is unfunded.
            if error.counts_against_provider:
                await tracker.record_failure(provider.name, error.error_type)
            continue

        except Exception:
            # a bug in an adapter must not break the request
            attempts.append(f"{provider.name}:unexpected_error")
            logger.error(
                f"provider_unexpected_error request_id={meta.request_id} provider={provider.name}",
                exc_info=True,
            )
            continue

        await tracker.record_success(provider.name, result.latency_ms)
        metrics.record_attempt(provider.name, meta.request_class, "ok")
        response = build_response(result, meta, attempts, start)
        await spend.get_store().add_spend(meta.tenant_id, response.gateway_metadata.cost_usd)
        return response

    if attempts and all(attempt.endswith(":circuit_open") for attempt in attempts):
        # Every provider this class may use is out. That is a clear reason, and
        # it must not turn into a fallthrough to a provider the class did not pick.
        raise AllProvidersFailedError(
            "Every provider for this request class is unavailable: all breakers are open.",
            attempts=attempts,
        )

    raise AllProvidersFailedError("All providers failed.", attempts=attempts)


async def handle_hedged(request, meta, deadline_at, max_tokens, providers, start):
    """Race two providers and keep the first good answer.

    Returns None when there is nothing to race (fewer than two callable
    providers), so the caller falls back to the ordinary sequential path instead
    of failing a request that one provider could still answer.
    """
    settings = get_settings()
    attempts = []
    candidates = []

    for provider in providers:
        if not await tracker.allowed(provider.name):
            attempts.append(f"{provider.name}:circuit_open")
            metrics.record_attempt(provider.name, meta.request_class, "circuit_open")
            continue
        candidates.append(provider)
        if len(candidates) >= settings.hedge_max_providers:
            break

    if len(candidates) < 2:
        logger.warning(
            f"hedge_skipped request_id={meta.request_id} callable={len(candidates)} "
            f"reason=not_enough_providers"
        )
        return None

    winner, result, losers = await hedging.race(
        candidates,
        request,
        max_tokens,
        deadline_at,
        settings.hedge_delay_ms,
    )

    for entry in losers:
        if entry["state"] == "failed":
            attempts.append(f"{entry['provider']}:{getattr(entry['exception'], 'error_type', 'unexpected_error')}")
            metrics.record_attempt(entry["provider"], meta.request_class, "error")
            error = entry["exception"]
            if isinstance(error, GatewayError) and error.counts_against_provider:
                await tracker.record_failure(entry["provider"], error.error_type)
        # A cancelled loser did not fail: it lost a race. It is reported in
        # hedge_losers, not in attempts, so fallback_used stays false for a
        # request that its first choice answered.

    if winner is None:
        if attempts and all(attempt.endswith(":circuit_open") for attempt in attempts):
            raise AllProvidersFailedError(
                "Every provider for this request class is unavailable: all breakers are open.",
                attempts=attempts,
            )
        raise AllProvidersFailedError("Every provider in the hedge failed.", attempts=attempts)

    await tracker.record_success(winner.name, result.latency_ms)
    metrics.record_attempt(winner.name, meta.request_class, "ok")

    response = build_response(result, meta, attempts, start)
    extra_tokens, extra_cost, waste_known = hedging.wasted(losers)

    response.gateway_metadata.hedged = True
    response.gateway_metadata.hedge_losers = [f"{entry['provider']}:{entry['state']}" for entry in losers]
    response.gateway_metadata.hedge_extra_tokens = extra_tokens
    response.gateway_metadata.hedge_extra_cost_usd = extra_cost
    response.gateway_metadata.hedge_waste_known = waste_known

    metrics.record_hedge(winner.name, losers, extra_tokens, extra_cost)

    # The answer is charged like any other, and the losing call was paid for too,
    # so it is money spent on this tenant's behalf even though nobody reads it.
    await spend.get_store().add_spend(meta.tenant_id, response.gateway_metadata.cost_usd)
    if extra_cost:
        await spend.get_store().add_spend(meta.tenant_id, extra_cost)

    logger.info(
        f"hedge_result request_id={meta.request_id} winner={winner.name} "
        f"losers={response.gateway_metadata.hedge_losers} extra_tokens={extra_tokens} "
        f"extra_cost_usd={extra_cost} waste_known={waste_known}"
    )
    return response
