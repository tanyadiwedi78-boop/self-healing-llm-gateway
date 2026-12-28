import logging
import time

import litellm

from app.core import exceptions as errors
from app.core.config import get_settings
from app.providers.models import CallResult, Provider, StreamDelta
from app.schemas.requests import ChatRequest

logger = logging.getLogger(__name__)


litellm.drop_params = True
# Hide LiteLLM's extra console
litellm.suppress_debug_info = True


def convert_error(exc: Exception, provider_name: str, api_key: str = "") -> errors.GatewayError:
    

    
    message = str(exc)
    if api_key:
        message = message.replace(api_key, "***")
    message = " ".join(message.split())[:300]

    # Specific errors first, general errors last
    if isinstance(exc, litellm.ContentPolicyViolationError):
        return errors.ContentFilterError(message, provider=provider_name)

    if isinstance(exc, litellm.AuthenticationError):
        return errors.ProviderAuthError(message, provider=provider_name)

    if isinstance(exc, litellm.NotFoundError):
        return errors.ProviderModelNotFoundError(message, provider=provider_name)

    if isinstance(exc, litellm.RateLimitError):
        return errors.RateLimitError(message, provider=provider_name)

    if isinstance(exc, litellm.Timeout):
        return errors.ProviderTimeoutError(message, provider=provider_name)

    if isinstance(exc, litellm.APIConnectionError):
        return errors.ProviderConnectionError(message, provider=provider_name)

    if isinstance(exc, litellm.BadRequestError):
        return errors.BadRequestError(message, provider=provider_name)

    # Status_code based errors
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return errors.ProviderAuthError(message, provider=provider_name)
    if status == 404:
        return errors.ProviderModelNotFoundError(message, provider=provider_name)
    if status == 402:
        return errors.PaymentRequiredError(message, provider=provider_name)
    if status == 429:
        return errors.RateLimitError(message, provider=provider_name)
    if status is not None and status >= 500:
        return errors.ProviderServerError(message, provider=provider_name)

    # Unknown error: treat it as a provider problem
    return errors.ProviderError(message, provider=provider_name)


def tool_payload(request: ChatRequest):
    """The tools in the shape a provider expects, or None when the caller sent none."""
    if not request.tools:
        return None
    return [tool.model_dump(exclude_none=True) for tool in request.tools]


def as_dict(value) -> dict:
    """A provider object as a plain dict, whichever SDK type it arrived in."""
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    if hasattr(value, "__dict__"):
        # An SDK object without a pydantic model: its attributes are the fields.
        return {key: item for key, item in vars(value).items() if item is not None}
    return dict(value)


def normalise_tool_call(index: int, call) -> dict:
    data = as_dict(call)
    function = data.get("function") or {}
    return {
        "index": index,
        "id": data.get("id") or f"call_{index}",
        "type": data.get("type") or "function",
        "function": {
            "name": function.get("name") or "",
            "arguments": function.get("arguments") or "",
        },
    }


def usage_dict(usage) -> dict | None:
    """Token counts from a provider usage object, in one shape for the gateway."""
    if usage is None:
        return None
    data = as_dict(usage)
    prompt = data.get("prompt_tokens") or data.get("input_tokens") or 0
    completion = data.get("completion_tokens") or data.get("output_tokens") or 0
    if not prompt and not completion:
        return None
    return {"prompt_tokens": int(prompt), "completion_tokens": int(completion)}


def request_options(request: ChatRequest, max_tokens: int) -> dict:
    options = {"max_tokens": max_tokens}
    if request.temperature is not None:
        options["temperature"] = request.temperature
    tools = tool_payload(request)
    if tools:
        options["tools"] = tools
        if request.tool_choice is not None:
            options["tool_choice"] = request.tool_choice
    return options


