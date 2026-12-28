import asyncio
import random
import time

from app.core import exceptions as errors
from app.providers.models import CallResult

ERROR_TYPES = {
    "rate_limit": errors.RateLimitError,
    "timeout": errors.ProviderTimeoutError,
    "server_error": errors.ProviderServerError,
    "connection_error": errors.ProviderConnectionError,
    "provider_auth": errors.ProviderAuthError,
    "model_not_found": errors.ProviderModelNotFoundError,
    "quota_exceeded": errors.ProviderQuotaError,
    "bad_request": errors.BadRequestError,
    "content_filter": errors.ContentFilterError,
}

behaviors = {}   # provider name -> how it behaves now


def set_behavior(name, latency_ms=0, error=None, fail_rate=1.0):
    if error is not None and error not in ERROR_TYPES:
        raise ValueError(f"Unknown error name: {error}")
    behaviors[name] = {"latency_ms": latency_ms, "error": error, "fail_rate": fail_rate}


def reset_behaviors():
    behaviors.clear()


async def call_mock(provider, request, timeout_seconds=None):
    behavior = behaviors.get(provider.name, {})
    latency_ms = behavior.get("latency_ms", 0)
    error = behavior.get("error")
    fail_rate = behavior.get("fail_rate", 1.0)

    start = time.perf_counter()
    delay = latency_ms / 1000

    # A provider that answers slower than the time allowed has failed, exactly
    # like a real one. This is the slow-failure case every deadline has to catch.
    if timeout_seconds is not None and delay > timeout_seconds:
        await asyncio.sleep(timeout_seconds)
        raise errors.ProviderTimeoutError(
            f"mock slow answer, {delay:.2f}s needed, {timeout_seconds:.2f}s allowed",
            provider=provider.name,
        )

    await asyncio.sleep(delay)

    # fails after the delay, like a slow real provider
    if error is not None and random.random() < fail_rate:
        raise ERROR_TYPES[error](f"mock {error}", provider=provider.name)

    answer = f"mock answer from {provider.name}"
    prompt_chars = sum(len(message.content) for message in request.messages)

    return CallResult(
        provider=provider.name,
        model=provider.model,
        content=answer,
        finish_reason="stop",
        prompt_tokens=max(1, prompt_chars // 4),   # about 4 characters per token
        completion_tokens=len(answer.split()),
        latency_ms=(time.perf_counter() - start) * 1000,
    )
