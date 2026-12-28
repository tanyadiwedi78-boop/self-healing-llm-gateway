from app.providers import chaos, mock
from app.providers.litellm_client import call_provider

MOCK_PREFIX = "mock/"


async def call(provider, request, max_tokens, timeout_seconds=None):
    # One entry point for a provider call, so the mock and the real client
    # behave the same way for everything above this line, including chaos.
    await chaos.apply(provider, timeout_seconds)
    if provider.model.startswith(MOCK_PREFIX):
        return await mock.call_mock(provider, request, timeout_seconds)
    return await call_provider(provider, request, max_tokens, timeout_seconds)
