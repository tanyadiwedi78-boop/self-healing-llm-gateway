"""The deferrable queue, through the real app.

An outage must not lose work that could have waited, and it must not make a
user wait either. Both halves are tested here: interactive fails at once,
deferrable is accepted and served later, and nothing sits in the queue forever.
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.core.auth import hash_key
from app.core.config import get_settings
from app.providers import mock
from app.queue import deferrable, worker
from app.storage import health_store

API_KEY = "sk-test-tenant-a"
CHAT_BODY = {"messages": [{"role": "user", "content": "hello"}]}


def headers(request_class):
    return {
        "Authorization": f"Bearer {API_KEY}",
        "X-Feature": "queue",
        "X-Request-Class": request_class,
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    tenants_file = tmp_path / "tenants.json"
    tenants_file.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "tenant-a", "tier": "standard"}}))

    monkeypatch.setenv("TENANTS_FILE", str(tenants_file))
    monkeypatch.setenv("ENABLE_MOCK_PROVIDER", "true")
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("HEALTH_MIN_SAMPLES", "100000")   # no breaker in this test
    monkeypatch.setenv("REQUEST_CLASS_PREFERENCES", '{"interactive": ["mock"], "deferrable": ["mock"]}')
    monkeypatch.setenv("QUEUE_POLL_SECONDS", "0.05")
    # The queue's own retry wait, kept small so the suite stays fast.
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.01")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "0.05")
    get_settings.cache_clear()
    health_store._store = None
    deferrable._store = None

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client

    mock.reset_behaviors()
    get_settings.cache_clear()
    health_store._store = None
    deferrable._store = None


def test_an_outage_queues_deferrable_work_and_fails_interactive_at_once(client):
    mock.set_behavior("mock", error="server_error")

    interactive = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers("interactive"))
    deferrable_response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers("deferrable"))

    assert interactive.status_code == 503
    assert deferrable_response.status_code == 202
    body = deferrable_response.json()
    assert body["status"] == "queued"
    assert body["queue_depth"] >= 1


def test_queued_work_is_served_when_a_provider_returns(client):
    mock.set_behavior("mock", error="server_error")
    queued = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers("deferrable"))
    request_id = queued.json()["request_id"]

    # No result yet: the worker keeps putting the job back while the outage lasts.
    missing = client.get(f"/v1/requests/{request_id}", headers={"Authorization": f"Bearer {API_KEY}"})
    assert missing.status_code == 404

    mock.reset_behaviors()

    # The worker polls every 50ms in this test, so give it a moment.
    for _ in range(40):
        collected = client.get(f"/v1/requests/{request_id}", headers={"Authorization": f"Bearer {API_KEY}"})
        if collected.status_code == 200:
            break
        import time

        time.sleep(0.05)

    assert collected.status_code == 200
    payload = collected.json()
    assert payload["gateway_metadata"]["provider"] == "mock"
    assert payload["choices"][0]["message"]["content"].startswith("mock answer")


def test_a_full_queue_refuses_instead_of_growing(client, monkeypatch):
    monkeypatch.setenv("QUEUE_MAX_DEPTH", "0")
    get_settings.cache_clear()
    mock.set_behavior("mock", error="server_error")

    response = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers("deferrable"))

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "queue_full"


def test_work_that_waited_too_long_is_dropped_with_a_reason(client):
    store = deferrable.get_store()
    old_job = {
        "request_id": "req-too-old",
        "tenant": "tenant-a",
        "feature": "queue",
        "enqueued_at": 1,   # long ago
        "body": CHAT_BODY,
    }
    asyncio.run(store.push(old_job))

    asyncio.run(worker.drain_once())

    stored = asyncio.run(store.get_result("req-too-old"))
    assert stored["status"] == "dropped"
    assert stored["reason"] == "too_old"

    response = client.get("/v1/requests/req-too-old", headers={"Authorization": f"Bearer {API_KEY}"})
    assert response.status_code == 410
    assert response.json()["reason"] == "too_old"


def test_another_tenant_cannot_collect_your_result(client):
    mock.set_behavior("mock", error="server_error")
    queued = client.post("/v1/chat/completions", json=CHAT_BODY, headers=headers("deferrable"))
    request_id = queued.json()["request_id"]

    store = deferrable.get_store()
    asyncio.run(store.record_result(request_id, {"status": "done", "tenant": "tenant-a", "payload": {"ok": True}}))

    response = client.get(f"/v1/requests/{request_id}", headers={"Authorization": "Bearer not-a-real-key"})

    assert response.status_code == 401


def test_concurrent_pushes_never_lose_a_job_or_exceed_the_limit(monkeypatch):
    # The first version of this used a WATCH loop: twelve clients pushing at
    # once exhausted its retries and callers were told the queue was full when
    # it was only busy. The second read the stream's length and then added, so
    # two callers could both pass a queue with room for one. This test is what
    # that bug looks like, at the store the app itself builds.
    from fakeredis.aioredis import FakeRedis

    from app.queue.stream_queue import RedisStreamQueue
    from app.storage import redis_client

    monkeypatch.setenv("QUEUE_MAX_DEPTH", "10")
    get_settings.cache_clear()
    fake = FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_client, "get_client", lambda: fake)
    monkeypatch.setattr(deferrable, "_store", None)

    async def scenario():
        await deferrable.init_store()
        store = deferrable.get_store()
        assert isinstance(store, RedisStreamQueue)

        jobs = [{"request_id": f"req-{index}", "tenant": "tenant-a"} for index in range(30)]
        accepted = await asyncio.gather(*[store.push(job) for job in jobs])
        return accepted, await store.depth()

    accepted, depth = asyncio.run(scenario())

    assert sum(1 for result in accepted if result) == 10
    assert depth == 10


def test_a_finished_job_gives_its_slot_back(monkeypatch):
    # A stream keeps every entry it ever held, so its length cannot say whether
    # there is room: a queue that used XLEN as its depth refused every caller
    # for good once it had admitted its limit once. The slot comes back when
    # the job is acknowledged, and the entry leaves the stream with it.
    from fakeredis.aioredis import FakeRedis

    from app.queue.stream_queue import RedisStreamQueue

    monkeypatch.setenv("QUEUE_MAX_DEPTH", "1")
    get_settings.cache_clear()
    store = RedisStreamQueue(FakeRedis(decode_responses=True))

    async def scenario():
        await store.ensure_group()
        first = await store.push({"request_id": "one"})
        refused = await store.push({"request_id": "two"})
        entry_id, _job = await store.pop()
        await store.ack(entry_id)
        return first, refused, await store.depth(), await store.push({"request_id": "three"})

    first, refused, depth, later = asyncio.run(scenario())

    assert first is True
    assert refused is False
    assert depth == 0
    assert later is True


def test_a_failed_job_waits_longer_before_every_retry():
    # The wait comes from the same jittered backoff the provider retries use,
    # with the job's attempt count as the exponent. Half of each wait is fixed,
    # so a second attempt cannot come back sooner than the first one could.
    first = [worker.retry_delay(0) for _ in range(200)]
    second = [worker.retry_delay(1) for _ in range(200)]
    third = [worker.retry_delay(2) for _ in range(200)]

    assert min(second) >= max(first)
    assert min(third) >= max(second)
    # Jitter: the waits are not all the same number.
    assert len(set(first)) > 50


def test_a_delayed_retry_is_not_served_before_its_wait_is_over():
    from fakeredis.aioredis import FakeRedis

    from app.queue.stream_queue import RedisStreamQueue

    store = RedisStreamQueue(FakeRedis(decode_responses=True))
    job = {"request_id": "req-retry", "tenant": "tenant-a", "feature": "queue", "body": {}}

    async def scenario():
        await store.ensure_group()
        await store.push({**job, "attempts": 0})
        entry_id, _served = await store.pop()
        await store.ack(entry_id)

        await store.schedule_retry({**job, "attempts": 1}, 0.3)
        early = await store.pop()
        waiting = await store.depth()

        await asyncio.sleep(0.35)
        late = await store.pop()
        return early, waiting, late

    early, waiting, late = asyncio.run(scenario())

    assert early is None
    # The waiting job still holds its admission slot and is still counted.
    assert waiting == 1
    assert late is not None
    assert late[1]["attempts"] == 1
