"""A drop_after chaos rule must break a stream, not fail it before it starts.

If the injected error fires at the caller boundary, the stream never sends a
token and the continuation path is never reached. That made a "mid-stream drop"
that was really a failure at token zero, which is a different failure and a
weaker one.
"""

import asyncio

import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.core.exceptions import GatewayError
from app.providers import caller, chaos
from app.providers.models import Provider
from app.schemas.requests import ChatRequest

PROVIDER = Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5)
REQUEST = ChatRequest(messages=[{"role": "user", "content": "hello"}])


@pytest.fixture(autouse=True)
def chaos_on(monkeypatch):
    monkeypatch.setenv("ENABLE_CHAOS", "true")
    get_settings.cache_clear()
    chaos.reset()
    yield
    chaos.reset()
    get_settings.cache_clear()


async def collect():
    """Drain one stream, returning the text that arrived and the error, if any."""
    seen = []
    error = None
    try:
        async for delta in caller.stream(PROVIDER, REQUEST, 10, 5):
            seen.append(delta.content)
    except GatewayError as caught:
        error = caught
    return seen, error


def test_a_drop_after_rule_does_not_fail_before_the_first_token():
    chaos.set_rule("a", error="connection_error", drop_after=2)

    # No raise: the stream starts, and the drop happens after the deltas.
    asyncio.run(chaos.apply(PROVIDER))


def test_the_tokens_arrive_before_the_drop():
    chaos.set_rule("a", error="connection_error", drop_after=2)

    seen, error = asyncio.run(collect())

    assert seen == ["mock ", "answer "]
    assert error is not None
    assert error.error_type == "connection_error"


def test_the_drop_uses_the_error_type_the_rule_asked_for():
    chaos.set_rule("a", error="rate_limit", drop_after=1)

    seen, error = asyncio.run(collect())

    assert seen == ["mock "]
    assert error is not None
    assert error.error_type == "rate_limit"


def test_a_rule_without_a_drop_still_fails_at_the_boundary():
    chaos.set_rule("a", error="server_error")

    seen, error = asyncio.run(collect())

    assert seen == []
    assert error is not None
    assert error.error_type == "server_error"
