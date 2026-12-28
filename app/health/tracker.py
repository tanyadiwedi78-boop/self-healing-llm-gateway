"""Where the window and the breaker meet.

A finished call is one sample in the provider's window. The window says whether
the provider should stop getting traffic, and the breaker applies that decision.
Nothing else in the codebase needs to know how either is stored.
"""

import logging

from app.core.config import get_settings
from app.observability import metrics
from app.health.window import Sample, build_snapshot, should_trip
from app.storage.health_state import now_ms, provider_key
from app.storage.health_store import get_store

logger = logging.getLogger(__name__)


def name_of(provider) -> str:
    # Metrics and logs stay keyed by the provider name; state is keyed by name
    # and model, so a burst on one model does not open the other's breaker.
    return provider if isinstance(provider, str) else provider.name


async def allowed(provider) -> bool:
    """Ask the breaker before spending a request on this provider or model."""
    return await get_store().breaker_acquire(provider_key(provider))


async def record_success(provider, latency_ms: float) -> None:
    store = get_store()
    key = provider_key(provider)
    name = name_of(provider)
    await store.record(key, Sample(ts_ms=now_ms(), ok=True, latency_ms=latency_ms))
    # A success never opens a breaker, but while half open it counts as a probe.
    view = await store.breaker_record(key, ok=True, trip_needed=False)
    metrics.set_breaker_state(name, view.state)
    logger.info(f"provider_health provider={key} state={view.state} ok=True latency_ms={latency_ms:.0f}")


async def record_failure(provider, error_type: str, latency_ms: float = 0.0) -> None:
    settings = get_settings()
    store = get_store()
    key = provider_key(provider)
    name = name_of(provider)

    await store.record(
        key,
        Sample(ts_ms=now_ms(), ok=False, latency_ms=latency_ms, error_type=error_type),
    )

    snapshot = await store.snapshot(key)
    trip, reason = should_trip(snapshot, settings)
    was_open = (await store.breaker_state(key)) == "open"
    view = await store.breaker_record(key, ok=False, trip_needed=trip)
    metrics.set_breaker_state(name, view.state)

    if view.state == "open" and trip and not was_open:
        metrics.record_breaker_open(name)
        logger.warning(
            f"breaker_opened provider={key} reason={reason} "
            f"samples={snapshot.samples} error_rate={snapshot.error_rate:.2f} "
            f"p95_ms={snapshot.p95_ms:.0f} cooldown_ms={view.cooldown_ms}"
        )
    else:
        logger.info(
            f"provider_health provider={key} state={view.state} ok=False "
            f"error_type={error_type} samples={snapshot.samples} "
            f"error_rate={snapshot.error_rate:.2f} reason={reason}"
        )


async def state(provider: str) -> str:
    return await get_store().breaker_state(provider)


async def snapshot(provider: str):
    return await get_store().snapshot(provider)


async def summary() -> dict:
    """What /health/ready reports: which store, and how many breakers are open."""
    store = get_store()
    states = await store.states()

    open_count = 0
    for value in states.values():
        if value == "open":
            open_count += 1

    return {
        "store": store.backend,
        "open_breakers": open_count,
        "breaker_states": states,
    }