async def call_provider(
    provider: Provider,
    request: ChatRequest,
    max_tokens: int,
    timeout_seconds: float | None = None,
) -> CallResult:
    # The caller passes whatever is left of the request deadline, so one slow
    # provider cannot use the whole budget.
    timeout = timeout_seconds if timeout_seconds is not None else provider.timeout_seconds

    api_key = provider.api_key.get_secret_value()   
    messages = [message.model_dump(exclude_none=True) for message in request.messages]
    options = request_options(request, max_tokens)

    start = time.perf_counter()
    try:
        response = await litellm.acompletion(
            model=provider.model,        
            messages=messages,
            api_key=api_key,
            timeout=timeout,
            num_retries=0,              
            **options,
        )
    except Exception as exc:

        latency_ms = (time.perf_counter() - start) * 1000
        error = convert_error(exc, provider.name, api_key)
        logger.warning(
            f"provider_call_failed provider={provider.name} "
            f"error_type={error.error_type} latency_ms={latency_ms:.0f} detail={error.message}"
        )
        raise error from exc

    latency_ms = (time.perf_counter() - start) * 1000

    
    if not response.choices:
        raise errors.ProviderServerError("Provider returned no answer", provider=provider.name)

    choice = response.choices[0]
    usage = response.usage
    raw_calls = getattr(choice.message, "tool_calls", None) or []

    result = CallResult(
        provider=provider.name,
        model=provider.model,
        content=choice.message.content or "",
        # An agent turn: the model asked for a tool instead of writing an answer.
        tool_calls=[normalise_tool_call(i, call) for i, call in enumerate(raw_calls)] or None,
        finish_reason=choice.finish_reason,
        prompt_tokens=(usage.prompt_tokens or 0) if usage else 0,
        completion_tokens=(usage.completion_tokens or 0) if usage else 0,
        latency_ms=latency_ms,
    )

    logger.info(
        f"provider_call_ok provider={provider.name} latency_ms={latency_ms:.0f} "
        f"tokens={result.prompt_tokens}+{result.completion_tokens} "
        f"tool_calls={len(result.tool_calls or [])}"
    )
    return result

async def stream_provider(
    provider: Provider,
    request: ChatRequest,
    max_tokens: int,
    timeout_seconds: float | None = None,
):
    """Yield deltas from a real provider: text, tool-call fragments, usage.

    A failure in the middle of the stream surfaces as a GatewayError from the
    loop, exactly like a failure before the first token, so the caller can
    continue on another provider with whatever it already has.
    """
    timeout = timeout_seconds if timeout_seconds is not None else provider.timeout_seconds

    api_key = provider.api_key.get_secret_value()
    messages = [message.model_dump(exclude_none=True) for message in request.messages]

    options = request_options(request, max_tokens)
    # Ask for the provider's own token counts on the final chunk. Providers that
    # do not support it have the parameter dropped by litellm.drop_params above,
    # and the gateway then reports an estimate it labels as one.
    if get_settings().stream_include_usage:
        options["stream_options"] = {"include_usage": True}

    try:
        response = await litellm.acompletion(
            model=provider.model,
            messages=messages,
            api_key=api_key,
            timeout=timeout,
            num_retries=0,
            stream=True,
            **options,
        )

        async for part in response:
            usage = usage_dict(getattr(part, "usage", None))
            choices = getattr(part, "choices", None) or []
            if not choices:
                if usage is not None:
                    yield StreamDelta(usage=usage)
                continue

            choice = choices[0]
            delta = getattr(choice, "delta", None)
            text = getattr(delta, "content", None) if delta is not None else None
            calls = getattr(delta, "tool_calls", None) if delta is not None else None

            yield StreamDelta(
                content=text or "",
                tool_calls=[as_dict(call) for call in (calls or [])],
                usage=usage,
                finish_reason=getattr(choice, "finish_reason", None),
            )

    except Exception as exc:
        error = convert_error(exc, provider.name, api_key)
        logger.warning(
            f"provider_stream_failed provider={provider.name} error_type={error.error_type} "
            f"detail={error.message}"
        )
        raise error from exc
