"""The app has to actually run.

Every other test builds its own FastAPI instance and includes one router, so
without this file nothing would notice if app/main.py were empty or if the
error handler were missing. These tests go through the real app object.
"""

import json

import pytest
from fastapi.testclient import TestClient

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import registry

API_KEY = "sk-test-tenant-a"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}
HEADERS = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "test"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a", "tier": "standard"}})
    )

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["mock"], "deferrable": ["mock"]}')
    get_settings.cache_clear()
    registry.get_providers.cache_clear()

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client

    get_settings.cache_clear()
    registry.get_providers.cache_clear()


def test_health_is_up(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_reports_the_mock_provider(client):
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["enabled_providers"] == 1


def test_chat_answers_end_to_end(client):
    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "mock answer from mock"
    assert body["gateway_metadata"]["provider"] == "mock"
    assert response.headers["X-Gateway-Provider"] == "mock"
    assert response.headers["X-Request-Id"]


def test_cost_and_latency_are_reported(client):
    body = client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS).json()
    metadata = body["gateway_metadata"]
    assert metadata["cost_usd"] >= 0
    assert metadata["latency_ms"] >= 0
    assert metadata["fallback_used"] is False
    assert metadata["attempts"] == []


def test_missing_key_is_401_in_the_gateway_error_shape(client):
    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers={"X-Feature": "test"})
    assert response.status_code == 401
    assert response.json()["error"]["type"] == "unauthorized"
    assert response.json()["error"]["retryable"] is False


def test_missing_feature_is_400(client):
    response = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "missing_metadata"


def test_a_short_deadline_returns_504_with_the_attempts(client):
    from app.providers import mock

    # A provider that answers slower than the deadline allows.
    mock.set_behavior("mock", latency_ms=5000)
    try:
        response = client.post(
            "/v1/chat/completions",
            json=CHAT_BODY,
            headers={**HEADERS, "X-Deadline-Ms": "200"},
        )
    finally:
        mock.reset_behaviors()

    assert response.status_code == 504
    body = response.json()["error"]
    assert body["type"] == "deadline_exceeded"
    assert body["attempts"] == ["mock:deadline"]
    assert body["retryable"] is False


def test_an_unreadable_deadline_is_rejected(client):
    response = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={**HEADERS, "X-Deadline-Ms": "soon"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_metadata"


def test_a_deadline_below_the_minimum_is_rejected(client):
    response = client.post(
        "/v1/chat/completions",
        json=CHAT_BODY,
        headers={**HEADERS, "X-Deadline-Ms": "10"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_metadata"


def test_root_lists_the_service(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["enabled_providers"] == 1
