"""Hedging: send one request to two providers and take the first good answer.

A tail-latency problem is not solved by a fallback. A fallback waits for the
first provider to fail, and the slowest thing a healthy provider does is take
its time. Hedging sends the same request to a second provider while the first is
still thinking, keeps whichever answers first, and cancels the other.

The cost is the point, so it is measured rather than hidden:

- Every hedged request costs one extra provider call, and that call is billed by
  the provider whether or not the gateway reads the answer.
- When the losing call had already finished, its usage is known and is reported
  exactly. When it was cancelled mid-flight, the provider may still bill the
  prompt tokens and the gateway cannot know how many, so the loser's usage is
  reported as unknown rather than as zero. A run that reports a hedge as "free"
  because the loser was cancelled is reporting a number it does not have.

Only buffered requests are hedged. Two streams racing would send the caller two
answers, and picking the first token of one is a different design with a
different failure mode.
"""

import asyncio
import logging
import time

from app.core.exceptions import GatewayError

logger = logging.getLogger(__name__)


def loser(provider_name: str, state: str, result=None, exception: Exception | None = None) -> dict:
    return {
        "provider": provider_name,
        "state": state,              # failed | completed | cancelled
        "result": result,
        "exception": exception,
    }


def wasted(losers: list[dict]) -> tuple[int, float, bool]:
    """Tokens and money spent on answers nobody will see, and whether it is known.

    A loser that finished is exact. A loser that was cancelled is unknown: the
    provider may bill it, and this gateway has no token count for it.
    """
    from app.services.cost_service import calculate_cost

    tokens = 0
    cost = 0.0
    known = True

    for entry in losers:
        if entry["state"] == "completed" and entry["result"] is not None:
            result = entry["result"]
            tokens += result.prompt_tokens + result.completion_tokens
            cost += calculate_cost(result.model, result.prompt_tokens, result.completion_tokens)
        elif entry["state"] == "cancelled":
            known = False

    return tokens, cost, known


async def race(candidates, request, max_tokens: int, deadline_at: float, delay_ms: int = 0):
    """Send the request to every candidate, keep the first good answer.

    Returns (winner_provider, result, losers). When nobody answers it returns
    (None, None, losers) so the caller can report every attempt.
    """
    tasks = {}
    order = []

    for position, provider in enumerate(candidates):
        if position and delay_ms:
            await asyncio.sleep(delay_ms / 1000)
        task = asyncio.create_task(
            _call(provider, request, max_tokens, deadline_at)
        )
        tasks[task] = provider
        order.append(provider.name)

    pending = set(tasks)
    losers = []

    while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        winners = []

        for task in sorted(done, key=lambda item: order.index(tasks[item].name)):
            provider = tasks[task]
            if task.cancelled():
                continue
            error = task.exception()
            if error is not None:
                losers.append(loser(provider.name, "failed", exception=error))
                continue
            winners.append((provider, task.result()))

        if not winners:
            continue

        provider, result = winners[0]
        # Anything that finished in the same batch answered too, so its usage is
        # known: that is the part of the hedge's cost this gateway can measure.
        for other_provider, other_result in winners[1:]:
            losers.append(loser(other_provider.name, "completed", result=other_result))

        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in pending:
                losers.append(loser(tasks[task].name, "cancelled"))

        logger.info(
            f"hedge_race_won provider={provider.name} "
            f"losers={[entry['provider'] + ':' + entry['state'] for entry in losers]}"
        )
        return provider, result, losers

    return None, None, losers


async def _call(provider, request, max_tokens: int, deadline_at: float):
    # Imported here so a test can monkeypatch the retry path without a cycle
    # between the gateway service and this module.
    from app.resilience.retry import call_with_retries

    started = time.perf_counter()
    result = await call_with_retries(provider, request, max_tokens, deadline_at, 1)
    result.latency_ms = (time.perf_counter() - started) * 1000
    return result
