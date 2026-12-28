import logging
import time

from app.core.config import get_settings
from app.health import tracker
from app.core.exceptions import (
    AllProvidersFailedError,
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
from app.services.cost_service import calculate_cost

logger = logging.getLogger(__name__)


def pick_max_tokens(requested):
    limit = get_settings().max_output_tokens
    if requested is None:
        return limit
    return min(requested, limit)


def choose_providers(meta):
    # Phase 3: the router replaces this. Today the configured order is the
    # fallback order, which is why the unfunded provider sits last.
    return get_enabled_providers()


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

    return ChatCompletionResponse(
        id=f"chatcmpl-{meta.request_id}",
        created=int(time.time()),
        model=result.model,
        choices=[
            ChoiceResponse(
                message=ChatMessageResponse(content=result.content),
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


async def handle_chat(request, meta):
    start = time.perf_counter()
    max_tokens = pick_max_tokens(request.max_tokens)

    # One absolute deadline for the whole request. Retries and fallback both
    # spend from it, so a slow provider cannot stretch the request.
    deadline_at = deadline_from(meta.deadline_ms)

    providers = choose_providers(meta)
    if not providers:
        raise AllProvidersFailedError("No provider is enabled.")

    attempts = []   # failed tries, like "openrouter:rate_limit"

    for provider in providers:
        # Ask the breaker before spending anything on this provider.
        if not await tracker.allowed(provider.name):
            attempts.append(f"{provider.name}:circuit_open")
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
            result = await call_with_retries(provider, request, max_tokens, deadline_at)

        except DeadlineExceededError:
            # This provider used the whole budget and never answered. That is a
            # slow provider, so it counts against its health like any timeout.
            await tracker.record_failure(provider.name, "deadline")
            attempts.append(f"{provider.name}:deadline")
            raise DeadlineExceededError(
                "Deadline reached before a provider answered.",
                attempts=attempts,
            ) from None

        except GatewayError as error:
            if is_callers_fault(error):
                raise

            attempts.append(f"{provider.name}:{error.error_type}")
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
        return build_response(result, meta, attempts, start)

    raise AllProvidersFailedError("All providers failed.", attempts=attempts)
