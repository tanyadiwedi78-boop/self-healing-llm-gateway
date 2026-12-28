"""Which failures may open a breaker, and for what.

Two rules under test, and they are different rules:

- A caller's mistake is not a provider's fault. A burst of 400s or content
  filter stops must not open anything, or one client with a bad request shape
  could take a healthy provider out of service for everyone.
- The breaker is keyed by provider and model, not by provider. One model being
  rate limited or retired must not stop traffic to another model on the same
  account.
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.health import tracker
from app.providers import mock
from app.providers.models import Provider
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}


def headers():
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "model-breakers"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "3")
    monkeypatch.setenv("ERROR_RATE_THRESHOLD", "0.5")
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


def state(key):
    return asyncio.run(tracker.state(key))


def snapshot(key):
    return asyncio.run(tracker.snapshot(key))


def test_a_burst_of_bad_requests_does_not_open_the_breaker(client):
    mock.set_behavior("a", error="bad_request")

    for _ in range(5):
        response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())
        assert response.status_code == 400

    assert state("a:mock/a") == "closed"
    # Nothing was recorded against the provider, because nothing was its fault.
    assert snapshot("a:mock/a").samples == 0


def test_a_burst_of_content_filter_stops_does_not_open_the_breaker(client):
    mock.set_behavior("a", error="content_filter")

    for _ in range(5):
        response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())
        assert response.status_code == 400

    assert state("a:mock/a") == "closed"
    assert snapshot("a:mock/a").samples == 0


def test_a_burst_of_server_errors_does_open_the_breaker(client):
    mock.set_behavior("a", error="server_error")

    for _ in range(5):
        client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())

    assert state("a:mock/a") == "open"


def test_a_burst_of_timeouts_does_open_the_breaker(client):
    mock.set_behavior("a", error="timeout")

    for _ in range(5):
        client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())

    assert state("a:mock/a") == "open"


def test_one_model_failing_does_not_open_another_models_breaker(monkeypatch):
    # The same provider name on two models: a retired or rate limited model must
    # not take its sibling out of service.
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "3")
    monkeypatch.setenv("ERROR_RATE_THRESHOLD", "0.5")
    get_settings.cache_clear()
    health_store._store = None

    broken = Provider(name="a", model="model-old", api_key=SecretStr("x"), timeout_seconds=5)
    healthy = Provider(name="a", model="model-new", api_key=SecretStr("x"), timeout_seconds=5)

    async def run():
        for _ in range(5):
            await tracker.record_failure(broken, "server_error")
        await tracker.record_success(healthy, 10.0)

    asyncio.run(run())

    assert state("a:model-old") == "open"
    assert state("a:model-new") == "closed"
    assert snapshot("a:model-new").errors == 0
