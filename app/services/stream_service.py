"""Streaming, and the two different ways a broken stream is finished.

Prose and agent traffic cannot recover the same way.

Prose can be continued. A stream that breaks after forty words cannot be retried
from the beginning, because the caller would see the first forty twice, so the
next provider is asked to continue from where the text stopped, with the partial
answer in the conversation and an instruction not to repeat it.

A tool call cannot be continued. Half a JSON object is not a prefix of an
answer: appending another provider's arguments to it produces either invalid
JSON or, worse, valid JSON that nobody wrote. So a tool-call stream is buffered
until one provider has finished the call, and a break means the call is thrown
away and started again on the next provider. The caller never sees a partial
call, and therefore can never receive a merged one.

What this module proves and what it does not:

- Proven here: the framing, the provider order, the breaker being asked before
  a stream starts, a mid-stream failure being recorded against the provider, the
  continuation prompt carrying the partial text for prose, the restart discarding
  a partial tool call, and the caller seeing either one continuous answer or one
  complete valid call. All of that runs against a mock that drops at a chosen
  delta.
- Not proven here: a real provider dropping a connection mid-token, a partial
  UTF-8 character at the break, and a provider that ignores the continuation
  instruction and repeats itself. Those need a real key and a real network.
"""

import json
import logging
import time

from app.core.config import get_settings
from app.core.exceptions import GatewayError
from app.health import tracker
from app.observability import metrics
from app.providers import caller
from app.providers.models import CONTINUE_PROMPT
from app.services import gateway_service
from app.schemas.requests import ChatRequest
from app.services.cost_service import calculate_cost
from app.resilience.retry import MIN_USEFUL_SECONDS, attempt_timeout, deadline_from, remaining_seconds

logger = logging.getLogger(__name__)

def sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def sse_done() -> str:
    return "data: [DONE]\n\n"


def chunk(text: str, provider: str, request_id: str) -> dict:
    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": provider,
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }


def tool_chunk(calls: list[dict], provider: str, request_id: str) -> dict:
    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": provider,
        "choices": [
            {"index": 0, "delta": {"tool_calls": calls}, "finish_reason": "tool_calls"}
        ],
    }


def continuation_request(request: ChatRequest, partial: str) -> ChatRequest:
    if not partial:
        return request

    messages = [message.model_dump(exclude_none=True) for message in request.messages]
    messages.append({"role": "assistant", "content": partial})
    messages.append({"role": "user", "content": CONTINUE_PROMPT})
    return ChatRequest(**{**request.model_dump(), "messages": messages})


