"""Where provider health and breaker state live.

Two implementations behind one small interface:

RedisStore  the real one. Shared by every worker, survives a restart, and every
            breaker change is one transaction, so two workers cannot both move
            the state at the same time.
MemoryStore the fallback. Used when Redis is unreachable so the gateway keeps
            serving instead of failing every request. It is honest about the
            cost: each worker then has its own view of provider health, and a
            restart forgets it. /health/ready says which one is in use.

Samples are stored as sorted set members, scored by time, so the window is a
range query and old samples fall out of it without a cleanup job.
"""

import logging
import time

from redis.exceptions import WatchError

from app.core.config import get_settings
from app.health.breaker import (
    CLOSED,
    BreakerView,
    as_fields,
    decide_acquire,
    decide_record,
    read_view,
)
from app.health.window import Sample, build_snapshot
from app.storage import redis_client

logger = logging.getLogger(__name__)

MAX_TRANSACTION_ATTEMPTS = 5


def now_ms() -> int:
    return int(time.time() * 1000)


def health_key(provider: str) -> str:
    return f"gw:health:{provider}"


def breaker_key(provider: str) -> str:
    return f"gw:breaker:{provider}"


def providers_key() -> str:
    # The set of providers we have ever recorded, so /health/ready does not
    # have to scan the keyspace with KEYS.
    return "gw:providers"


def encode(sample: Sample) -> str:
    flag = 1 if sample.ok else 0
    return f"{sample.ts_ms}:{flag}:{sample.latency_ms:.1f}:{sample.error_type}"


def decode(provider: str, member: str) -> Sample | None:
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


class MemoryStore:
    """Per process state. The fallback, and what the tests use without Redis."""

    backend = "memory"

    def __init__(self):
        self.settings = get_settings()
        self.samples = {}
        self.breakers = {}

    def _recent(self, provider: str) -> list[Sample]:
        cutoff = now_ms() - self.settings.health_window_seconds * 1000
        kept = [sample for sample in self.samples.get(provider, []) if sample.ts_ms >= cutoff]
        self.samples[provider] = kept
        return kept

    async def record(self, provider: str, sample: Sample) -> None:
        self.samples.setdefault(provider, []).append(sample)
        self._recent(provider)

    async def snapshot(self, provider: str):
        return build_snapshot(provider, self._recent(provider))

    def _view(self, provider: str) -> BreakerView:
        # A provider nobody has recorded yet starts closed, with the configured cooldown.
        return self.breakers.get(provider) or read_view({}, self.settings)

    async def breaker_acquire(self, provider: str) -> bool:
        view = self._view(provider)
        allowed, new_view = decide_acquire(view, now_ms(), self.settings)
        if new_view is not None:
            self.breakers[provider] = new_view
        return allowed

    async def breaker_record(self, provider: str, ok: bool, trip_needed: bool) -> BreakerView:
        view = self._view(provider)
        new_view = decide_record(view, ok, trip_needed, now_ms(), self.settings)
        if new_view is not None:
            self.breakers[provider] = new_view
            return new_view
        return view

    async def breaker_state(self, provider: str) -> str:
        return self._view(provider).state

    async def states(self) -> dict:
        return {provider: view.state for provider, view in self.breakers.items()}

    async def close(self) -> None:
        self.samples.clear()
        self.breakers.clear()


class RedisStore:
    """The real store. Shared state, atomic transitions, survives a restart."""

    backend = "redis"

    def __init__(self, client=None):
        self.settings = get_settings()
        self.client = client or redis_client.get_client()

    async def record(self, provider: str, sample: Sample) -> None:
        key = health_key(provider)
        cutoff = now_ms() - self.settings.health_window_seconds * 1000
        ttl_seconds = self.settings.health_window_seconds * 2

        async with self.client.pipeline(transaction=True) as pipe:
            pipe.zadd(key, {encode(sample): sample.ts_ms})
            pipe.zremrangebyscore(key, 0, cutoff)
            pipe.expire(key, ttl_seconds)
            pipe.sadd(providers_key(), provider)
            await pipe.execute()

    async def snapshot(self, provider: str):
        cutoff = now_ms() - self.settings.health_window_seconds * 1000
        members = await self.client.zrangebyscore(health_key(provider), cutoff, "+inf")

        samples = []
        for member in members:
            sample = decode(provider, member)
            if sample is not None:
                samples.append(sample)
        return build_snapshot(provider, samples)

    async def breaker_acquire(self, provider: str) -> bool:
        key = breaker_key(provider)
        allowed = False

        for _ in range(MAX_TRANSACTION_ATTEMPTS):
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hgetall(key)
                    view = read_view(raw, self.settings)
                    allowed, new_view = decide_acquire(view, now_ms(), self.settings)

                    if new_view is None:
                        await pipe.unwatch()
                        return allowed

                    pipe.multi()
                    pipe.hset(key, mapping=as_fields(new_view))
                    await pipe.execute()
                    return allowed
            except WatchError:
                # Another worker changed the state first. Read it again.
                continue

        logger.warning(f"breaker_acquire_contended provider={provider} decision=deny")
        return False

    async def breaker_record(self, provider: str, ok: bool, trip_needed: bool) -> BreakerView:
        key = breaker_key(provider)
        view = BreakerView()

        for _ in range(MAX_TRANSACTION_ATTEMPTS):
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hgetall(key)
                    view = read_view(raw, self.settings)
                    new_view = decide_record(view, ok, trip_needed, now_ms(), self.settings)

                    if new_view is None:
                        await pipe.unwatch()
                        return view

                    pipe.multi()
                    pipe.hset(key, mapping=as_fields(new_view))
                    await pipe.execute()
                    return new_view
            except WatchError:
                continue

        logger.warning(f"breaker_record_contended provider={provider}")
        return view

    async def breaker_state(self, provider: str) -> str:
        raw = await self.client.hgetall(breaker_key(provider))
        return read_view(raw, self.settings).state

    async def states(self) -> dict:
        # Only the providers we have recorded, which is the ones we have called.
        states = {}
        for provider in await self.client.smembers(providers_key()):
            states[provider] = await self.breaker_state(provider)
        return states

    async def close(self) -> None:
        await redis_client.disconnect()


_store = None


async def init_store() -> None:
    """Pick the store once, at startup, and say which one is in use."""
    global _store

    connected = await redis_client.connect()
    if not connected:
        logger.warning("health_store=memory reason=redis_unavailable")
        _store = MemoryStore()
        return

    logger.info("health_store=redis")
    _store = RedisStore()


def get_store():
    global _store

    if _store is None:
        # No lifespan ran (a test, or a script). Behave, but say so.
        logger.warning("health_store=memory reason=store_not_initialised")
        _store = MemoryStore()
    return _store


async def close_store() -> None:
    global _store

    if _store is not None:
        await _store.close()
    _store = None


def is_closed(state: str) -> bool:
    return state == CLOSED
