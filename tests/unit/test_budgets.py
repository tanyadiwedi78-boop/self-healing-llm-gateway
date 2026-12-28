"""Tenant budgets, and the race a check-then-charge budget cannot survive.

A budget checked before a request and charged after it is two steps, so two
workers can both read a total with room for one request, both send it, and both
charge afterwards. The tenant ends up over budget. The fix is to claim the
request's worst case atomically before it is sent and refund the difference
afterwards, which is what these tests hold.
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.schemas.metadata import RequestMetadata
from app.schemas.requests import ChatRequest
from app.services import cost_service, gateway_service
from app.storage import health_store, spend

TENANT_A_KEY = "sk-test-tenant-a"
TENANT_B_KEY = "sk-test-tenant-b"

# 1 USD per million tokens each way. A request of one prompt token with a cap of
# ten completion tokens reserves 11e-6 and costs 5e-6 when it answers.
PRICES = {"mock/default": {"input_per_million": 1.0, "output_per_million": 1.0}}
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 10}
RESERVATION = 0.000011
# Room for exactly one reservation, not two.
BUDGET = 0.000012


def headers(key):
    return {"Authorization": f"Bearer {key}", "X-Feature": "budget"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps(
            {
                hash_key(TENANT_A_KEY): {"tenant_id": "tenant-a", "budget_usd": BUDGET},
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


def test_the_reservation_is_refunded_down_to_the_real_cost(client):
    test_client, _ = client

    test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))

    spent = asyncio.run(spend.get_store().get_spent("tenant-a"))
    # 1 prompt token + 4 completion tokens at 1 USD per million.
    assert spent == pytest.approx(0.000005)
    assert spent < RESERVATION


def test_the_next_request_over_the_budget_is_refused_without_a_provider_call(client):
    test_client, calls = client
    before = sample("gateway_budget_refusals_total", {"tenant": "tenant-a"})

    test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))
    refused = test_client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers(TENANT_A_KEY))

    assert refused.status_code == 429
    assert refused.json()["error"]["type"] == "budget_exceeded"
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


def test_two_concurrent_requests_cannot_both_pass_a_budget_with_room_for_one(client, monkeypatch):
    # The whole point of the reservation: with room for one request's worst case,
    # exactly one of two simultaneous requests is admitted.
    test_client, calls = client

    monkeypatch.setattr(
        gateway_service,
        "get_enabled_providers",
        lambda: [Provider(name="mock", model="mock/default", api_key=SecretStr("x"), timeout_seconds=5)],
    )

    async def fire(index):
        meta = RequestMetadata(
            tenant_id="tenant-a",
            feature="race",
            request_id=f"race-{index}",
            request_class="interactive",
            deadline_ms=5000,
            budget_usd=BUDGET,
        )
        return await gateway_service.handle_chat(ChatRequest(**CHAT_BODY), meta)

    async def race():
        return await asyncio.gather(fire(1), fire(2), return_exceptions=True)

    results = asyncio.run(race())

    answered = [item for item in results if not isinstance(item, Exception)]
    refused = [item for item in results if isinstance(item, Exception)]

    assert len(answered) == 1
    assert len(refused) == 1
    assert refused[0].error_type == "budget_exceeded"
    assert calls["count"] == 1
