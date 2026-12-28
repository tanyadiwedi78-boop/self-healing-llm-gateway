"""Tenant budgets.

The rule is simple and the test has to prove all of it: a tenant is refused
before anything is spent, the refusal costs no provider call, and one tenant
running out of budget does not touch another.
"""

import json

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.services import cost_service, gateway_service
from app.storage import health_store, spend

TENANT_A_KEY = "sk-test-tenant-a"
TENANT_B_KEY = "sk-test-tenant-b"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}

# One request costs 1 prompt token plus 4 completion tokens, at 1 USD per
# million each, so about five millionths of a dollar. The budget below is small
# enough that the first request fits and the second does not.
PRICES = {"mock/default": {"input_per_million": 1.0, "output_per_million": 1.0}}
TINY_BUDGET = 0.000002


def headers(key):
    return {"Authorization": f"Bearer {key}", "X-Feature": "budget"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps(
            {
                hash_key(TENANT_A_KEY): {"tenant_id": "tenant-a", "budget_usd": TINY_BUDGET},
                hash_key(TENANT_B_KEY): {"tenant_id": "tenant-b"},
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
    spend._store = None
    monkeypatch.setattr(cost_service, "load_prices", lambda: PRICES)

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
    spend._store = None


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_a_request_inside_the_budget_is_served(client):
    test_client, calls = client

    response = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))

    assert response.status_code == 200
    assert calls["count"] == 1


def test_the_spend_is_recorded_after_the_answer(client):
    test_client, _ = client

    test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))

    spent = __import__("asyncio").run(spend.get_store().get_spent("tenant-a"))
    assert spent > 0


def test_the_next_request_over_the_budget_is_refused_without_a_provider_call(client):
    test_client, calls = client
    before = sample("gateway_budget_refusals_total", {"tenant": "tenant-a"})

    test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))
    refused = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))

    assert refused.status_code == 429
    assert refused.json()["error"]["type"] == "budget_exceeded"
    # The first request was the only one that reached a provider.
    assert calls["count"] == 1
    assert sample("gateway_budget_refusals_total", {"tenant": "tenant-a"}) == before + 1


def test_one_tenant_over_budget_does_not_touch_another(client):
    test_client, _ = client

    test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))
    refused = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))
    other = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_B_KEY))

    assert refused.status_code == 429
    assert other.status_code == 200


def test_a_tenant_without_a_budget_is_never_refused(client):
    test_client, _ = client

    for _ in range(5):
        response = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_B_KEY))
        assert response.status_code == 200
