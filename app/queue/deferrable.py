"""The queue for deferrable work.

Interactive traffic fails fast, because a user is waiting. Deferrable work is
the opposite: when every provider is down, throwing the request away is the
wrong answer, so it goes on a queue and is tried again when a provider comes
back.

Three limits keep the queue from becoming its own outage: a maximum depth, a
maximum age so stale work is dropped with a reason instead of served late, and
a single drain loop that never hammers a provider that is still down.
"""

import json
import logging
import time

from redis.exceptions import WatchError

from app.core.config import get_settings
from app.storage import redis_client

logger = logging.getLogger(__name__)

QUEUE_KEY = "gw:queue"
MAX_TRANSACTION_ATTEMPTS = 5


def result_key(request_id: str) -> str:
    return f"gw:result:{request_id}"


class MemoryQueue:
    backend = "memory"

    def __init__(self):
        self.jobs = []
        self.results = {}   # request_id -> (expires_at, payload)

    async def push(self, job: dict) -> bool:
        if len(self.jobs) >= get_settings().queue_max_depth:
            return False
        self.jobs.append(job)
        return True

    async def push_front(self, job: dict) -> None:
        self.jobs.insert(0, job)

    async def pop(self) -> dict | None:
        if not self.jobs:
            return None
        return self.jobs.pop(0)

    async def depth(self) -> int:
        return len(self.jobs)

    async def record_result(self, request_id: str, payload: dict) -> None:
        expires_at = time.time() + get_settings().queue_result_ttl_seconds
        self.results[request_id] = (expires_at, payload)

    async def get_result(self, request_id: str) -> dict | None:
        entry = self.results.get(request_id)
        if entry is None:
            return None
        expires_at, payload = entry
        if expires_at <= time.time():
            self.results.pop(request_id, None)
            return None
        return payload

    async def close(self) -> None:
        self.jobs.clear()
        self.results.clear()


class RedisQueue:
    backend = "redis"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()

    async def push(self, job: dict) -> bool:
        # WATCH keeps the depth check and the write in one transaction, so two
        # workers cannot both see room for the last slot.
        for _ in range(MAX_TRANSACTION_ATTEMPTS):
            try:
                async with self.client.pipeline(transaction=True) as pipe:
                    await pipe.watch(QUEUE_KEY)
                    depth = await pipe.llen(QUEUE_KEY)
                    if depth >= get_settings().queue_max_depth:
                        await pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.rpush(QUEUE_KEY, json.dumps(job))
                    await pipe.execute()
                    return True
            except WatchError:
                continue

        logger.warning("queue_push_contended")
        return False

    async def push_front(self, job: dict) -> None:
        await self.client.lpush(QUEUE_KEY, json.dumps(job))

    async def pop(self) -> dict | None:
        raw = await self.client.lpop(QUEUE_KEY)
        if raw is None:
            return None
        return json.loads(raw)

    async def depth(self) -> int:
        return await self.client.llen(QUEUE_KEY)

    async def record_result(self, request_id: str, payload: dict) -> None:
        await self.client.set(
            result_key(request_id),
            json.dumps(payload),
            ex=get_settings().queue_result_ttl_seconds,
        )

    async def get_result(self, request_id: str) -> dict | None:
        raw = await self.client.get(result_key(request_id))
        if raw is None:
            return None
        return json.loads(raw)

    async def close(self) -> None:
        return None


_store = None


def init_store() -> None:
    global _store

    if redis_client.get_client() is None:
        logger.info("queue_store=memory")
        _store = MemoryQueue()
        return

    logger.info("queue_store=redis")
    _store = RedisQueue()


def get_store():
    global _store

    if _store is None:
        logger.warning("queue_store=memory reason=store_not_initialised")
        _store = MemoryQueue()
    return _store


def close_store() -> None:
    global _store
    _store = None


def build_job(body, meta) -> dict:
    # Only what the request needs, so a later retry cannot pick up new defaults.
    return {
        "request_id": meta.request_id,
        "tenant": meta.tenant_id,
        "feature": meta.feature,
        "enqueued_at": int(time.time()),
        "body": body.model_dump(mode="json"),
    }


def is_expired(job: dict) -> bool:
    age = time.time() - job.get("enqueued_at", 0)
    return age > get_settings().queue_max_age_seconds
