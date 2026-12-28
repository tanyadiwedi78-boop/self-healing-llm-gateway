"""Agent traffic: tool calls pass through, and a break restarts the call.

The claim under test is narrow and worth stating exactly: a tool call that is
interrupted mid-stream never reaches the caller in pieces, so it can never reach
the caller merged with a second provider's fragments. Prose keeps the opposite
behaviour, because continuing prose is correct and continuing half a JSON object
is not.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.providers.litellm_client import call_provider
from app.providers.models import Provider
from app.schemas.requests import ChatRequest
from app.services import gateway_service
from app.storage import health_store

API_KEY = "sk-test-tenant-a"

WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "days": {"type": "integer"},
            },
            "required": ["city"],
        },
    },
}

TOOL_BODY = {
    "messages": [{"role": "user", "content": "What is the weather in Lucknow?"}],
    "tools": [WEATHER_TOOL],
    "tool_choice": "auto",
}

TOOL_STREAM_BODY = {**TOOL_BODY, "stream": True}
PROSE_STREAM_BODY = {"messages": [{"role": "user", "content": "hello"}], "stream": True}


def headers(**extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": "tools", **extra}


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


def tool_calls_of(payloads):
    """Every tool call the caller was given, in order."""
    calls = []
    for payload in payloads:
        if payload == "[DONE]" or "choices" not in payload:
            continue
        delta = payload["choices"][0].get("delta") or {}
        calls.extend(delta.get("tool_calls") or [])
    return calls


def metadata_of(payloads):
    for payload in payloads:
        if isinstance(payload, dict) and "gateway_metadata" in payload:
            return payload["gateway_metadata"]
    return None


def text_of(payloads):
    parts = []
    for payload in payloads:
        if payload == "[DONE]" or "choices" not in payload:
            continue
        content = (payload["choices"][0].get("delta") or {}).get("content")
        if content:
            parts.append(content)
    return "".join(parts)


def test_a_tool_call_passes_through_and_comes_back_complete(client):
    response = client.post("/v1/chat/completions", json=TOOL_BODY, headers=headers())

    assert response.status_code == 200
    body = response.json()
    message = body["choices"][0]["message"]
    call = message["tool_calls"][0]

    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert call["type"] == "function"
    assert call["function"]["name"] == "get_weather"
    # The arguments are the provider's JSON string, untouched and parseable.
    assert json.loads(call["function"]["arguments"]) == {"city": "Lucknow", "days": 1}
    assert body["gateway_metadata"]["provider"] == "a"


def test_a_tool_result_round_trip_reaches_the_provider(tmp_path, monkeypatch):
    # The second turn of an agent loop: the assistant's call, then the tool's
    # result addressed by tool_call_id. Both have to survive the trip.
    captured = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="It is 24 degrees.", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=SimpleNamespace(prompt_tokens=31, completion_tokens=7),
        )

    monkeypatch.setattr("app.providers.litellm_client.litellm.acompletion", fake_acompletion)

    request = ChatRequest(
        messages=[
            {"role": "user", "content": "What is the weather in Lucknow?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city": "Lucknow"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"temp_c": 24}'},
        ],
        tools=[WEATHER_TOOL],
        tool_choice="auto",
    )
    provider = Provider(name="a", model="mock/a", api_key=SecretStr("x"), timeout_seconds=5)

    result = asyncio.run(call_provider(provider, request, 64, 5))

    assert captured["tools"][0]["function"]["name"] == "get_weather"
    assert captured["tool_choice"] == "auto"
    roles = [message["role"] for message in captured["messages"]]
    assert roles == ["user", "assistant", "tool"]
    assert captured["messages"][1]["tool_calls"][0]["id"] == "call_1"
    assert captured["messages"][2]["tool_call_id"] == "call_1"
    assert result.content == "It is 24 degrees."


def test_a_break_during_a_tool_call_stream_restarts_on_the_next_provider(client):
    # Provider a sends the name and part of the arguments, then the stream dies.
    mock.set_behavior("a", drop_after=2)

    response = client.post("/v1/chat/completions", json=TOOL_STREAM_BODY, headers=headers())
    payloads = events(response.text)
    calls = tool_calls_of(payloads)
    metadata = metadata_of(payloads)

    # One call, complete, from the provider that finished it.
    assert len(calls) == 1
    assert calls[0]["id"] == "call_b_1"
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Lucknow", "days": 1}

    assert metadata["provider"] == "b"
    assert metadata["attempts"] == ["a:connection_error"]
    assert metadata["tool_call_restarts"] == 1
    assert metadata["fallback_used"] is True
    assert payloads[-1] == "[DONE]"


def test_no_part_of_the_broken_call_reaches_the_caller(client):
    # This is the whole point: the fragments a wrote are thrown away, not glued
    # to b's. If they were forwarded, the caller would see two calls, or one
    # call whose arguments are a's half plus b's whole, which is invalid JSON.
    mock.set_behavior("a", drop_after=2)

    response = client.post("/v1/chat/completions", json=TOOL_STREAM_BODY, headers=headers())
    calls = tool_calls_of(events(response.text))

    assert len(calls) == 1
    arguments = calls[0]["function"]["arguments"]
    assert json.loads(arguments) == {"city": "Lucknow", "days": 1}
    # A stitched call would carry the opening brace twice.
    assert arguments.count("{") == 1


def test_a_prose_stream_still_continues_instead_of_restarting(client):
    # The other half of the rule: without tools, the old behaviour is kept.
    mock.set_behavior("a", drop_after=2)

    response = client.post("/v1/chat/completions", json=PROSE_STREAM_BODY, headers=headers())
    payloads = events(response.text)
    text = text_of(payloads)
    metadata = metadata_of(payloads)

    assert text.startswith("mock answer ")
    assert text.count("mock answer from b") == 1
    assert metadata["provider"] == "b"
    assert metadata["attempts"] == ["a:connection_error"]
    assert "tool_call_restarts" not in metadata


def test_a_provider_that_sends_broken_json_is_not_believed(client):
    # The provider finished its stream but the arguments do not parse. Handing
    # that to a caller that will try to run it is worse than asking the next
    # provider, so it is a provider failure.
    mock.set_behavior("a", bad_tool_json=True)

    response = client.post("/v1/chat/completions", json=TOOL_STREAM_BODY, headers=headers())
    calls = tool_calls_of(events(response.text))
    metadata = metadata_of(events(response.text))

    assert len(calls) == 1
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "Lucknow", "days": 1}
    assert metadata["attempts"] == ["a:invalid_tool_json"]
    assert metadata["provider"] == "b"


def test_every_provider_breaking_ends_with_an_error_and_no_call(client):
    mock.set_behavior("a", drop_after=1)
    mock.set_behavior("b", drop_after=1)

    response = client.post("/v1/chat/completions", json=TOOL_STREAM_BODY, headers=headers())
    payloads = events(response.text)

    assert tool_calls_of(payloads) == []
    errors = [payload for payload in payloads if isinstance(payload, dict) and "error" in payload]
    assert errors[0]["error"]["type"] == "stream_failed"
    assert errors[0]["error"]["attempts"] == ["a:connection_error", "b:connection_error"]
    assert payloads[-1] == "[DONE]"


def test_a_tool_call_is_never_streamed_as_a_continuation(client):
    # A restart sends the original request. If the gateway appended a
    # continuation prompt, the second provider would be asked to extend half a
    # call, which is the bug this branch exists to prevent.
    sent = []
    real_stream = mock.stream_mock

    async def capturing_stream(provider, request, timeout_seconds=None):
        sent.append([message.content for message in request.messages])
        async for delta in real_stream(provider, request, timeout_seconds):
            yield delta

    mock.set_behavior("a", drop_after=2)
    mock.stream_mock = capturing_stream
    try:
        client.post("/v1/chat/completions", json=TOOL_STREAM_BODY, headers=headers())
    finally:
        mock.stream_mock = real_stream

    assert sent[0] == ["What is the weather in Lucknow?"]
    assert sent[1] == ["What is the weather in Lucknow?"]
