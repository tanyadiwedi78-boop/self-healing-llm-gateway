import pytest

from app.core.config import Settings
from app.health.window import Sample, build_snapshot, percentile, should_trip


def settings(**overrides):
    base = Settings()
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


def make_samples(ok_count, error_count, latency_ms=100.0, error_type="server_error"):
    samples = []
    for index in range(ok_count):
        samples.append(Sample(ts_ms=index, ok=True, latency_ms=latency_ms))
    for index in range(error_count):
        samples.append(Sample(ts_ms=index, ok=False, latency_ms=latency_ms, error_type=error_type))
    return samples


def test_percentile_of_an_empty_list_is_zero():
    assert percentile([], 0.95) == 0.0


def test_percentile_returns_a_value_from_the_list():
    values = [10.0, 20.0, 30.0, 40.0, 50.0]

    assert percentile(values, 0.50) == 30.0
    assert percentile(values, 0.95) == 50.0
    assert percentile(values, 0.0) == 10.0


def test_snapshot_counts_errors_and_latency():
    snapshot = build_snapshot("gemini", make_samples(8, 2, latency_ms=250.0))

    assert snapshot.samples == 10
    assert snapshot.errors == 2
    assert snapshot.error_rate == 0.2
    assert snapshot.p50_ms == 250.0
    assert snapshot.error_counts == {"server_error": 2}


def test_snapshot_of_no_samples_is_empty():
    snapshot = build_snapshot("gemini", [])

    assert snapshot.samples == 0
    assert snapshot.error_rate == 0.0
    assert snapshot.p95_ms == 0.0


def test_one_failure_is_not_an_outage():
    # Below the minimum sample count, error rate alone cannot trip the breaker.
    snapshot = build_snapshot("gemini", make_samples(0, 1))
    tripped, reason = should_trip(snapshot, settings(health_min_samples=10))

    assert tripped is False
    assert reason == "too_few_samples"


def test_error_rate_over_the_threshold_trips():
    snapshot = build_snapshot("gemini", make_samples(6, 4))
    tripped, reason = should_trip(snapshot, settings(health_min_samples=10, error_rate_threshold=0.30))

    assert tripped is True
    assert reason == "error_rate"


def test_error_rate_under_the_threshold_does_not_trip():
    snapshot = build_snapshot("gemini", make_samples(8, 2))
    tripped, reason = should_trip(snapshot, settings(health_min_samples=10, error_rate_threshold=0.30))

    assert tripped is False
    assert reason == "healthy"


def test_slow_answers_trip_even_without_errors():
    # The provider is answering every time, just too slowly to be useful.
    snapshot = build_snapshot("gemini", make_samples(10, 0, latency_ms=5000.0))
    tripped, reason = should_trip(
        snapshot,
        settings(health_min_samples=10, error_rate_threshold=0.30, p95_latency_threshold_ms=3000),
    )

    assert tripped is True
    assert reason == "p95_latency"
