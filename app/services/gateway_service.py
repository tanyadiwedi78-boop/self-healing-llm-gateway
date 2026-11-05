import logging
import time

from app.core.config import get_settings
from app.core.exceptions import AllProvidersFailedError, GatewayError, ProviderError
from app.providers.caller import call
from app.providers.registry import get_enabled_providers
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
    # Phase 3: the router replaces this
    return get_enabled_providers()


def is_callers_fault(error):
    # bad request or blocked content: another provider would fail too
    return isinstance(error, ProviderError) and not error.counts_against_provider


def build_response(result, meta, attempts, start):
    cost = calculate_cost(result.model, result.prompt_tokens, result.completion_tokens)
    elapsed_ms = (time.perf_counter() - start) * 1000

    logger.info(
        f"request_ok request_id={meta.request_id} tenant={meta.tenant_id} "
        f"feature={meta.feature} provider={result.provider} cost_usd={cost} "
        f"fallback_used={len(attempts) > 0}"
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

    providers = choose_providers(meta)
    if not providers:
        raise AllProvidersFailedError("No provider is enabled.")

    attempts = []   # failed tries, like "groq:rate_limit"

    for provider in providers:
        try:
            result = await call(provider, request, max_tokens)
        except GatewayError as error:
            if is_callers_fault(error):
                raise
            attempts.append(f"{provider.name}:{error.error_type}")
            logger.warning(
                f"provider_failed request_id={meta.request_id} tenant={meta.tenant_id} "
                f"provider={provider.name} error_type={error.error_type}"
            )
            continue
        except Exception:
            # a bug in an adapter must not break the request
            attempts.append(f"{provider.name}:unexpected_error")
            logger.error(
                f"provider_unexpected_error request_id={meta.request_id} provider={provider.name}",
                exc_info=True,
            )
            continue

        return build_response(result, meta, attempts, start)

    raise AllProvidersFailedError("All providers failed.", attempts=attempts)