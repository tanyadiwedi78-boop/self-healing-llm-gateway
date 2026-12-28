"""Retries with backoff, inside a deadline the caller sets.

The deadline is the whole point. A provider that fails fast costs one round
trip, but a provider that fails slowly costs the full timeout, and a naive
retry loop turns a 3 second budget into 30 seconds of a user staring at a
spinner. So every attempt gets only the time that is left, and a retry is
skipped when the wait would push the request past its deadline.
"""

import asyncio
import logging
import random
import time

from app.core.config import get_settings
from app.core.exceptions import DeadlineExceededError, GatewayError
from app.providers.caller import call

logger = logging.getLogger(__name__)

# Below this, another attempt cannot finish, so it is not worth starting.
MIN_USEFUL_SECONDS = 0.1


def deadline_from(deadline_ms: int) -> float:
    # An absolute monotonic deadline: sleeping and retrying cannot extend it.
    return time.perf_counter() + deadline_ms / 1000


def remaining_seconds(deadline_at: float) -> float:
    return max(0.0, deadline_at - time.perf_counter())


def backoff_seconds(attempt: int, base_seconds: float, cap_seconds: float) -> float:
    # Full jitter. Without it every client that failed at the same moment
    # comes back at the same moment and the provider gets a second spike.
    ceiling = min(cap_seconds, base_seconds * (2**attempt))
    return random.uniform(0, ceiling)


def is_retryable(error: Exception, attempt: int, max_retries: int) -> bool:
    # Only errors that say they are retryable, and only while attempts remain.
    if not isinstance(error, GatewayError):
        return False
    if not error.retryable:
        return False
    return attempt < max_retries


def attempt_timeout(provider, deadline_at: float) -> float:
    # The provider's own timeout, cut down to whatever is left of the request.
    return min(provider.timeout_seconds, remaining_seconds(deadline_at))


async def call_with_retries(provider, request, max_tokens: int, deadline_at: float):
    """Call one provider, retrying only retryable errors, never past the deadline."""
    settings = get_settings()
    attempt = 0

    while True:
        if remaining_seconds(deadline_at) <= MIN_USEFUL_SECONDS:
            raise DeadlineExceededError(
                f"Deadline reached before {provider.name} could answer.",
                provider=provider.name,
            )

        try:
            return await call(provider, request, max_tokens, attempt_timeout(provider, deadline_at))

        except GatewayError as error:
            # If the attempt used the rest of the budget, this is a deadline
            # failure whatever the provider said, and the caller should hear that.
            if remaining_seconds(deadline_at) <= MIN_USEFUL_SECONDS:
                raise DeadlineExceededError(
                    f"{provider.name} used the whole deadline without answering.",
                    provider=provider.name,
                ) from None

            if not is_retryable(error, attempt, settings.max_retries):
                raise

            delay = backoff_seconds(
                attempt,
                settings.retry_base_delay_seconds,
                settings.retry_max_delay_seconds,
            )

            # If the wait alone would use up the request, stop instead of sleeping.
            if delay + MIN_USEFUL_SECONDS >= remaining_seconds(deadline_at):
                logger.warning(
                    f"retry_skipped provider={provider.name} attempt={attempt} "
                    f"reason=deadline error_type={error.error_type}"
                )
                raise

            logger.warning(
                f"provider_retry provider={provider.name} attempt={attempt} "
                f"error_type={error.error_type} delay_ms={delay * 1000:.0f}"
            )
            await asyncio.sleep(delay)
            attempt += 1
