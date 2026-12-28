"""Health and breaker state held in the process.

This is the fallback, used when Redis is unreachable so the gateway keeps
serving instead of failing every request. It is honest about the cost: each
worker then has its own view of provider health, and a restart forgets it.
/health/ready says which store is in use.
"""

import logging

from app.core.config import get_settings
from app.health.breaker import BreakerView, as_fields, decide_acquire, decide_record, read_view
from app.health.window import Sample, build_snapshot
from app.storage.health_state import now_ms

logger = logging.getLogger(__name__)


class MemoryHealthStore:
    backend = "memory"

    def __init__(self):
        self.samples = {}
        self.breakers = {}

    def _recent(self, provider: str) -> list[Sample]:
        cutoff = now_ms() - get_settings().health_window_seconds * 1000
        kept = [sample for sample in self.samples.get(provider, []) if sample.ts_ms >= cutoff]
        self.samples[provider] = kept
        return kept

    def _view(self, provider: str) -> BreakerView:
        # A provider nobody has recorded yet starts closed, with the configured cooldown.
        return self.breakers.get(provider) or read_view({}, get_settings())

    async def record(self, provider: str, sample: Sample) -> None:
        self.samples.setdefault(provider, []).append(sample)
        self._recent(provider)

    async def snapshot(self, provider: str):
        return build_snapshot(provider, self._recent(provider))

    async def breaker_acquire(self, provider: str) -> bool:
        allowed, new_view = decide_acquire(self._view(provider), now_ms(), get_settings())
        if new_view is not None:
            self.breakers[provider] = new_view
        return allowed

    async def breaker_record(self, provider: str, ok: bool, trip_needed: bool) -> BreakerView:
        view = self._view(provider)
        new_view = decide_record(view, ok, trip_needed, now_ms(), get_settings())
        if new_view is None:
            return view
        self.breakers[provider] = new_view
        return new_view

    async def breaker_state(self, provider: str) -> str:
        return self._view(provider).state

    async def states(self) -> dict:
        return {provider: view.state for provider, view in self.breakers.items()}

    async def close(self) -> None:
        self.samples.clear()
        self.breakers.clear()
