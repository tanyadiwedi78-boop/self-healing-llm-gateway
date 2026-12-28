"""The per provider health window.

One sample per call: when it happened, whether it worked, how long it took, and
which error it was. Health is always read over the last N seconds, so a provider
that failed ten minutes ago is not punished for it, and one that recovered ten
seconds ago is not still guilty.
"""

from dataclasses import dataclass, field

from app.core.config import Settings


@dataclass
class Sample:
    ts_ms: int
    ok: bool
    latency_ms: float
    error_type: str = ""


@dataclass
class HealthSnapshot:
    provider: str
    samples: int = 0
    errors: int = 0
    error_rate: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    error_counts: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "provider": self.provider,
            "samples": self.samples,
            "errors": self.errors,
            "error_rate": round(self.error_rate, 4),
            "p50_ms": round(self.p50_ms, 1),
            "p95_ms": round(self.p95_ms, 1),
            "p99_ms": round(self.p99_ms, 1),
            "error_counts": self.error_counts,
        }


def percentile(sorted_values: list[float], fraction: float) -> float:
    # Nearest rank, which is accurate enough for a health window and cheap.
    if not sorted_values:
        return 0.0
    index = int(round(fraction * (len(sorted_values) - 1)))
    return sorted_values[index]


def build_snapshot(provider: str, samples: list[Sample]) -> HealthSnapshot:
    if not samples:
        return HealthSnapshot(provider=provider)

    errors = 0
    counts = {}
    latencies = []

    for sample in samples:
        latencies.append(sample.latency_ms)
        if sample.ok:
            continue
        errors += 1
        counts[sample.error_type] = counts.get(sample.error_type, 0) + 1

    latencies.sort()
    total = len(samples)

    return HealthSnapshot(
        provider=provider,
        samples=total,
        errors=errors,
        error_rate=errors / total,
        p50_ms=percentile(latencies, 0.50),
        p95_ms=percentile(latencies, 0.95),
        p99_ms=percentile(latencies, 0.99),
        error_counts=counts,
    )


def should_trip(snapshot: HealthSnapshot, settings: Settings) -> tuple[bool, str]:
    """Decide whether this window says the provider should stop getting traffic.

    Two separate failures, two separate reasons: too many errors, or answers so
    slow that the request deadline is gone before the provider replies.
    """
    if snapshot.samples < settings.health_min_samples:
        # One failed request out of one is not a provider outage.
        return False, "too_few_samples"

    if snapshot.error_rate > settings.error_rate_threshold:
        return True, "error_rate"

    if snapshot.p95_ms > settings.p95_latency_threshold_ms:
        return True, "p95_latency"

    return False, "healthy"


def is_healthy(snapshot: HealthSnapshot, settings: Settings) -> bool:
    tripped, _ = should_trip(snapshot, settings)
    return not tripped
