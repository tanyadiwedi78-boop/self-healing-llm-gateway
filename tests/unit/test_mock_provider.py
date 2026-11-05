import asyncio

import pytest
from pydantic import SecretStr

from app.core import exceptions as errors
from app.providers import mock
from app.providers.caller import call
from app.providers.models import Provider
from app.schemas.requests import ChatRequest


def setup_function():
    mock.reset_behaviors()


def make_provider(name="a"):
    return Provider(name=name, model=f"mock/{name}", api_key=SecretStr("x"), timeout_seconds=5)


def run_call(provider):
    request = ChatRequest(messages=[{"role": "user", "content": "hello world"}])
    return asyncio.run(call(provider, request, max_tokens=50))


def test_success():
    result = run_call(make_provider("a"))
    assert result.provider == "a"
    assert result.content == "mock answer from a"
    assert result.prompt_tokens >= 1


def test_error_is_raised():
    mock.set_behavior("a", error="rate_limit")
    with pytest.raises(errors.RateLimitError):
        run_call(make_provider("a"))


def test_only_chosen_provider_fails():
    mock.set_behavior("a", error="server_error")
    assert run_call(make_provider("b")).provider == "b"


def test_fail_rate_zero_never_fails():
    mock.set_behavior("a", error="timeout", fail_rate=0.0)
    for _ in range(20):
        run_call(make_provider("a"))


def test_latency():
    mock.set_behavior("a", latency_ms=100)
    assert run_call(make_provider("a")).latency_ms >= 80


def test_unknown_error_name():
    with pytest.raises(ValueError):
        mock.set_behavior("a", error="no_such_error")