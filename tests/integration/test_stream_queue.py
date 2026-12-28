"""The stream queue: a dead consumer's job comes back, and is not done twice.

A list queue lost the job with the worker. A stream keeps it pending, so another
consumer can claim it, and the per-job key stops a second delivery from billing
a second provider call.
"""

import asyncio
import os
import pathlib
import socket
import subprocess
import time

import pytest

pytestmark = pytest.mark.integration


def redis_binary():
    try:
        import redislite

        candidate = pathlib.Path(redislite.__file__).parent / "bin" / "redis-server"
        if candidate.exists():
            return str(candidate)
    except Exception:
        pass
    return os.environ.get("REDIS_SERVER_BIN")


@pytest.fixture
def redis_client():
    binary = redis_binary()
    if not binary:
        pytest.skip("no redis-server binary available")
    import redis
    import redis.asyncio as aioredis

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [binary, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    probe = redis.Redis(port=port)
    for _ in range(50):
        try:
            if probe.ping():
                break
        except Exception:
            time.sleep(0.1)
    yield aioredis.Redis(port=port)
    process.terminate()


def queue(client, consumer):
    from app.queue.stream_queue import RedisStreamQueue

    store = RedisStreamQueue(client)
    store.consumer = consumer
    return store


def test_a_dead_consumers_job_is_claimed_by_another_consumer(redis_client, monkeypatch):
    monkeypatch.setenv("QUEUE_CLAIM_IDLE_MS", "0")
    from app.core.config import get_settings

    get_settings.cache_clear()

    worker_a = queue(redis_client, "worker-a")
    worker_b = queue(redis_client, "worker-b")

    async def run():
        await worker_a.push({"request_id": "req-1", "tenant": "t", "feature": "f", "body": {}})
        taken = await worker_a.pop()
        assert taken is not None
        entry_id, job = taken
        # worker-a dies here: it never acknowledges.
        await asyncio.sleep(0.05)
        claimed = await worker_b.pop()
        return entry_id, job, claimed

    entry_id, job, claimed = asyncio.run(run())

    assert job["request_id"] == "req-1"
    assert claimed is not None
    assert claimed[0] == entry_id
    assert claimed[1]["request_id"] == "req-1"


def test_a_redelivered_job_does_not_call_the_provider_twice(redis_client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("QUEUE_CLAIM_IDLE_MS", "0")
    get_settings.cache_clear()

    worker_a = queue(redis_client, "worker-a")
    worker_b = queue(redis_client, "worker-b")
    calls = {"count": 0}

    async def handle(job, store):
        if not await store.claim_job(job["request_id"], {"state": "in_flight"}):
            state = await store.job_state(job["request_id"])
            if state and state.get("state") == "done":
                await store.record_result(job["request_id"], state["result"])
            return "already claimed"
        calls["count"] += 1
        result = {"status": "done", "payload": {"answer": "42"}}
        await store.finish_job(job["request_id"], {"state": "done", "result": result})
        await store.record_result(job["request_id"], result)
        return "done"

    async def run():
        await worker_a.push({"request_id": "req-2", "tenant": "t", "feature": "f", "body": {}})
        entry_a, job_a = await worker_a.pop()
        first = await handle(job_a, worker_a)
        await worker_a.ack(entry_a)
        # The same job is delivered a second time, as a stream may do.
        await worker_a.push(job_a)
        entry_b, job_b = await worker_a.pop()
        second = await handle(job_b, worker_b)
        await worker_a.ack(entry_b)
        return first, second

    first, second = asyncio.run(run())

    assert first == "done"
    assert second == "already claimed"
    assert calls["count"] == 1
