"""Idempotency keys, through the real app.

The promise is narrow and testable: one key, one provider call, one stored
answer. A second request with the same key never reaches a provider, and a
different body on the same key is refused instead of replaying an answer to a
different question.
"""

import json

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.services import gateway_service
from app.storage import health_store, idempotency

TENANT_A_KEY = "sk-test-tenant-a"
TENANT_B_KEY = "sk-test-tenant-b"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}
OTHER_BODY = {"messages": [{"role": "user", "content": "something else"}]}


def headers(key=TENANT_A_KEY, idem="key-1"):
    return {"Authorization": f"Bearer {key}", "X-Feature": "idem", "Idempotency-Key": idem}


@pytest.fixture
def app_client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps(
            {
                hash_key(TENANT_A_KEY): {"tenant_id": "tenant-a", "tier": "standard"},
                hash_key(TENANT_B_KEY): {"tenant_id": "tenant-b", "tier": "standard"},
            }
        )
    )

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["mock"], "deferrable": ["mock"]}')
    get_settings.cache_clear()
    health_store._store = None
    idempotency._store = None

    calls = {"count": 0}
    real_call = mock.call_mock

    async def counting_call(provider, request, timeout_seconds=None):
        calls["count"] += 1
        return await real_call(provider, request, timeout_seconds)

    monkeypatch.setattr(mock, "call_mock", counting_call)

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client, calls

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None
    idempotency._store = None


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_the_same_key_twice_makes_one_provider_call(app_client):
    client, calls = app_client
    before_replays = sample("gateway_idempotent_replays_total", {})

    first = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())
    second = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())

    assert first.status_code == 200
    assert second.status_code == 200
    assert calls["count"] == 1
    assert second.json() == first.json()
    assert second.headers["X-Idempotency-Replay"] == "true"
    assert sample("gateway_idempotent_replays_total", {}) == before_replays + 1


def test_a_different_body_on_the_same_key_is_refused(app_client):
    client, calls = app_client

    client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers())
    second = client.post("/v1/chat/completions", json=OTHER_BODY, headers=headers())

    assert second.status_code == 422
    assert second.json()["error"]["type"] == "idempotency_key_reused"
    assert calls["count"] == 1


def test_a_duplicate_while_the_first_is_in_flight_gets_409(app_client):
    client, calls = app_client
    store = idempotency.get_store()

    # Claim the key the way an unfinished request would.
    import asyncio

    claim = asyncio.run(store.claim("tenant-a", "key-busy", idempotency.fingerprint(
        __import__("app.schemas.requests", fromlist=["ChatRequest"]).ChatRequest(**CHAT_BODY)
    )))
    assert claim.state == "claimed"

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(idem="key-busy"))

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "idempotency_in_flight"
    assert calls["count"] == 0


def test_two_tenants_can_use_the_same_key(app_client):
    client, calls = app_client

    first = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY, "shared"))
    second = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_B_KEY, "shared"))

    assert first.status_code == 200
    assert second.status_code == 200
    assert calls["count"] == 2


def test_a_failed_request_frees_the_key(app_client):
    client, calls = app_client
    mock.set_behavior("mock", error="server_error")

    failed = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(idem="retry-me"))
    assert failed.status_code == 503

    # The same key is free again, so a real retry is allowed to run.
    mock.reset_behaviors()
    retried = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(idem="retry-me"))

    assert retried.status_code == 200
    assert calls["count"] == 2


def test_without_a_key_nothing_is_stored(app_client):
    client, calls = app_client
    plain = {"Authorization": f"Bearer {TENANT_A_KEY}", "X-Feature": "idem"}

    client.post("/v1/chat/completions", json=CHAT_BODY, headers=plain)
    client.post("/v1/chat/completions", json=CHAT_BODY, headers=plain)

    assert calls["count"] == 2
