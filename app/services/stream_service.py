"""Streaming, with a fallback that continues instead of restarting.

A stream that breaks after forty tokens cannot be retried from the beginning:
the caller would see the first forty twice. So the only honest fallback is to
ask the next provider to continue from where the text stopped, with the partial
answer in the conversation and an instruction not to repeat it.

What this module proves and what it does not:

- Proven here: the framing, the provider order, the breaker being asked before
  a stream starts, a mid-stream failure being recorded against the provider,
  the continuation prompt carrying the partial text, and the client seeing one
  continuous answer with no duplicated tokens. All of that runs against a mock
  that drops at a chosen token.
- Not proven here: a real provider dropping a connection mid-token, a partial
  UTF-8 character at the break, and a provider that ignores the continuation
  instruction and repeats itself. Those need a real key and a real network.
"""

import json
import logging
import time

from app.core.config import get_settings
from app.core.exceptions import DeadlineExceededError, GatewayError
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


def continuation_request(request: ChatRequest, partial: str) -> ChatRequest:
    if not partial:
        return request

    messages = [message.model_dump() for message in request.messages]
    messages.append({"role": "assistant", "content": partial})
    messages.append({"role": "user", "content": CONTINUE_PROMPT})
    return ChatRequest(**{**request.model_dump(), "messages": messages})


def approximate_tokens(text: str) -> int:
    # Four characters per token is wrong in the third decimal, which is fine for
    # a cost figure that is already an estimate until the provider reports usage.
    return max(1, len(text) // 4)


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


async def stream_chat(request: ChatRequest, meta):
    """Yield server sent events for one request, falling forward across providers."""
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
                partial += delta
                yield sse(chunk(delta, provider.name, meta.request_id))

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
