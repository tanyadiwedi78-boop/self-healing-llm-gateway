from app.providers import chaos, mock
from app.providers.litellm_client import call_provider, stream_provider

MOCK_PREFIX = "mock/"


async def call(provider, request, max_tokens, timeout_seconds=None):
    # One entry point for a provider call, so the mock and the real client
    # behave the same way for everything above this line, including chaos.
    await chaos.apply(provider, timeout_seconds)
    if provider.model.startswith(MOCK_PREFIX):
        return await mock.call_mock(provider, request, timeout_seconds)
    return await call_provider(provider, request, max_tokens, timeout_seconds)


async def stream(provider, request, max_tokens, timeout_seconds=None):
    """Yield text deltas from one provider, chaos and mock included."""
    await chaos.apply(provider, timeout_seconds)

    rule = chaos.rule_for(provider.name)
    drop_after = rule.get("drop_after") if rule else None
    sent = 0

    if provider.model.startswith(MOCK_PREFIX):
        inner = mock.stream_mock(provider, request, timeout_seconds)
    else:
        inner = stream_provider(provider, request, max_tokens, timeout_seconds)

    async for delta in inner:
        yield delta
        sent += 1
        if drop_after is not None and sent >= drop_after:
            # The injected drop happens after the caller has the tokens, which
            # is what makes it a mid-stream failure rather than a plain error.
            from app.core import exceptions as errors

            raise errors.ProviderConnectionError("chaos stream dropped", provider=provider.name)
