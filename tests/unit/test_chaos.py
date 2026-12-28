"""The chaos endpoint, through the real app.

A fault injected here has to reach the request path, otherwise the endpoint is
decoration. These tests break a provider through the API and check that the
gateway reacts the way the failure tests say it should.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import chaos, mock
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
ADMIN_KEY = "master-key-for-tests"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}


def tenant_headers():
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "chaos"}


def admin_headers():
    return {"Authorization": f"Bearer {ADMIN_KEY}", "X-Feature": "chaos"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("GATEWAY_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("ENABLE_CHAOS", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["mock"], "deferrable": ["mock"]}')
    get_settings.cache_clear()
    health_store._store = None

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client

    chaos.reset()
    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None


def test_an_injected_failure_reaches_the_request_path(client):
    injected = client.post(
        "/chaos/inject",
        json={"provider": "mock", "error": "server_error"},
        headers=admin_headers(),
    )
    assert injected.status_code == 200

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=tenant_headers())

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "all_providers_failed"


def test_an_injected_latency_is_bounded_by_the_deadline(client):
    client.post(
        "/chaos/inject",
        json={"provider": "mock", "latency_ms": 5000},
        headers=admin_headers(),
    )

    response = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={**tenant_headers(), "X-Deadline-Ms": "300"},
    )

    assert response.status_code == 504
    assert response.json()["error"]["type"] == "deadline_exceeded"


def test_reset_puts_the_provider_back(client):
    client.post("/chaos/inject", json={"provider": "mock", "error": "server_error"}, headers=admin_headers())
    client.post("/chaos/reset", headers=admin_headers())

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=tenant_headers())

    assert response.status_code == 200


def test_a_tenant_key_cannot_inject_chaos(client):
    response = client.post(
        "/chaos/inject",
        json={"provider": "mock", "error": "server_error"},
        headers=tenant_headers(),
    )

    assert response.status_code == 403
    assert response.json()["error"]["type"] == "forbidden"


def test_chaos_is_hidden_when_it_is_disabled(client, monkeypatch):
    monkeypatch.setenv("ENABLE_CHAOS", "false")
    get_settings.cache_clear()

    from app.main import create_app

    with TestClient(create_app()) as disabled:
        response = disabled.post(
            "/chaos/inject",
            json={"provider": "mock", "error": "server_error"},
            headers=admin_headers(),
        )

    assert response.status_code == 404


def test_an_unknown_error_name_is_refused(client):
    response = client.post(
        "/chaos/inject",
        json={"provider": "mock", "error": "meteor_strike"},
        headers=admin_headers(),
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"
