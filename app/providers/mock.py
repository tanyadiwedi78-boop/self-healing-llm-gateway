import asyncio
import json
import random
import time

from app.core import exceptions as errors
from app.providers.models import CONTINUE_PROMPT, CallResult, StreamDelta

ERROR_TYPES = {
    "rate_limit": errors.RateLimitError,
    "timeout": errors.ProviderTimeoutError,
    "server_error": errors.ProviderServerError,
    "connection_error": errors.ProviderConnectionError,
    "provider_auth": errors.ProviderAuthError,
    "model_not_found": errors.ProviderModelNotFoundError,
    "quota_exceeded": errors.ProviderQuotaError,
    "bad_request": errors.BadRequestError,
    "content_filter": errors.ContentFilterError,
}

behaviors = {}   # provider name -> how it behaves now


def set_behavior(
    name,
    latency_ms=0,
    error=None,
    fail_rate=1.0,
    drop_after=None,
    tool_call=None,
    bad_tool_json=False,
    report_usage=False,
    jitter_ms=0,
):
    if error is not None and error not in ERROR_TYPES:
        raise ValueError(f"Unknown error name: {error}")
    behaviors[name] = {
        "latency_ms": latency_ms,
        "error": error,
        "fail_rate": fail_rate,
        # Streaming only: break the stream after this many deltas.
        "drop_after": drop_after,
        # Whether a request that carries tools gets a tool call back.
        "tool_call": tool_call,
        # Send an argument string that is not valid JSON, to test the gateway
        # refusing to hand a broken call to the caller.
        "bad_tool_json": bad_tool_json,
        # Report token counts on the final stream chunk, like a real provider.
        "report_usage": report_usage,
        # Extra latency drawn uniformly from 0..jitter_ms, so a run has a tail.
        "jitter_ms": jitter_ms,
    }


def reset_behaviors():
    behaviors.clear()


def sample_value(name: str, schema: dict):
    """A value that fits the tool's own parameter schema."""
    kind = (schema or {}).get("type")
    if kind == "integer":
        return 1
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return {}
    return "Lucknow" if name in ("city", "location", "place") else "sample"


def canned_arguments(tool) -> str:
    parameters = (tool.function.parameters or {}).get("properties", {})
    arguments = {name: sample_value(name, schema) for name, schema in parameters.items()}
    return json.dumps(arguments)


def canned_tool_call(request, provider_name="mock"):
    """The first tool the caller offered, called with arguments that fit it."""
    tool = request.tools[0]
    return {
        "index": 0,
        # The provider is in the id so a test can tell which one answered.
        "id": f"call_{provider_name}_1",
        "type": "function",
        "function": {"name": tool.function.name, "arguments": canned_arguments(tool)},
    }


def wants_tool_call(request) -> bool:
    return bool(request.tools)


def prompt_chars(request) -> int:
    return sum(len(message.content or "") for message in request.messages)


