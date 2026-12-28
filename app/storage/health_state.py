"""The names and encoding shared by both health stores.

Small on purpose: a key, a sample written as one string, and the clock. Both
stores must agree on all three, so they live here rather than in either one.
"""

import time

from app.health.window import Sample

MAX_TRANSACTION_ATTEMPTS = 5


def now_ms() -> int:
    return int(time.time() * 1000)


def provider_key(provider) -> str:
    """The identity health and breaker state are kept under.

    A provider name alone is too coarse: one model can be rate limited or
    retired while another model on the same account is healthy, and a breaker
    keyed by name would take the good model down with the bad one. So the key is
    provider and model. A plain string is passed through, which keeps the store
    usable from a test or a script without building a Provider.
    """
    if isinstance(provider, str):
        return provider
    return f"{provider.name}:{provider.model}"


def health_key(provider: str) -> str:
    return f"gw:health:{provider}"


def breaker_key(provider: str) -> str:
    return f"gw:breaker:{provider}"


def providers_key() -> str:
    # The set of providers we have ever recorded, so /health/ready does not
    # have to scan the keyspace with KEYS.
    return "gw:providers"


def encode(sample: Sample) -> str:
    # One sorted set member per sample: time:ok:latency:error_type
    flag = 1 if sample.ok else 0
    return f"{sample.ts_ms}:{flag}:{sample.latency_ms:.1f}:{sample.error_type}"


def decode(member: str) -> Sample | None:
    parts = member.split(":", 3)
    if len(parts) != 4:
        return None
    try:
        return Sample(
            ts_ms=int(parts[0]),
            ok=parts[1] == "1",
            latency_ms=float(parts[2]),
            error_type=parts[3],
        )
    except ValueError:
        return None
