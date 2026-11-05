from app.providers import mock
from app.providers.litellm_client import call_provider

MOCK_PREFIX = "mock/"


async def call(provider, request, max_tokens):
    if provider.model.startswith(MOCK_PREFIX):
        return await mock.call_mock(provider, request)
    return await call_provider(provider, request, max_tokens)