def usage_for(request, completion_tokens: int) -> dict:
    # A provider's tokenizer is not characters/4. That difference is the reason
    # a reported count and an estimated one are labelled separately.
    return {
        "prompt_tokens": max(1, prompt_chars(request) // 3),
        "completion_tokens": max(1, completion_tokens),
    }


async def call_mock(provider, request, timeout_seconds=None):
    behavior = behaviors.get(provider.name, {})
    latency_ms = behavior.get("latency_ms", 0)
    error = behavior.get("error")
    fail_rate = behavior.get("fail_rate", 1.0)

    if behavior.get("jitter_ms"):
        latency_ms += random.uniform(0, behavior["jitter_ms"])

    start = time.perf_counter()
    delay = latency_ms / 1000

    # A provider that answers slower than the time allowed has failed, exactly
    # like a real one. This is the slow-failure case every deadline has to catch.
    if timeout_seconds is not None and delay > timeout_seconds:
        await asyncio.sleep(timeout_seconds)
        raise errors.ProviderTimeoutError(
            f"mock slow answer, {delay:.2f}s needed, {timeout_seconds:.2f}s allowed",
            provider=provider.name,
        )

    await asyncio.sleep(delay)

    # fails after the delay, like a slow real provider
    if error is not None and random.random() < fail_rate:
        raise ERROR_TYPES[error](f"mock {error}", provider=provider.name)

    if wants_tool_call(request) and behavior.get("tool_call") is not False:
        call = canned_tool_call(request, provider.name)
        if behavior.get("bad_tool_json"):
            call["function"]["arguments"] = '{"city": "Luck'
        return CallResult(
            provider=provider.name,
            model=provider.model,
            content="",
            tool_calls=[call],
            finish_reason="tool_calls",
            prompt_tokens=max(1, prompt_chars(request) // 4),
            completion_tokens=len(call["function"]["arguments"].split()),
            latency_ms=(time.perf_counter() - start) * 1000,
        )

    answer = f"mock answer from {provider.name}"

    return CallResult(
        provider=provider.name,
        model=provider.model,
        content=answer,
        finish_reason="stop",
        prompt_tokens=max(1, prompt_chars(request) // 4),   # about 4 characters per token
        completion_tokens=len(answer.split()),
        latency_ms=(time.perf_counter() - start) * 1000,
    )


def words_already_said(request) -> list[str]:
    """What a continuation request says was already written.

    A real provider reads the assistant message and the instruction; the mock
    reads the same two messages, so a test can see a clean continuation rather
    than a second answer glued on.
    """
    messages = request.messages
    if len(messages) < 2:
        return []
    if messages[-1].content != CONTINUE_PROMPT:
        return []
    if messages[-2].role != "assistant":
        return []
    return (messages[-2].content or "").split()


def argument_fragments(arguments: str) -> list[str]:
    """Split an argument string the way providers stream it: in pieces."""
    if len(arguments) < 3:
        return [arguments]
    third = len(arguments) // 3
    return [arguments[:third], arguments[third : 2 * third], arguments[2 * third :]]


async def stream_tool_call_mock(provider, request, behavior):
    """A tool call arriving as fragments, like a real provider streams one."""
    call = canned_tool_call(request, provider.name)
    if behavior.get("bad_tool_json"):
        call["function"]["arguments"] = '{"city": "Luck'

    yield StreamDelta(
        tool_calls=[
            {
                "index": 0,
                "id": call["id"],
                "type": "function",
                "function": {"name": call["function"]["name"], "arguments": ""},
            }
        ]
    )

    for piece in argument_fragments(call["function"]["arguments"]):
        await asyncio.sleep(0)
        yield StreamDelta(tool_calls=[{"index": 0, "function": {"arguments": piece}}])

    yield StreamDelta(finish_reason="tool_calls")
    if behavior.get("report_usage"):
        yield StreamDelta(usage=usage_for(request, len(call["function"]["arguments"].split())))


async def stream_mock(provider, request, timeout_seconds=None):
    """A mock stream: text, or a tool call, with an optional drop part way through."""
    behavior = behaviors.get(provider.name, {})
    error = behavior.get("error")
    fail_rate = behavior.get("fail_rate", 1.0)
    drop_after = behavior.get("drop_after")

    if error is not None and random.random() < fail_rate:
        raise ERROR_TYPES[error](f"mock {error}", provider=provider.name)

    if wants_tool_call(request) and behavior.get("tool_call") is not False:
        sent = 0
        async for delta in stream_tool_call_mock(provider, request, behavior):
            if drop_after is not None and sent >= drop_after:
                raise errors.ProviderConnectionError("mock stream dropped", provider=provider.name)
            sent += 1
            yield delta
        return

    answer = f"mock answer from {provider.name}"
    words = answer.split(" ")
    already = words_already_said(request)
    if already and words[:len(already)] == already:
        # Continue, do not repeat: send only what is still missing.
        words = words[len(already):]
    tokens = words
    for index, token in enumerate(tokens):
        if drop_after is not None and index >= drop_after:
            raise errors.ProviderConnectionError("mock stream dropped", provider=provider.name)
        await asyncio.sleep(0)
        yield StreamDelta(content=token + (" " if index < len(tokens) - 1 else ""))

    yield StreamDelta(finish_reason="stop")
    if behavior.get("report_usage"):
        yield StreamDelta(usage=usage_for(request, len(tokens)))
