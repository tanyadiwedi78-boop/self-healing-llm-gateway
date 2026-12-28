"""One slow provider must not use up the time another provider could answer in.

The budget for a request is split across the providers that are still
candidates, so the provider behind a slow one always keeps a slice. Without
that split a provider that hangs until its own timeout leaves nothing, and the
gateway answers 504 while a healthy provider sits unused.
"""

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.resilience.retry import attempt_timeout, deadline_from
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
BODY = {"messages": [{"role": "user", "content": "hello"}]}


def headers(**extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "deadline", **extra}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["slow", "fast"], "deferrable": ["slow", "fast"]}')
    get_settings.cache_clear()
    health_store._store = None

    def two_providers():
        return [
            Provider(name="slow", model="mock/slow", api_key=SecretStr("x"), timeout_seconds=5),
            Provider(name="fast", model="mock/fast", api_key=SecretStr("x"), timeout_seconds=5),
        ]

    monkeypatch.setattr(gateway_service, "get_enabled_providers", two_providers)

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None


def test_a_slow_provider_cannot_starve_the_one_behind_it(client):
    # slow would answer in ten seconds and is only ever allowed its share, so it
    # times out; fast must then still have enough of the deadline to answer.
    mock.set_behavior("slow", latency_ms=10_000)

    response = client.post("/v1/chat/completions", json=BODY, headers=headers(**{"X-Deadline-Ms": "4000"}))

    assert response.status_code == 200
    body = response.json()
    assert body["gateway_metadata"]["provider"] == "fast"
    assert body["gateway_metadata"]["attempts"] == ["slow:timeout"]
    assert body["choices"][0]["message"]["content"] == "mock answer from fast"


def test_the_share_is_what_is_left_divided_by_the_candidates():
    provider = Provider(name="slow", model="mock/slow", api_key=SecretStr("x"), timeout_seconds=30)
    deadline_at = deadline_from(8000)

    # Two candidates left: half of the eight seconds, not all of it.
    two_left = attempt_timeout(provider, deadline_at, candidates_left=2)
    assert 3.5 < two_left <= 4.0

    # The last candidate may use everything that is left.
    last_one = attempt_timeout(provider, deadline_at, candidates_left=1)
    assert last_one > two_left


def test_the_providers_own_timeout_still_wins_when_it_is_shorter():
    provider = Provider(name="quick", model="mock/quick", api_key=SecretStr("x"), timeout_seconds=1)
    deadline_at = deadline_from(20_000)

    assert attempt_timeout(provider, deadline_at, candidates_left=2) == 1
