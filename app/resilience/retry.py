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

# No single attempt is given less than this, even when its share of what is left
# is smaller, or a fast provider behind a slow one would be handed a deadline too
# small to answer with.
MIN_ATTEMPT_SECONDS = 0.5


def deadline_from(deadline_ms: int) -> float:
    # An absolute monotonic deadline: sleeping and retrying cannot extend it.
    return time.perf_counter() + deadline_ms / 1000


def remaining_seconds(deadline_at: float) -> float:
    return max(0.0, deadline_at - time.perf_counter())


def backoff_seconds(attempt: int, base_seconds: float, cap_seconds: float) -> float:
    # Equal jitter: half the wait is fixed and half is random. The fixed half is
    # what makes every attempt wait longer than the one before it; the random
    # half is what stops every client that failed at the same moment from coming
    # back at the same moment and handing the provider a second spike. Full
    # jitter (0 to the ceiling) would let a second attempt fire immediately.
    ceiling = min(cap_seconds, base_seconds * (2**attempt))
    return random.uniform(ceiling / 2, ceiling)


def is_retryable(error: Exception, attempt: int, max_retries: int) -> bool:
    # Only errors that say they are retryable, and only while attempts remain.
    if not isinstance(error, GatewayError):
        return False
    if not error.retryable:
        return False
    return attempt < max_retries


def attempt_timeout(provider, deadline_at: float, candidates_left: int = 1) -> float:
    """One attempt's time: the provider's own timeout, cut to its share of the rest.

    The share is what stops a slow provider from eating the budget the provider
    behind it needs. With two candidates left each gets half of what remains, so
    a provider that hangs cannot turn a request that a fast provider could have
    answered into a deadline failure.
    """
    remaining = remaining_seconds(deadline_at)
    share = max(remaining / max(1, candidates_left), MIN_ATTEMPT_SECONDS)
    return min(provider.timeout_seconds, remaining, share)


async def call_with_retries(provider, request, max_tokens: int, deadline_at: float, candidates_left: int = 1):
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
            return await call(provider, request, max_tokens, attempt_timeout(provider, deadline_at, candidates_left))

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
