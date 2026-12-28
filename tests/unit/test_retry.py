import asyncio
import time

import pytest

from app.core.config import get_settings
from app.core.exceptions import (
    BadRequestError,
    DeadlineExceededError,
    ProviderServerError,
    RateLimitError,
)
from app.providers.models import Provider
from app.resilience import retry

REQUEST = type("Request", (), {"messages": []})()


@pytest.fixture(autouse=True)
def fast_settings(monkeypatch):
    """Small delays so the suite stays fast, and a clean cache around every test."""
    monkeypatch.setenv("MAX_RETRIES", "2")
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.01")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "0.05")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def make_provider(timeout_seconds=5.0):
    from pydantic import SecretStr

    return Provider(
        name="fake",
        model="fake/model",
        api_key=SecretStr("x"),
        timeout_seconds=timeout_seconds,
    )


def test_backoff_is_capped_and_jittered():
    values = [retry.backoff_seconds(3, 1.0, 4.0) for _ in range(200)]

    assert all(0 <= value <= 4.0 for value in values)
    # Jitter means the waits are not all the same number.
    assert len(set(values)) > 50


def test_backoff_grows_with_the_attempt():
    ceiling_first = max(retry.backoff_seconds(0, 1.0, 100.0) for _ in range(50))
    ceiling_fourth = max(retry.backoff_seconds(3, 1.0, 100.0) for _ in range(50))

    assert ceiling_fourth > ceiling_first


def test_a_later_attempt_never_waits_less_than_an_earlier_one():
    # Equal jitter: the fixed half of the wait grows with the attempt, so no
    # sample of a second wait can be shorter than any sample of the first.
    first = [retry.backoff_seconds(0, 1.0, 100.0) for _ in range(200)]
    second = [retry.backoff_seconds(1, 1.0, 100.0) for _ in range(200)]

    assert min(second) >= max(first)


def test_only_retryable_errors_are_retried():
    assert retry.is_retryable(RateLimitError("slow down"), 0, 2) is True
    assert retry.is_retryable(ProviderServerError("boom"), 0, 2) is True
    # A bad request fails the same way on every attempt.
    assert retry.is_retryable(BadRequestError("your fault"), 0, 2) is False
    # Attempts are bounded.
    assert retry.is_retryable(RateLimitError("slow down"), 2, 2) is False


def test_retries_then_succeeds(monkeypatch):
    calls = []

    async def flaky(provider, request, max_tokens, timeout_seconds=None):
        calls.append(timeout_seconds)
        if len(calls) < 3:
            raise RateLimitError("try again", provider=provider.name)
        return "answer"

    monkeypatch.setattr(retry, "call", flaky)
    result = asyncio.run(
        retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(5000))
    )

    assert result == "answer"
    assert len(calls) == 3


def test_retries_stop_at_max_retries(monkeypatch):
    calls = []

    async def always_500(provider, request, max_tokens, timeout_seconds=None):
        calls.append(1)
        raise ProviderServerError("boom", provider=provider.name)

    monkeypatch.setattr(retry, "call", always_500)

    with pytest.raises(ProviderServerError):
        asyncio.run(
            retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(5000))
        )

    assert len(calls) == 3   # the first call plus max_retries


def test_a_bad_request_is_not_retried(monkeypatch):
    calls = []

    async def bad_request(provider, request, max_tokens, timeout_seconds=None):
        calls.append(1)
        raise BadRequestError("your fault", provider=provider.name)

    monkeypatch.setattr(retry, "call", bad_request)

    with pytest.raises(BadRequestError):
        asyncio.run(
            retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(5000))
        )

    assert len(calls) == 1


def test_a_slow_provider_is_bounded_by_the_deadline(monkeypatch):
    calls = []

    async def slow(provider, request, max_tokens, timeout_seconds=None):
        calls.append(timeout_seconds)
        # A real slow provider answers only after the time it was given.
        await asyncio.sleep(timeout_seconds)
        raise ProviderServerError("too slow", provider=provider.name)

    monkeypatch.setattr(retry, "call", slow)
    started = time.perf_counter()

    with pytest.raises(DeadlineExceededError):
        asyncio.run(
            retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(200))
        )

    elapsed = time.perf_counter() - started
    assert elapsed < 0.6, f"took {elapsed:.2f}s for a 0.2s deadline"
    # The attempt was given only the time that was left, not the provider timeout.
    assert calls[0] <= 0.2


def test_no_retry_when_the_wait_would_pass_the_deadline(monkeypatch):
    calls = []

    async def fail_fast(provider, request, max_tokens, timeout_seconds=None):
        calls.append(1)
        raise RateLimitError("slow down", provider=provider.name)

    def five_second_wait(attempt, base_seconds, cap_seconds):
        # Fixed, so the test is about the rule and not about the dice.
        return 5.0

    monkeypatch.setattr(retry, "backoff_seconds", five_second_wait)
    monkeypatch.setattr(retry, "call", fail_fast)
    started = time.perf_counter()

    with pytest.raises(RateLimitError):
        asyncio.run(
            retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(300))
        )

    elapsed = time.perf_counter() - started
    assert len(calls) == 1
    assert elapsed < 0.3, f"waited {elapsed:.2f}s instead of giving up"


def test_an_expired_deadline_never_calls_a_provider(monkeypatch):
    calls = []

    async def any_call(provider, request, max_tokens, timeout_seconds=None):
        calls.append(1)
        return "answer"

    monkeypatch.setattr(retry, "call", any_call)

    with pytest.raises(DeadlineExceededError):
        asyncio.run(
            retry.call_with_retries(make_provider(), REQUEST, 100, retry.deadline_from(0))
        )

    assert calls == []