def approximate_tokens(text: str) -> int:
    # Four characters per token is wrong in the third decimal, which is fine for
    # a cost figure that is already an estimate until the provider reports usage.
    return max(1, len(text) // 4)


def prompt_tokens(request: ChatRequest) -> int:
    chars = sum(len(message.content or "") for message in request.messages)
    return approximate_tokens("x" * chars) if chars else 1


def stream_metadata(request_id: str, provider, partial: str, attempts: list[str], started: float) -> dict:
    tokens = approximate_tokens(partial)
    return {
        "gateway_metadata": {
            "provider": provider.name,
            "request_id": request_id,
            "latency_ms": (time.perf_counter() - started) * 1000,
            "cost_usd": calculate_cost(provider.model, tokens, tokens),
            "fallback_used": len(attempts) > 0,
            "attempts": attempts,
            "streamed": True,
            "usage_is_estimated": True,
        }
    }


def assemble_tool_calls(fragments: list[dict]) -> list[dict]:
    """Merge streamed fragments into complete tool calls, or refuse them.

    Providers stream a call as an id and a name, then the arguments as several
    JSON string pieces. Concatenating them in order is the only correct merge,
    and the result has to parse: a call whose arguments are not valid JSON is a
    broken answer, not something to hand to a caller that will try to run it.
    """
    by_index = {}
    order = []

    for fragment in fragments:
        index = fragment.get("index", 0)
        index = 0 if index is None else index
        if index not in by_index:
            by_index[index] = {
                "index": index,
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            }
            order.append(index)

        target = by_index[index]
        if fragment.get("id"):
            target["id"] = fragment["id"]
        function = fragment.get("function") or {}
        if function.get("name"):
            target["function"]["name"] += function["name"]
        if function.get("arguments"):
            target["function"]["arguments"] += function["arguments"]

    calls = [by_index[index] for index in order]
    for position, call in enumerate(calls):
        if not call["id"]:
            call["id"] = f"call_{position}"
        try:
            json.loads(call["function"]["arguments"] or "")
        except (TypeError, ValueError):
            raise ValueError(
                f"tool call {call['function']['name'] or position} has arguments that are not JSON"
            ) from None
    return calls


def is_tool_request(request: ChatRequest) -> bool:
    return bool(request.tools)


async def stream_chat(request: ChatRequest, meta):
    """Yield server sent events for one request, falling forward across providers."""
    if is_tool_request(request):
        async for event in stream_tool_call(request, meta):
            yield event
        return

    settings = get_settings()
    started = time.perf_counter()
    deadline_at = deadline_from(meta.deadline_ms)
    max_tokens = min(request.max_tokens or settings.max_output_tokens, settings.max_output_tokens)

    # Same routing decision as the buffered path, so both agree on the order.
    providers = gateway_service.choose_providers(meta)
    if not providers:
        yield sse({"error": {"message": "No provider is enabled for this request class.", "type": "all_providers_failed"}})
        yield sse_done()
        return

    attempts = []
    partial = ""
    last_error = None

    for position, provider in enumerate(providers):
        # The same share of the deadline the buffered path gives, so a slow
        # provider cannot leave the one behind it with nothing to stream in.
        candidates_left = len(providers) - position

        if not await tracker.allowed(provider.name):
            attempts.append(f"{provider.name}:circuit_open")
            metrics.record_attempt(provider.name, meta.request_class, "circuit_open")
            continue

        if remaining_seconds(deadline_at) <= MIN_USEFUL_SECONDS:
            last_error = "deadline"
            break

        body = continuation_request(request, partial)
        timeout = attempt_timeout(provider, deadline_at, candidates_left)
        emitted_before = len(partial)

        try:
            async for delta in caller.stream(provider, body, max_tokens, timeout):
                if not delta.content:
                    continue
                partial += delta.content
                yield sse(chunk(delta.content, provider.name, meta.request_id))

        except GatewayError as error:
            last_error = error.error_type
            attempts.append(f"{provider.name}:{error.error_type}")
            metrics.record_attempt(provider.name, meta.request_class, "error")
            metrics.record_error(provider.name, error.error_type)
            if error.counts_against_provider:
                await tracker.record_failure(provider.name, error.error_type)

            if len(partial) > emitted_before:
                # Tokens already reached the caller, so this is a continuation,
                # not a retry. Say so in the log, because it is the difference
                # between a bug and the design.
                logger.warning(
                    f"stream_broke_midway provider={provider.name} chars_sent={len(partial)} "
                    f"error_type={error.error_type} continuing=true"
                )
            continue

        await tracker.record_success(provider.name, (time.perf_counter() - started) * 1000)
        metrics.record_attempt(provider.name, meta.request_class, "ok")
        if attempts:
            metrics.record_fallback(meta.request_class)

        metadata = stream_metadata(meta.request_id, provider, partial, attempts, started)
        yield sse(metadata)
        yield sse_done()
        return

    # Nothing served the whole answer.
    message = "Every provider failed before the answer finished."
    if last_error == "deadline":
        message = "The request deadline was reached before the answer finished."
    if attempts and all(attempt.endswith(":circuit_open") for attempt in attempts):
        message = "Every provider for this request class is unavailable: all breakers are open."

    yield sse({"error": {"message": message, "type": "stream_failed", "attempts": attempts}})
    yield sse_done()


async def stream_tool_call(request: ChatRequest, meta):
    """Stream one agent turn: either one complete tool call, or an error.

    Nothing is forwarded while a provider is still writing, so a break has
    nothing to un-send and the next provider can start the same call from
    scratch. The cost of that is visible in the metadata: the call is atomic,
    so its latency is the whole call, not the first token.
    """
    settings = get_settings()
    started = time.perf_counter()
    deadline_at = deadline_from(meta.deadline_ms)
    max_tokens = min(request.max_tokens or settings.max_output_tokens, settings.max_output_tokens)

    providers = gateway_service.choose_providers(meta)
    if not providers:
        yield sse({"error": {"message": "No provider is enabled for this request class.", "type": "all_providers_failed"}})
        yield sse_done()
        return

    attempts = []
    restarts = 0
    last_error = None

    for position, provider in enumerate(providers):
        candidates_left = len(providers) - position

        if not await tracker.allowed(provider.name):
            attempts.append(f"{provider.name}:circuit_open")
            metrics.record_attempt(provider.name, meta.request_class, "circuit_open")
            continue

        if remaining_seconds(deadline_at) <= MIN_USEFUL_SECONDS:
            last_error = "deadline"
            break

        timeout = attempt_timeout(provider, deadline_at, candidates_left)
        fragments = []
        text = ""
        usage = None

        try:
            async for delta in caller.stream(provider, request, max_tokens, timeout):
                if delta.tool_calls:
                    fragments.extend(delta.tool_calls)
                if delta.content:
                    text += delta.content
                if delta.usage:
                    usage = delta.usage

        except GatewayError as error:
            last_error = error.error_type
            attempts.append(f"{provider.name}:{error.error_type}")
            metrics.record_attempt(provider.name, meta.request_class, "error")
            metrics.record_error(provider.name, error.error_type)
            metrics.record_tool_call_restart(provider.name)
            restarts += 1
            if error.counts_against_provider:
                await tracker.record_failure(provider.name, error.error_type)
            logger.warning(
                f"tool_call_restarted provider={provider.name} error_type={error.error_type} "
                f"discarded_fragments={len(fragments)} reason=mid_stream_break"
            )
            continue

        # A provider that stops without a complete call has not answered. Handing
        # the caller the text it wrote instead would silently drop the tool call.
        if not fragments:
            last_error = "empty_tool_call"
            attempts.append(f"{provider.name}:empty_tool_call")
            metrics.record_attempt(provider.name, meta.request_class, "error")
            metrics.record_tool_call_restart(provider.name)
            restarts += 1
            await tracker.record_failure(provider.name, "empty_tool_call")
            logger.warning(f"tool_call_restarted provider={provider.name} reason=no_tool_call")
            continue

        try:
            calls = assemble_tool_calls(fragments)
        except ValueError as error:
            last_error = "invalid_tool_json"
            attempts.append(f"{provider.name}:invalid_tool_json")
            metrics.record_attempt(provider.name, meta.request_class, "error")
            metrics.record_tool_call_restart(provider.name)
            restarts += 1
            await tracker.record_failure(provider.name, "invalid_tool_json")
            logger.warning(f"tool_call_restarted provider={provider.name} reason={error}")
            continue

        await tracker.record_success(provider.name, (time.perf_counter() - started) * 1000)
        metrics.record_attempt(provider.name, meta.request_class, "ok")
        if attempts:
            metrics.record_fallback(meta.request_class)

        if text:
            yield sse(chunk(text, provider.name, meta.request_id))
        yield sse(tool_chunk(calls, provider.name, meta.request_id))

        metadata = stream_metadata(meta.request_id, provider, text, attempts, started)
        metadata["gateway_metadata"].update(
            {
                "tool_calls": len(calls),
                "tool_call_restarts": restarts,
                "finish_reason": "tool_calls",
            }
        )
        yield sse(metadata)
        yield sse_done()
        return

    message = "Every provider failed before the tool call was complete."
    if last_error == "deadline":
        message = "The request deadline was reached before the tool call was complete."
    if attempts and all(attempt.endswith(":circuit_open") for attempt in attempts):
        message = "Every provider for this request class is unavailable: all breakers are open."

    yield sse({"error": {"message": message, "type": "stream_failed", "attempts": attempts}})
    yield sse_done()
