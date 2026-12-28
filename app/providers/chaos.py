"""Fault injection at the caller boundary.

Chaos here means the gateway itself misbehaves on purpose: a named provider
starts failing, or starts answering slowly, exactly as it would in a real
outage. It is applied in the one place every provider call passes through, so
it works the same for the mock and for a real provider.

Only active when ENABLE_CHAOS is true, and the endpoint that sets a rule
requires the admin key.
"""

import asyncio
import logging
import random

from app.core import exceptions as errors
from app.core.config import get_settings

logger = logging.getLogger(__name__)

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

rules = {}   # provider name -> {"error": str|None, "latency_ms": int, "fail_rate": float}


def set_rule(
    provider: str,
    error: str | None = None,
    latency_ms: int = 0,
    fail_rate: float = 1.0,
    drop_after: int | None = None,
) -> dict:
    if error is not None and error not in ERROR_TYPES:
        raise ValueError(f"Unknown error name: {error}")

    rules[provider] = {
        "error": error,
        "latency_ms": latency_ms,
        "fail_rate": fail_rate,
        # Streaming only: break the stream after this many deltas.
        "drop_after": drop_after,
    }
    logger.warning(
        f"chaos_rule_set provider={provider} error={error} latency_ms={latency_ms} "
        f"fail_rate={fail_rate} drop_after={drop_after}"
    )
    return rules[provider]


def drop_error(provider: str) -> Exception:
    """The error a stream drop raises: the rule's own type, or a connection error."""
    rule = rules.get(provider) or {}
    error_name = rule.get("error") or "connection_error"
    after = rule.get("drop_after")
    return ERROR_TYPES[error_name](f"chaos stream dropped after {after} deltas", provider=provider)


def rule_for(provider: str) -> dict | None:
    if not get_settings().enable_chaos:
        return None
    return rules.get(provider)


def reset() -> None:
    rules.clear()
    logger.warning("chaos_reset")


def current() -> dict:
    return dict(rules)


def is_enabled() -> bool:
    return get_settings().enable_chaos


async def apply(provider, timeout_seconds: float | None = None) -> None:
    """Make this provider misbehave, if a rule says so.

    Injected latency respects the time the attempt was given, exactly like a
    real provider would: an injected eight seconds against a half second
    deadline is a timeout, not a slow answer that arrives anyway.
    """
    if not get_settings().enable_chaos:
        return

    rule = rules.get(provider.name)
    if rule is None:
        return

    latency_ms = rule.get("latency_ms", 0)
    if latency_ms:
        delay = latency_ms / 1000
        if timeout_seconds is not None and delay > timeout_seconds:
            await asyncio.sleep(timeout_seconds)
            raise errors.ProviderTimeoutError(
                f"chaos latency {delay:.2f}s over a {timeout_seconds:.2f}s budget",
                provider=provider.name,
            )
        await asyncio.sleep(delay)

    error_name = rule.get("error")
    if error_name is None:
        return

    # A drop_after rule is not a failure before the first token: the stream runs
    # normally and breaks after that many deltas. Raising here would fail the
    # stream at token zero, which makes the continuation path unreachable.
    if rule.get("drop_after") is not None:
        return

    fail_rate = rule.get("fail_rate", 1.0)
    if random.random() >= fail_rate:
        return

    raise ERROR_TYPES[error_name](f"chaos {error_name}", provider=provider.name)
