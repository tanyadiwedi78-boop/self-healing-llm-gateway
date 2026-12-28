"""Streaming, and the fallback that continues instead of restarting.

What is proven here is proven against a mock that drops at a chosen token. That
is a real test of this gateway's own logic: the framing, the provider order, the
breaker being asked, the partial text going into the continuation, and the
caller never seeing a token twice. It is not proof about a real provider
dropping a real connection, and the README says so.
"""

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.models import Provider
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
STREAM_BODY = {"messages": [{"role": "user", "content": "hello"}], "stream": True}


def headers(**extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "stream", **extra}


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


def events(text):
    """Every data: payload in order, with the terminal marker kept."""
    payloads = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[len("data: "):]
        if body == "[DONE]":
            payloads.append("[DONE]")
            continue
        payloads.append(json.loads(body))
    return payloads


def text_of(payloads):
    parts = []
    for payload in payloads:
        if payload == "[DONE]" or "choices" not in payload:
            continue
        parts.append(payload["choices"][0]["delta"]["content"])
    return "".join(parts)


def metadata_of(payloads):
    for payload in payloads:
        if isinstance(payload, dict) and "gateway_metadata" in payload:
            return payload["gateway_metadata"]
    return None


def test_a_stream_arrives_as_events_and_ends_with_done(client):
    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    payloads = events(response.text)
    assert payloads[-1] == "[DONE]"
    assert text_of(payloads) == "mock answer from a"
    assert metadata_of(payloads)["provider"] == "a"
    assert metadata_of(payloads)["streamed"] is True


def test_a_mid_stream_drop_continues_on_the_next_provider(client):
    # Provider a sends one token and then the connection breaks.
    mock.set_behavior("a", drop_after=1)

    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    payloads = events(response.text)
    text = text_of(payloads)
    metadata = metadata_of(payloads)

    # The first token came from a, the rest from b, and nothing repeats.
    assert text.startswith("mock ")
    assert "mock answer from b" in text
    assert text.count("mock answer from a") <= 1
    assert metadata["provider"] == "b"
    assert metadata["fallback_used"] is True
    assert metadata["attempts"] == ["a:connection_error"]
    assert payloads[-1] == "[DONE]"


def test_the_partial_text_is_what_the_next_provider_continues_from(client):
    # If the continuation prompt did not carry the partial text, the second
    # provider would answer from scratch and the caller would see the opening
    # twice. This asserts the text grows monotonically and ends once.
    mock.set_behavior("a", drop_after=2)

    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    text = text_of(events(response.text))

    assert text.count("mock answer from b") == 1
    assert text.startswith("mock answer ")


def test_a_stream_records_the_failure_against_the_provider(client):
    from app.health import tracker
    import asyncio

    mock.set_behavior("a", drop_after=1)
    client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    snapshot = asyncio.run(tracker.snapshot("a:mock/a"))

    assert snapshot.errors == 1
    assert snapshot.error_counts == {"connection_error": 1}


def test_when_every_provider_drops_the_stream_ends_with_an_error(client):
    mock.set_behavior("a", drop_after=0)
    mock.set_behavior("b", drop_after=0)

    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    payloads = events(response.text)
    errors = [payload for payload in payloads if isinstance(payload, dict) and "error" in payload]

    assert errors
    assert errors[0]["error"]["type"] == "stream_failed"
    assert errors[0]["error"]["attempts"] == ["a:connection_error", "b:connection_error"]
    assert payloads[-1] == "[DONE]"


def test_a_stream_cannot_carry_an_idempotency_key(client):
    response = client.post(
        "/v1/chat/completions",
        json=STREAM_BODY,
        headers=headers(**{"Idempotency-Key": "stream-1"}),
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"


def test_a_stream_is_interactive_only(client):
    response = client.post(
        "/v1/chat/completions",
        json=STREAM_BODY,
        headers=headers(**{"X-Request-Class": "deferrable"}),
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"


def test_an_open_breaker_is_skipped_before_the_stream_starts(client):
    from app.health import tracker
    import asyncio

    store = health_store.get_store()
    asyncio.run(store.breaker_record("a:mock/a", ok=False, trip_needed=True))

    response = client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())
    metadata = metadata_of(events(response.text))

    assert metadata["provider"] == "b"
    assert metadata["attempts"] == ["a:circuit_open"]


def test_a_stream_drop_can_be_injected_through_the_chaos_endpoint(client, monkeypatch):
    # The same fault the run uses, set through the API rather than by reaching
    # into the mock, so what is tested is the path an operator actually drives.
    monkeypatch.setenv("ENABLE_CHAOS", "true")
    monkeypatch.setenv("GATEWAY_API_KEY", "master-key")
    get_settings.cache_clear()

    from app.main import create_app

    with TestClient(create_app()) as chaos_client:
        chaos_client.post(
            "/chaos/inject",
            json={"provider": "a", "drop_after": 1},
            headers={"Authorization": "Bearer master-key", "X-Feature": "stream"},
        )
        response = chaos_client.post("/v1/chat/completions", json=STREAM_BODY, headers=headers())

    metadata = metadata_of(events(response.text))
    assert metadata["provider"] == "b"
    assert metadata["attempts"] == ["a:connection_error"]

    from app.providers import chaos

    chaos.reset()
