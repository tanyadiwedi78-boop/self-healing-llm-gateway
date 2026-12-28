"""Both stores, including the Redis one, against a fake server.

The point of these tests is the property the gateway depends on: state a second
worker sees, and a window that forgets old samples by itself.
"""

import asyncio

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import get_settings
from app.health.window import Sample
from app.storage.health_state import breaker_key, now_ms
from app.storage.memory_store import MemoryHealthStore
from app.storage.redis_store import RedisHealthStore


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch):
    monkeypatch.setenv("HEALTH_WINDOW_SECONDS", "60")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "10")
    monkeypatch.setenv("CIRCUIT_RECOVERY_TIMEOUT_SECONDS", "30")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def memory_store():
    return MemoryHealthStore()


def redis_store():
    return RedisHealthStore(FakeRedis(decode_responses=True))


@pytest.mark.parametrize("make_store", [memory_store, redis_store])
def test_a_sample_lands_in_the_window(make_store):
    store = make_store()
    asyncio.run(store.record("gemini", Sample(ts_ms=now_ms(), ok=True, latency_ms=120.0)))

    snapshot = asyncio.run(store.snapshot("gemini"))

    assert snapshot.samples == 1
    assert snapshot.errors == 0
    assert snapshot.p50_ms == 120.0


@pytest.mark.parametrize("make_store", [memory_store, redis_store])
def test_an_old_sample_falls_out_of_the_window(make_store):
    store = make_store()
    old = now_ms() - 61_000
    asyncio.run(store.record("gemini", Sample(ts_ms=old, ok=False, latency_ms=10.0, error_type="timeout")))

    snapshot = asyncio.run(store.snapshot("gemini"))

    assert snapshot.samples == 0


@pytest.mark.parametrize("make_store", [memory_store, redis_store])
def test_errors_are_counted_by_type(make_store):
    store = make_store()

    async def record_both():
        await store.record("gemini", Sample(ts_ms=now_ms(), ok=False, latency_ms=10.0, error_type="timeout"))
        await store.record("gemini", Sample(ts_ms=now_ms(), ok=False, latency_ms=10.0, error_type="rate_limit"))

    asyncio.run(record_both())
    snapshot = asyncio.run(store.snapshot("gemini"))

    assert snapshot.error_counts == {"timeout": 1, "rate_limit": 1}
    assert snapshot.error_rate == 1.0


@pytest.mark.parametrize("make_store", [memory_store, redis_store])
def test_a_closed_breaker_allows_traffic(make_store):
    store = make_store()

    assert asyncio.run(store.breaker_acquire("gemini")) is True
    assert asyncio.run(store.breaker_state("gemini")) == "closed"


@pytest.mark.parametrize("make_store", [memory_store, redis_store])
def test_the_breaker_opens_and_then_refuses_traffic(make_store):
    store = make_store()
    asyncio.run(store.breaker_record("gemini", ok=False, trip_needed=True))

    assert asyncio.run(store.breaker_state("gemini")) == "open"
    assert asyncio.run(store.breaker_acquire("gemini")) is False


def test_a_second_worker_sees_the_same_open_breaker():
    # This is the property memory state cannot give, and the reason Redis is here.
    client = FakeRedis(decode_responses=True)
    first = RedisHealthStore(client)
    second = RedisHealthStore(client)

    asyncio.run(first.breaker_record("gemini", ok=False, trip_needed=True))

    assert asyncio.run(second.breaker_state("gemini")) == "open"
    assert asyncio.run(second.breaker_acquire("gemini")) is False


def test_a_restarted_process_still_sees_an_open_breaker():
    client = FakeRedis(decode_responses=True)

    asyncio.run(RedisHealthStore(client).breaker_record("gemini", ok=False, trip_needed=True))

    # A new store on the same Redis is what a restarted worker looks like.
    assert asyncio.run(RedisHealthStore(client).breaker_state("gemini")) == "open"


def test_two_workers_cannot_both_take_the_single_probe():
    client = FakeRedis(decode_responses=True)
    first = RedisHealthStore(client)
    second = RedisHealthStore(client)

    asyncio.run(first.breaker_record("gemini", ok=False, trip_needed=True))
    # Zero cooldown, so the probe is available immediately.
    asyncio.run(client.hset(breaker_key("gemini"), "cooldown_ms", 0))

    first_allowed = asyncio.run(first.breaker_acquire("gemini"))
    second_allowed = asyncio.run(second.breaker_acquire("gemini"))

    assert [first_allowed, second_allowed] == [True, False]


def test_an_unreachable_redis_falls_back_to_the_memory_store(monkeypatch):
    # The README says the gateway keeps serving with per process state when
    # Redis is down, and that /health/ready says so. This is that claim.
    import asyncio

    from app.health import tracker
    from app.storage import health_store, redis_client

    async def unreachable():
        return False

    monkeypatch.setattr(redis_client, "connect", unreachable)
    monkeypatch.setattr(health_store, "_store", None)

    asyncio.run(health_store.init_store())

    assert isinstance(health_store.get_store(), MemoryHealthStore)
    assert asyncio.run(tracker.summary())["store"] == "memory"
