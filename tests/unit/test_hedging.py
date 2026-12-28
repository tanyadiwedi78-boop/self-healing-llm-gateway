"""Hedging: two providers, one answer, and the bill for the one nobody reads.

The tradeoff is the feature. A hedged request costs a second provider call, and
the gateway reports what that cost was when it can measure it and says so when
it cannot. These tests hold both halves: the race is real (the loser is
cancelled, not awaited), and the accounting is honest about a cancelled call.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.services import cost_service, gateway_service
from app.storage import health_store, spend

API_KEY = "sk-test-tenant-a"
BODY = {"messages": [{"role": "user", "content": "hello there agent"}]}
PRICES = {
    "mock/a": {"input_per_million": 1.0, "output_per_million": 2.0},
    "mock/b": {"input_per_million": 1.0, "output_per_million": 2.0},
}


def headers(**extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "hedge", **extra}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("HEDGE_ENABLED", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["a", "b"], "deferrable": ["a", "b"]}')
    get_settings.cache_clear()
    health_store._store = None
    spend._store = None
    monkeypatch.setattr(cost_service, "load_prices", lambda: PRICES)

    def two_providers():
        return [
            Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5),
            Provider(name="b", model="mock/b", api_key=SecretStr("x"), timeout_seconds=5),
        ]

    monkeypatch.setattr(gateway_service, "get_enabled_providers", two_providers)

    calls = {"a": 0, "b": 0}
    real_call = mock.call_mock

    async def counting_call(provider, request, timeout_seconds=None):
        calls[provider.name] = calls.get(provider.name, 0) + 1
        return await real_call(provider, request, timeout_seconds)

    monkeypatch.setattr(mock, "call_mock", counting_call)

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client, calls

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None
    spend._store = None


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_a_hedged_request_asks_both_providers_and_returns_the_faster_one(client):
    test_client, calls = client
    mock.set_behavior("a", latency_ms=300)
    mock.set_behavior("b", latency_ms=0)

    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))
    body = response.json()

    assert response.status_code == 200
    assert body["gateway_metadata"]["provider"] == "b"
    assert body["gateway_metadata"]["hedged"] is True
    # Nothing failed, so this is not a fallback: the race was the plan.
    assert body["gateway_metadata"]["fallback_used"] is False
    assert body["gateway_metadata"]["attempts"] == []
    assert calls["a"] == 1
    assert calls["b"] == 1


def test_without_the_header_one_provider_is_asked(client):
    test_client, calls = client
    mock.set_behavior("a", latency_ms=0)

    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers())
    body = response.json()

    assert response.status_code == 200
    assert body["gateway_metadata"]["hedged"] is False
    assert calls["a"] == 1
    assert calls["b"] == 0


def test_the_header_is_refused_when_hedging_is_switched_off(client, monkeypatch):
    test_client, _ = client
    monkeypatch.setenv("HEDGE_ENABLED", "false")
    get_settings.cache_clear()

    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"


def test_a_hedged_request_survives_the_first_provider_failing(client):
    test_client, _ = client
    mock.set_behavior("a", error="server_error")
    mock.set_behavior("b", latency_ms=0)

    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))
    body = response.json()

    assert response.status_code == 200
    assert body["gateway_metadata"]["provider"] == "b"
    assert "a:server_error" in body["gateway_metadata"]["attempts"]
    assert body["gateway_metadata"]["hedged"] is True


def test_the_loser_is_cancelled_instead_of_awaited(client):
    # a would take three seconds. If the gateway waited for it, the request
    # could not finish in under a second.
    test_client, _ = client
    mock.set_behavior("a", latency_ms=3000)
    mock.set_behavior("b", latency_ms=0)

    started = time.perf_counter()
    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert elapsed < 1.5
    assert response.json()["gateway_metadata"]["hedge_losers"] == ["a:cancelled"]


def test_a_cancelled_loser_is_reported_as_unknown_cost_not_as_free(client):
    test_client, _ = client
    mock.set_behavior("a", latency_ms=3000)
    mock.set_behavior("b", latency_ms=0)

    body = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"})).json()
    metadata = body["gateway_metadata"]

    # Nothing about a's tokens is known, so the honest answer is "not known".
    assert metadata["hedge_waste_known"] is False
    assert metadata["hedge_extra_tokens"] == 0
    assert sample("gateway_hedge_cancelled_total", {"provider": "a"}) >= 1


def test_when_both_finish_the_losers_usage_is_counted_exactly(client):
    test_client, _ = client
    mock.set_behavior("a", latency_ms=0)
    mock.set_behavior("b", latency_ms=0)

    before = sample("gateway_hedge_loser_tokens_total", {"provider": "b"})
    body = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"})).json()
    metadata = body["gateway_metadata"]

    assert metadata["provider"] == "a"
    assert metadata["hedge_losers"] == ["b:completed"]
    assert metadata["hedge_waste_known"] is True
    assert metadata["hedge_extra_tokens"] > 0
    assert metadata["hedge_extra_cost_usd"] > 0
    assert sample("gateway_hedge_loser_tokens_total", {"provider": "b"}) == before + metadata["hedge_extra_tokens"]


def test_the_losing_call_is_charged_to_the_tenant(client):
    # The money is gone whether or not the answer is read, so the budget sees it.
    import asyncio

    test_client, _ = client
    mock.set_behavior("a", latency_ms=0)
    mock.set_behavior("b", latency_ms=0)

    before = asyncio.run(spend.get_store().get_spent("tenant-a"))
    body = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"})).json()
    after = asyncio.run(spend.get_store().get_spent("tenant-a"))

    winner_cost = body["gateway_metadata"]["cost_usd"]
    extra = body["gateway_metadata"]["hedge_extra_cost_usd"]

    assert extra > 0
    assert after - before == pytest.approx(winner_cost + extra)


def test_a_hedge_with_one_callable_provider_falls_back_to_one_call(client):
    import asyncio

    test_client, calls = client
    store = health_store.get_store()
    asyncio.run(store.breaker_record("b:mock/b", ok=False, trip_needed=True))

    response = test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))
    body = response.json()

    assert response.status_code == 200
    assert body["gateway_metadata"]["provider"] == "a"
    assert body["gateway_metadata"]["hedged"] is False
    assert calls["a"] == 1
    assert calls["b"] == 0


def test_hedge_metrics_record_the_winner(client):
    test_client, _ = client
    mock.set_behavior("a", latency_ms=300)
    mock.set_behavior("b", latency_ms=0)

    before = sample("gateway_hedged_requests_total", {"winner": "b"})
    test_client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Hedge": "on"}))

    assert sample("gateway_hedged_requests_total", {"winner": "b"}) == before + 1
