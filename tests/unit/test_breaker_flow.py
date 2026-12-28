"""The breaker through the real app: trip, move traffic, recover.

This is the sentence the whole project is built to say: a provider breaks, the
gateway stops sending it traffic without failing the request, and when the
provider comes back the gateway notices on its own.
"""

import json
import time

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
HEADERS = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "breaker-flow"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a", "tier": "standard"}})
    )

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    # Three samples are enough to judge, and a one second cooldown keeps the
    # test fast without pretending the cooldown does not exist.
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "3")
    monkeypatch.setenv("ERROR_RATE_THRESHOLD", "0.5")
    monkeypatch.setenv("CIRCUIT_RECOVERY_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("CIRCUIT_HALF_OPEN_MAX_CALLS", "1")
    monkeypatch.setenv("CIRCUIT_HALF_OPEN_SUCCESSES", "2")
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


def ask(client):
    return client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)


def test_the_breaker_opens_moves_traffic_and_recovers(client):
    mock.set_behavior("a", error="server_error")

    # Three failures fill the window, and the third one trips the breaker.
    for _ in range(3):
        response = ask(client)
        assert response.status_code == 200
        assert response.json()["gateway_metadata"]["provider"] == "b"

    assert response.json()["gateway_metadata"]["attempts"] == ["a:server_error"]
    assert tracker_state(client, "a") == "open"

    # While open, a is not called at all: the request goes straight to b.
    response = ask(client)
    assert response.status_code == 200
    assert response.json()["gateway_metadata"]["provider"] == "b"
    assert response.json()["gateway_metadata"]["attempts"] == ["a:circuit_open"]

    # The provider recovers. After the cooldown it gets one probe.
    mock.reset_behaviors()
    time.sleep(1.1)

    first_probe = ask(client)
    assert first_probe.json()["gateway_metadata"]["provider"] == "a"
    assert tracker_state(client, "a") == "half_open"

    # A second good probe in a row closes it.
    second_probe = ask(client)
    assert second_probe.json()["gateway_metadata"]["provider"] == "a"
    assert tracker_state(client, "a") == "closed"

    # And it is back in the rotation for real.
    after = ask(client)
    assert after.json()["gateway_metadata"]["attempts"] == []


def tracker_state(client, provider):
    # State is keyed by provider and model, so a bad model cannot take a good
    # one on the same account down with it.
    import asyncio

    return asyncio.run(tracker.state(f"{provider}:mock/{provider}"))


def test_a_provider_that_is_down_does_not_fail_the_request(client):
    mock.set_behavior("a", error="timeout")

    for _ in range(5):
        response = ask(client)
        assert response.status_code == 200
        assert response.json()["gateway_metadata"]["provider"] == "b"


def test_ready_reports_the_store_and_the_open_breaker_count(client):
    mock.set_behavior("a", error="server_error")
    for _ in range(3):
        ask(client)

    body = client.get("/health/ready").json()

    assert body["status"] == "ready"
    assert body["store"] == "memory"
    assert body["open_breakers"] == 1
    # Provider names must not leak from an unauthenticated endpoint, so the
    # body carries counts only, never the per provider state map.
    assert set(body) == {"status", "enabled_providers", "store", "open_breakers"}
