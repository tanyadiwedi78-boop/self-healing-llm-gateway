"""Where a streamed answer's token counts come from, and why it has to say.

Providers do not report usage mid-stream, so an early version estimated the cost
of a stream from the length of the text and reported it as if it were the same
number a bill would show. Now the final chunk's usage block is read when the
provider sends one, an estimate is used only when it does not, and every answer
says which of the two it used.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.litellm_client import stream_provider
from app.providers.models import Provider
from app.schemas.requests import ChatRequest
from app.services import cost_service, gateway_service
from app.storage import health_store, spend

API_KEY = "sk-test-tenant-a"
MESSAGE = "hello there agent"   # 17 characters: the estimate says 4 tokens, the mock provider says 5
STREAM_BODY = {"messages": [{"role": "user", "content": MESSAGE}], "stream": True}
PRICES = {"mock/a": {"input_per_million": 1.0, "output_per_million": 2.0}}
WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}


def headers(**extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "usage", **extra}


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["a", "b"], "deferrable": ["a", "b"]}')
    get_settings.cache_clear()
    health_store._store = None
    spend._store = None
    monkeypatch.setattr(cost_service, "load_prices", lambda: PRICES)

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
    spend._store = None


def events(text):
    payloads = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[len("data: "):]
        payloads.append("[DONE]" if body == "[DONE]" else json.loads(body))
    return payloads


def metadata_of(payloads):
    for payload in payloads:
        if isinstance(payload, dict) and "gateway_metadata" in payload:
            return payload["gateway_metadata"]
    return None


def sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_a_reported_usage_block_is_used_as_it_arrives(client):
    mock.set_behavior("a", report_usage=True)

    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    metadata = metadata_of(events(response.text))

    # The mock provider counts 17 characters as 5 prompt tokens, not the 4 an
    # estimate would produce, so the number proves which path was taken.
    assert metadata["usage_source"] == "provider"
    assert metadata["prompt_tokens"] == 5
    assert metadata["completion_tokens"] == 4
    assert metadata["usage_is_estimated"] is False
    assert metadata["cost_usd"] == pytest.approx((5 * 1.0 + 4 * 2.0) / 1_000_000)


def test_without_a_usage_block_the_answer_says_it_estimated(client):
    # No report_usage: this provider sends no usage block, like one that does
    # not support it.
    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    metadata = metadata_of(events(response.text))

    assert metadata["usage_source"] == "estimated"
    assert metadata["prompt_tokens"] == 4        # 17 characters / 4
    assert metadata["usage_is_estimated"] is True
    assert metadata["cost_usd"] == pytest.approx((4 * 1.0 + 4 * 2.0) / 1_000_000)


def test_the_two_sources_are_counted_separately_in_metrics(client):
    before_provider = sample("gateway_stream_usage_total", {"source": "provider"})
    before_estimated = sample("gateway_stream_usage_total", {"source": "estimated"})
    tokens_before = sample("gateway_stream_tokens_total", {"source": "provider", "kind": "prompt"})

    mock.set_behavior("a", report_usage=True)
    client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    mock.reset_behaviors()
    client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    assert sample("gateway_stream_usage_total", {"source": "provider"}) == before_provider + 1
    assert sample("gateway_stream_usage_total", {"source": "estimated"}) == before_estimated + 1
    assert sample("gateway_stream_tokens_total", {"source": "provider", "kind": "prompt"}) == tokens_before + 5


def test_a_streamed_request_is_charged_to_the_tenant(client):
    mock.set_behavior("a", report_usage=True)

    before = asyncio.run(spend.get_store().get_spent("tenant-a"))
    client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    after = asyncio.run(spend.get_store().get_spent("tenant-a"))

    assert after > before
    assert after - before == pytest.approx((5 * 1.0 + 4 * 2.0) / 1_000_000)


def test_a_tool_call_stream_reports_where_its_numbers_came_from(client):
    mock.set_behavior("a", report_usage=True)

    response = client.post(
        "/v1/chat/completions",
        json={**STREAM_BODY, "tools": [WEATHER_TOOL]},
        headers=headers(),
    )
    metadata = metadata_of(events(response.text))

    assert metadata["tool_calls"] == 1
    assert metadata["usage_source"] == "provider"
    assert metadata["prompt_tokens"] == 5


def test_the_provider_is_asked_for_usage_and_the_block_is_parsed(monkeypatch):
    captured = {}

    async def fake_stream(**kwargs):
        captured.update(kwargs)

        async def parts():
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="hi", tool_calls=None), finish_reason=None)],
                usage=None,
            )
            # The final chunk carries usage and no choices, which is the shape
            # OpenAI-compatible providers use when include_usage is on.
            yield SimpleNamespace(
                choices=[],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
            )

        return parts()

    monkeypatch.setattr("app.providers.litellm_client.litellm.acompletion", fake_stream)

    provider = Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5)
    request = ChatRequest(messages=[{"role": "user", "content": "hi"}])

    async def drain():
        deltas = []
        async for delta in stream_provider(provider, request, 16, 5):
            deltas.append(delta)
        return deltas

    deltas = asyncio.run(drain())

    assert captured["stream_options"] == {"include_usage": True}
    assert deltas[0].content == "hi"
    assert deltas[-1].usage == {"prompt_tokens": 12, "completion_tokens": 3}


def test_usage_can_be_switched_off_for_a_provider_that_rejects_it(monkeypatch):
    captured = {}

    async def fake_stream(**kwargs):
        captured.update(kwargs)

        async def parts():
            if False:
                yield None

        return parts()

    monkeypatch.setenv("STREAM_INCLUDE_USAGE", "false")
    get_settings.cache_clear()
    monkeypatch.setattr("app.providers.litellm_client.litellm.acompletion", fake_stream)

    provider = Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5)
    request = ChatRequest(messages=[{"role": "user", "content": "hi"}])

    asyncio.run(drain_empty(provider, request))

    assert "stream_options" not in captured


async def drain_empty(provider, request):
    async for _ in stream_provider(provider, request, 16, 5):
        pass
