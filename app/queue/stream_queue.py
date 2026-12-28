"""A Redis Stream queue that survives a dead consumer.

The list queue lost a job when a worker died after taking it. A stream keeps
every taken entry in the group's pending list until it is acknowledged, so a
consumer that dies holding one leaves it recoverable: another consumer's
XAUTOCLAIM picks it up after an idle threshold, and the delivery count is what
stops a poison job from being reclaimed forever.

See docs/queue-at-least-once.md for the idempotency decision this depends on.
"""

import json
import logging
import os
import socket
import time

from app.core.config import get_settings
from app.storage import redis_client

logger = logging.getLogger(__name__)

STREAM_KEY = "gw:queue:stream"
DEAD_KEY = "gw:queue:dead"
# Jobs waiting for their next attempt, scored by the time that attempt is due.
# A stream cannot deliver an entry later than now, so the wait lives here.
DELAYED_KEY = "gw:queue:delayed"
GROUP = "gw-workers"
# The number of jobs admitted and not yet finished. It is the queue's real
# depth: a stream keeps every entry it ever held, so its own length counts
# finished work too and cannot decide whether there is room.
COUNT_KEY = "gw:queue:count"


def result_key(request_id: str) -> str:
    return f"gw:result:{request_id}"


def job_key(request_id: str) -> str:
    # One job, one effect, however many times it is delivered.
    return f"gw:job:{request_id}"


def field(fields: dict, name: str):
    """A stream field, whichever way the client hands the keys back."""
    return fields.get(name) or fields.get(name.encode())


def consumer_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class RedisStreamQueue:
    backend = "redis-stream"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()
        self.consumer = consumer_name()

    async def ensure_group(self) -> None:
        try:
            await self.client.xgroup_create(STREAM_KEY, GROUP, id="0", mkstream=True)
        except Exception as error:
            if "BUSYGROUP" not in str(error):
                raise

    async def push(self, job: dict) -> bool:
        # Admission is one INCR, which is atomic on its own: two callers cannot
        # both read a depth with room for one and both add. The counter is the
        # number of admitted jobs, not the stream's length, and a refused
        # caller gives its slot back at once.
        count = await self.client.incr(COUNT_KEY)
        if count > get_settings().queue_max_depth:
            await self.client.decr(COUNT_KEY)
            return False

        await self.client.xadd(STREAM_KEY, {"job": json.dumps(job)})
        return True

    async def pop(self) -> tuple[str, dict] | None:
        """Take one job: a new entry first, then one abandoned by a dead worker."""
        await self.ensure_group()
        await self.release_due()
        # Non-blocking on purpose: the worker loop owns the wait, and a blocked
        # XREADGROUP here would sit in front of the reclaim path below.
        entries = await self.client.xreadgroup(
            GROUP, self.consumer, {STREAM_KEY: ">"}, count=1
        )
        if entries:
            entry_id, entry_fields = entries[0][1][0]
            return entry_id, json.loads(field(entry_fields, "job"))

        # Nothing new. Take back an entry another consumer left pending.
        idle = get_settings().queue_claim_idle_ms
        claimed = await self.client.xautoclaim(
            STREAM_KEY, GROUP, self.consumer, min_idle_time=idle, start_id="0-0", count=1
        )
        if claimed and claimed[1]:
            entry_id, entry_fields = claimed[1][0]
            return entry_id, json.loads(field(entry_fields, "job"))
        return None

    async def deliveries(self, entry_id: str) -> int:
        pending = await self.client.xpending_range(STREAM_KEY, GROUP, entry_id, entry_id, 1)
        return int(pending[0]["times_delivered"]) if pending else 1

    async def ack(self, entry_id: str) -> None:
        # The entry is finished, so it leaves the stream as well as the pending
        # list, and its admission slot goes back. Only the consumer whose XACK
        # removed it releases the slot: a duplicate delivery acknowledges an
        # entry another consumer already finished, and that must not count twice.
        removed = await self.client.xack(STREAM_KEY, GROUP, entry_id)
        if not removed:
            return

        await self.client.xdel(STREAM_KEY, entry_id)
        left = await self.client.decr(COUNT_KEY)
        if left < 0:
            # The counter drifted (a crash between INCR and XADD). Clamp it.
            await self.client.set(COUNT_KEY, 0)

    async def dead_letter(self, entry_id: str, job: dict, reason: str) -> None:
        await self.client.xadd(
            DEAD_KEY,
            {"job": json.dumps(job), "reason": reason, "at": str(int(time.time()))},
        )
        await self.ack(entry_id)
        logger.warning(f"queue_dead_lettered request_id={job.get('request_id')} reason={reason}")

    async def schedule_retry(self, job: dict, delay_seconds: float) -> float:
        """Hold a job until its next attempt is due, and return that time."""
        due_at = time.time() + delay_seconds
        await self.client.zadd(DELAYED_KEY, {json.dumps(job): due_at})
        return due_at

    async def release_due(self) -> int:
        """Move every delayed job whose wait is over back into the stream."""
        due = await self.client.zrangebyscore(DELAYED_KEY, 0, time.time())
        released = 0
        for raw in due:
            # Removing the member is the lock: two consumers can see the same due
            # job, and only the one whose ZREM removed it may add it back.
            if await self.client.zrem(DELAYED_KEY, raw):
                await self.client.xadd(STREAM_KEY, {"job": raw})
                released += 1
        return released

    async def claim_job(self, request_id: str, payload: dict, takeover: bool = False) -> bool:
        """Claim this job's effect. False means somebody already has it.

        A redelivered entry is a lease that expired: the consumer that held it
        did not acknowledge it within the claim window, so this consumer takes
        the claim over instead of waiting for a dead worker's key to expire.
        """
        won = await self.client.set(
            job_key(request_id),
            json.dumps(payload),
            nx=not takeover,
            ex=get_settings().idempotency_ttl_seconds,
        )
        return bool(won)

    async def job_state(self, request_id: str) -> dict | None:
        raw = await self.client.get(job_key(request_id))
        return json.loads(raw) if raw else None

    async def release_job(self, request_id: str) -> None:
        """Give up a job's claim, so its next attempt can take it."""
        await self.client.delete(job_key(request_id))

    async def finish_job(self, request_id: str, payload: dict) -> None:
        await self.client.set(
            job_key(request_id),
            json.dumps(payload),
            ex=get_settings().idempotency_ttl_seconds,
        )

    async def depth(self) -> int:
        waiting = await self.client.xlen(STREAM_KEY)
        delayed = await self.client.zcard(DELAYED_KEY)
        return waiting + delayed

    async def reconcile(self) -> int:
        # Called at startup: the work still held is the truth, and the admission
        # counter follows it.
        depth = await self.depth()
        await self.client.set(COUNT_KEY, depth)
        return depth

    async def record_result(self, request_id: str, payload: dict) -> None:
        await self.client.set(
            result_key(request_id),
            json.dumps(payload),
            ex=get_settings().queue_result_ttl_seconds,
        )

    async def get_result(self, request_id: str) -> dict | None:
        raw = await self.client.get(result_key(request_id))
        return json.loads(raw) if raw else None

    async def close(self) -> None:
        return None
