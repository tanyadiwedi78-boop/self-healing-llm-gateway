"""The queue for deferrable work.

Interactive traffic fails fast, because a user is waiting. Deferrable work is
the opposite: when every provider is down, throwing the request away is the
wrong answer, so it goes on a queue and is tried again when a provider comes
back.

Three limits keep the queue from becoming its own outage: a maximum depth, a
maximum age so stale work is dropped with a reason instead of served late, and
a single drain loop that never hammers a provider that is still down.
"""

import logging
import time

from app.core.config import get_settings
from app.queue.stream_queue import RedisStreamQueue
from app.storage import redis_client

logger = logging.getLogger(__name__)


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

    async def pop(self) -> dict | None:
        if not self.jobs:
            return None
        return self.jobs.pop(0)

    async def depth(self) -> int:
        return len(self.jobs)

    async def reconcile(self) -> int:
        # Nothing to reconcile: the list is the count.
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


_store = None


async def init_store() -> None:
    global _store

    if redis_client.get_client() is None:
        logger.info("queue_store=memory")
        _store = MemoryQueue()
        return

    logger.info("queue_store=redis-stream")
    _store = RedisStreamQueue()
    # The list is the truth at startup; the admission counter follows it.
    await _store.reconcile()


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
        # How many times the queue has already tried to serve this job. It
        # travels with the job because a retry is a new stream entry.
        "attempts": 0,
        "body": body.model_dump(mode="json"),
    }


def is_expired(job: dict) -> bool:
    age = time.time() - job.get("enqueued_at", 0)
    return age > get_settings().queue_max_age_seconds
