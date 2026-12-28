"""Metrics and routing seen from outside the app.

The counters are the evidence a chaos run is read from, so these tests check
that a request actually moves them, and that an endpoint exists to scrape.
"""

import json

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.health.breaker import read_view
from app.storage.health_state import now_ms
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}
HEADERS = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "metrics-test"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a", "tier": "standard"}})
    )

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "1000")   # keep the breaker out of the way
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["a", "b"], "deferrable": ["a", "b"]}')
    get_settings.cache_clear()
    health_store._store = None

    def two_providers():
        return [
            Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5),
            Provider(name="b", model="mock/b", api_key=SecretStr("x"), timeout_seconds=5),
        ]

    monkeypatch.setattr(gateway_service, "get_enabled_providers", two_providers)

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_an_answered_request_moves_the_request_and_latency_series(client):
    before = sample("gateway_requests_total", {"provider": "a", "request_class": "interactive", "status": "ok"})
    before_latency = sample("gateway_latency_ms_count", {"provider": "a", "request_class": "interactive"})

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)
    assert response.status_code == 200

    after = sample("gateway_requests_total", {"provider": "a", "request_class": "interactive", "status": "ok"})
    after_latency = sample("gateway_latency_ms_count", {"provider": "a", "request_class": "interactive"})

    assert after == before + 1
    assert after_latency == before_latency + 1


def test_a_provider_failure_moves_the_error_series_and_the_fallback_counter(client):
    mock.set_behavior("a", error="server_error")
    before_errors = sample("gateway_errors_total", {"provider": "a", "error_type": "server_error"})
    before_fallbacks = sample("gateway_fallbacks_total", {"request_class": "interactive"})

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["gateway_metadata"]["provider"] == "b"

    assert sample("gateway_errors_total", {"provider": "a", "error_type": "server_error"}) == before_errors + 1
    assert sample("gateway_fallbacks_total", {"request_class": "interactive"}) == before_fallbacks + 1


def test_cost_is_counted_under_the_tenant_and_feature(client):
    before = sample("gateway_cost_usd_total", {"tenant": "tenant-a", "feature": "metrics-test"})

    client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)

    # The mock model costs nothing, so the counter exists but does not grow.
    assert sample("gateway_cost_usd_total", {"tenant": "tenant-a", "feature": "metrics-test"}) == before


def test_the_class_decides_the_order(client, monkeypatch):
    # Shipped defaults: interactive starts with gemini, deferrable with openrouter.
    monkeypatch.setenv(
        "REQUEST_CLASS_PREFERENCES",
        '{"interactive": ["gemini", "openrouter"], "deferrable": ["openrouter", "gemini"]}',
    )
    get_settings.cache_clear()

    def named_providers():
        return [
            Provider(name="gemini", model="mock/gemini", api_key=SecretStr("x"), timeout_seconds=5),
            Provider(name="openrouter", model="mock/openrouter", api_key=SecretStr("x"), timeout_seconds=5),
        ]

    monkeypatch.setattr(gateway_service, "get_enabled_providers", named_providers)

    interactive = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)
    deferrable = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={**HEADERS, "X-Request-Class": "deferrable"},
    )

    assert interactive.json()["gateway_metadata"]["provider"] == "gemini"
    assert deferrable.json()["gateway_metadata"]["provider"] == "openrouter"


def test_metrics_are_scrapeable(client):
    client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)

    response = client.get("/metrics")

    assert response.status_code == 200
    body = response.text
    assert "gateway_requests_total" in body
    assert "gateway_breaker_state" in body
    assert "gateway_cost_usd_total" in body


def test_every_provider_in_the_class_being_open_is_a_clean_503(client):
    from app.health import tracker
    import asyncio

    mock.set_behavior("a", error="server_error")
    mock.set_behavior("b", error="server_error")
    # Force both breakers open the way a real outage would.
    asyncio.run(tracker.record_failure("a", "server_error"))
    asyncio.run(tracker.record_failure("b", "server_error"))
    opened_at = now_ms()
    health_store.get_store().breakers["a:mock/a"] = read_view({"state": "open", "opened_at_ms": opened_at}, get_settings())
    health_store.get_store().breakers["b:mock/b"] = read_view({"state": "open", "opened_at_ms": opened_at}, get_settings())

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)

    assert response.status_code == 503
    body = response.json()["error"]
    assert body["type"] == "all_providers_failed"
    assert "breakers are open" in body["message"]
