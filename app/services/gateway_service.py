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


def estimate_tokens(request) -> int:
    chars = sum(len(message.content or "") for message in request.messages)
    return max(1, chars // 4)


def estimate_max_cost(provider, request, max_tokens: int) -> float:
    """The most this request could cost on this provider, before it is sent."""
    return calculate_cost(provider.model, estimate_tokens(request), max_tokens)


class Reservation:
    """What this request has claimed of the tenant's budget."""

    def __init__(self, tenant: str, amount: float):
        self.tenant = tenant
        self.amount = amount


def refuse_budget(meta, spent: float) -> None:
    metrics.record_budget_refusal(meta.tenant_id)
    logger.warning(
        f"budget_exceeded request_id={meta.request_id} tenant={meta.tenant_id} "
        f"spent_usd={spent:.6f} budget_usd={meta.budget_usd:.6f}"
    )
    raise BudgetExceededError(
        f"Tenant {meta.tenant_id} has used its budget of {meta.budget_usd} USD for this period."
    )


async def reserve_budget(meta, request, provider, max_tokens: int) -> Reservation:
    """Claim the worst case of this request, atomically, before it is sent.

    A free provider has no price, so there is nothing to reserve and the plain
    check is enough: nothing can be spent. Everything else reserves, because a
    check followed by a charge is two steps and two workers can both pass a
    budget with room for one.
    """
    if not meta.budget_usd:
        return Reservation(meta.tenant_id, 0.0)

    amount = estimate_max_cost(provider, request, max_tokens)
    store = spend.get_store()

    if amount <= 0:
        spent = await store.get_spent(meta.tenant_id)
        if spent >= meta.budget_usd:
            refuse_budget(meta, spent)
        return Reservation(meta.tenant_id, 0.0)

    admitted, total = await store.reserve(meta.tenant_id, amount, meta.budget_usd)
    if not admitted:
        refuse_budget(meta, total)
    return Reservation(meta.tenant_id, amount)


async def settle_budget(reservation: Reservation, actual_cost: float) -> None:
    """Replace the reservation with what was really spent, refunding the rest."""
    await spend.get_store().settle(reservation.tenant, reservation.amount, actual_cost)


async def handle_chat(request, meta):
    start = time.perf_counter()
    max_tokens = pick_max_tokens(request.max_tokens)

    # One absolute deadline for the whole request. Retries and fallback both
    # spend from it, so a slow provider cannot stretch the request.
    deadline_at = deadline_from(meta.deadline_ms)

    providers = choose_providers(meta)
    if not providers:
        raise AllProvidersFailedError(
            f"No provider is enabled for the '{meta.request_class}' request class."
        )

    reservation = await reserve_budget(meta, request, providers[0], max_tokens)

    try:
        response, charged = await _run_providers(
            request, meta, deadline_at, max_tokens, providers, start, reservation
        )
    except BaseException:
        # Nothing answered, so nothing was spent: give the reservation back.
        await settle_budget(reservation, 0.0)
        raise

    await settle_budget(reservation, charged)
    return response


async def _run_providers(request, meta, deadline_at, max_tokens, providers, start, reservation):
    if meta.hedge:
        hedged = await handle_hedged(request, meta, deadline_at, max_tokens, providers, start)
        if hedged is not None:
            charged = hedged.gateway_metadata.cost_usd + hedged.gateway_metadata.hedge_extra_cost_usd
            return hedged, charged

    attempts = []   # failed tries, like "openrouter:rate_limit"

    for position, provider in enumerate(providers):
        # How many providers are still candidates, this one included. Each gets
        # a share of what is left of the deadline, so the last one is never
        # handed an empty budget by a slow one in front of it.
        candidates_left = len(providers) - position

        # Ask the breaker before spending anything on this provider.
        if not await tracker.allowed(provider):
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
            await tracker.record_failure(provider, "deadline")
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
                await tracker.record_failure(provider, error.error_type)
            continue

        except Exception:
            # a bug in an adapter must not break the request
            attempts.append(f"{provider.name}:unexpected_error")
            logger.error(
                f"provider_unexpected_error request_id={meta.request_id} provider={provider.name}",
                exc_info=True,
            )
            continue

        await tracker.record_success(provider, result.latency_ms)
        metrics.record_attempt(provider.name, meta.request_class, "ok")
        response = build_response(result, meta, attempts, start)
        return response, response.gateway_metadata.cost_usd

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
        if not await tracker.allowed(provider):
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

    by_name = {provider.name: provider for provider in candidates}

    for entry in losers:
        if entry["state"] == "failed":
            attempts.append(f"{entry['provider']}:{getattr(entry['exception'], 'error_type', 'unexpected_error')}")
            metrics.record_attempt(entry["provider"], meta.request_class, "error")
            error = entry["exception"]
            if isinstance(error, GatewayError) and error.counts_against_provider:
                await tracker.record_failure(by_name[entry["provider"]], error.error_type)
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

    await tracker.record_success(winner, result.latency_ms)
    metrics.record_attempt(winner.name, meta.request_class, "ok")

    response = build_response(result, meta, attempts, start)
    extra_tokens, extra_cost, waste_known = hedging.wasted(losers)

    response.gateway_metadata.hedged = True
    response.gateway_metadata.hedge_losers = [f"{entry['provider']}:{entry['state']}" for entry in losers]
    response.gateway_metadata.hedge_extra_tokens = extra_tokens
    response.gateway_metadata.hedge_extra_cost_usd = extra_cost
    response.gateway_metadata.hedge_waste_known = waste_known

    metrics.record_hedge(winner.name, losers, extra_tokens, extra_cost)

    logger.info(
        f"hedge_result request_id={meta.request_id} winner={winner.name} "
        f"losers={response.gateway_metadata.hedge_losers} extra_tokens={extra_tokens} "
        f"extra_cost_usd={extra_cost} waste_known={waste_known}"
    )
    return response
