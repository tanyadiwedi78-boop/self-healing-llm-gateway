"""Health and breaker state in Redis.

Shared by every worker, kept across a restart, and every breaker change is one
transaction, so two workers cannot both move the state at the same time.
Samples are sorted set members scored by time, so the window is a range query
and old samples fall out of it without a cleanup job.
"""

import logging

from redis.exceptions import WatchError

from app.core.config import get_settings
from app.health.breaker import (
    BreakerView,
    as_fields,
    decide_acquire,
    decide_record,
    read_view,
)
from app.health.window import Sample, build_snapshot
from app.storage import redis_client
from app.storage.health_state import (
    MAX_TRANSACTION_ATTEMPTS,
    breaker_key,
    decode,
    encode,
    health_key,
    now_ms,
    providers_key,
)

logger = logging.getLogger(__name__)


class RedisHealthStore:
    backend = "redis"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()

    async def record(self, provider: str, sample: Sample) -> None:
        key = health_key(provider)
        cutoff = now_ms() - get_settings().health_window_seconds * 1000
        ttl_seconds = get_settings().health_window_seconds * 2

        async with self.client.pipeline(transaction=True) as pipe:
            pipe.zadd(key, {encode(sample): sample.ts_ms})
            pipe.zremrangebyscore(key, 0, cutoff)
            pipe.expire(key, ttl_seconds)
            pipe.sadd(providers_key(), provider)
            await pipe.execute()

    async def snapshot(self, provider: str):
        cutoff = now_ms() - get_settings().health_window_seconds * 1000
        members = await self.client.zrangebyscore(health_key(provider), cutoff, "+inf")

        samples = []
        for member in members:
            sample = decode(member)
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
                    view = read_view(raw, get_settings())
                    allowed, new_view = decide_acquire(view, now_ms(), get_settings())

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
                    view = read_view(raw, get_settings())
                    new_view = decide_record(view, ok, trip_needed, now_ms(), get_settings())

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
        return read_view(raw, get_settings()).state

    async def states(self) -> dict:
        # Only the providers we have recorded, which is the ones we have called.
        states = {}
        for provider in await self.client.smembers(providers_key()):
            states[provider] = await self.breaker_state(provider)
        return states

    async def close(self) -> None:
        await redis_client.disconnect()
