"""The breaker decisions, without Redis.

Each test here is one sentence about behaviour: when it opens, who gets in
while it is open, what makes it half open, and what makes it close again.
"""

import pytest

from app.core.config import Settings
from app.health.breaker import (
    CLOSED,
    HALF_OPEN,
    OPEN,
    BreakerView,
    decide_acquire,
    decide_record,
)


def settings(**overrides):
    base = Settings()
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def closed():
    return BreakerView()


def test_a_closed_breaker_lets_every_call_through():
    allowed, change = decide_acquire(closed(), 1000, settings())

    assert allowed is True
    assert change is None   # nothing to write, so no Redis round trip


def test_the_window_trips_a_closed_breaker():
    view = decide_record(closed(), ok=False, trip_needed=True, now_ms=1000, settings=settings())

    assert view.state == OPEN
    assert view.opened_at_ms == 1000


def test_a_single_failure_does_not_trip_when_the_window_says_no():
    view = decide_record(closed(), ok=False, trip_needed=False, now_ms=1000, settings=settings())

    assert view is None


def test_a_success_never_trips_a_closed_breaker():
    view = decide_record(closed(), ok=True, trip_needed=True, now_ms=1000, settings=settings())

    assert view is None


def test_an_open_breaker_refuses_traffic_during_the_cooldown():
    view = BreakerView(state=OPEN, opened_at_ms=1000, cooldown_ms=30_000)
    allowed, change = decide_acquire(view, 20_000, settings())

    assert allowed is False
    assert change is None


def test_an_open_breaker_lets_one_probe_through_after_the_cooldown():
    view = BreakerView(state=OPEN, opened_at_ms=1000, cooldown_ms=30_000)
    allowed, change = decide_acquire(view, 40_000, settings())

    assert allowed is True
    assert change.state == HALF_OPEN
    assert change.probes == 1


def test_half_open_allows_only_the_configured_number_of_probes():
    config = settings(circuit_half_open_max_calls=1)
    view = BreakerView(state=HALF_OPEN, probes=1)

    allowed, change = decide_acquire(view, 40_000, config)

    assert allowed is False
    assert change is None


def test_a_successful_probe_keeps_the_breaker_half_open_until_enough_pass():
    config = settings(circuit_half_open_successes=2)
    view = BreakerView(state=HALF_OPEN, probes=1, successes=0)

    view = decide_record(view, ok=True, trip_needed=False, now_ms=1000, settings=config)

    assert view.state == HALF_OPEN
    assert view.successes == 1
    # The probe slot is free again, so the next request can be the second probe.
    assert view.probes == 0


def test_enough_successful_probes_close_the_breaker():
    config = settings(circuit_half_open_successes=2)
    view = BreakerView(state=HALF_OPEN, probes=1, successes=1)

    view = decide_record(view, ok=True, trip_needed=False, now_ms=1000, settings=config)

    assert view.state == CLOSED
    assert view.successes == 0


def test_one_failed_probe_reopens_with_a_longer_cooldown():
    config = settings(circuit_recovery_timeout_seconds=30, circuit_max_cooldown_seconds=300)
    view = BreakerView(state=HALF_OPEN, probes=1, cooldown_ms=30_000)

    view = decide_record(view, ok=False, trip_needed=False, now_ms=1000, settings=config)

    assert view.state == OPEN
    assert view.cooldown_ms == 60_000


def test_the_cooldown_stops_growing_at_the_ceiling():
    config = settings(circuit_max_cooldown_seconds=300)
    view = BreakerView(state=HALF_OPEN, probes=1, cooldown_ms=200_000)

    view = decide_record(view, ok=False, trip_needed=False, now_ms=1000, settings=config)

    assert view.cooldown_ms == 300_000


def test_a_closed_breaker_resets_the_cooldown_to_the_configured_value():
    config = settings(circuit_recovery_timeout_seconds=30, circuit_half_open_successes=1)
    view = BreakerView(state=HALF_OPEN, probes=1, successes=0, cooldown_ms=240_000)

    view = decide_record(view, ok=True, trip_needed=False, now_ms=1000, settings=config)

    assert view.state == CLOSED
    assert view.cooldown_ms == 30_000
