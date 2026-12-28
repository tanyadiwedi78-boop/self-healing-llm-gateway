"""Many users at once.

One hundred and fifty requests in flight together, one provider failing every
time, and the counters have to add up exactly. This is the test the README
points at for the concurrent case: without it, "it handles load" is a claim.
"""

import asyncio
import json

import httpx
import pytest
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}
HEADERS = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "load"}
REQUESTS = 150


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def app(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(
        json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a", "tier": "standard"}})
    )

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    # Keep the breaker out of this test: it is about concurrency, not tripping.
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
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

    created = create_app()
    yield created

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None


def test_concurrent_requests_all_answer_and_the_counters_add_up(app, monkeypatch):
    from app.storage.memory_store import MemoryHealthStore

    health_store._store = MemoryHealthStore()

    calls = {"a": 0, "b": 0}
    real_call = mock.call_mock

    async def counting_call(provider, request, timeout_seconds=None):
        calls[provider.name] = calls.get(provider.name, 0) + 1
        return await real_call(provider, request, timeout_seconds)

    monkeypatch.setattr(mock, "call_mock", counting_call)

    mock.set_behavior("a", error="server_error")

    before_a = sample("gateway_requests_total", {"provider": "a", "request_class": "interactive", "status": "error"})
    before_b = sample("gateway_requests_total", {"provider": "b", "request_class": "interactive", "status": "ok"})
    before_latency = sample("gateway_latency_ms_count", {"provider": "b", "request_class": "interactive"})

    async def one_request(client):
        return await client.post("/v1/chat/completions", json=CHAT_BODY, headers=HEADERS)

    async def fire():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway") as client:
            return await asyncio.gather(*[one_request(client) for _ in range(REQUESTS)])

    responses = asyncio.run(fire())

    assert len(responses) == REQUESTS
    assert all(response.status_code == 200 for response in responses)
    assert all(response.json()["gateway_metadata"]["provider"] == "b" for response in responses)

    # One call each per request: no double counting, no lost requests.
    assert calls == {"a": REQUESTS, "b": REQUESTS}

    after_a = sample("gateway_requests_total", {"provider": "a", "request_class": "interactive", "status": "error"})
    after_b = sample("gateway_requests_total", {"provider": "b", "request_class": "interactive", "status": "ok"})
    after_latency = sample("gateway_latency_ms_count", {"provider": "b", "request_class": "interactive"})

    assert after_a - before_a == REQUESTS
    assert after_b - before_b == REQUESTS
    assert after_latency - before_latency == REQUESTS
