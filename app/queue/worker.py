"""The drain loop for deferrable work.

One job at a time. A job that still cannot be served is left unacknowledged, so
it stays in the group's pending list and comes back when another consumer claims
it; the old loop pushed it back to the front of a list, which is the thing that
lost jobs when a worker died.

A job may therefore be delivered more than once. That is safe because the job
carries its own key: the first delivery claims it, and a second delivery either
finds a finished result and replays it or finds the work still in flight and
leaves the entry alone.
"""

import asyncio
import logging

from app.core.config import get_settings
from app.core.exceptions import GatewayError
from app.observability import metrics
from app.queue import deferrable
from app.schemas.metadata import RequestMetadata
from app.schemas.requests import ChatRequest
from app.services import gateway_service

logger = logging.getLogger(__name__)


def split(entry):
    """(entry_id, job) from a stream queue, or (None, job) from the list one."""
    if entry is None:
        return None, None
    if isinstance(entry, tuple):
        return entry[0], entry[1]
    return None, entry


async def acknowledge(store, entry_id):
    if entry_id is not None and hasattr(store, "ack"):
        await store.ack(entry_id)


async def claim(store, job, takeover: bool = False):
    """True if this delivery may run the job, False if another one already has.

    A finished job's result is replayed to the caller, so the second delivery is
    not wasted; it just must not call a provider again. A redelivered entry is
    different: its previous owner held the lease and let it expire, so this
    consumer takes the claim over.
    """
    if not hasattr(store, "claim_job"):
        return True

    won = await store.claim_job(job["request_id"], {"state": "in_flight"}, takeover=takeover)
    if won:
        return True

    state = await store.job_state(job["request_id"])
    if state and state.get("state") == "done":
        await store.record_result(job["request_id"], state["result"])
        logger.info(f"queue_duplicate_replayed request_id={job['request_id']}")
        return False

    logger.info(f"queue_duplicate_in_flight request_id={job['request_id']}")
    return False


async def drain_once() -> int:
    """Serve one queued job. Returns 1 if a job was finished, 0 otherwise."""
    settings = get_settings()
    store = deferrable.get_store()
    entry = await store.pop()
    entry_id, job = split(entry)
    metrics.set_queue_depth(await store.depth())
    if job is None:
        return 0

    # A job that has been delivered too many times is not a slow job, it is a
    # poison job. It goes to the dead letter stream instead of looping forever.
    deliveries = 1
    if entry_id is not None and hasattr(store, "deliveries"):
        deliveries = await store.deliveries(entry_id)
        if deliveries > settings.queue_max_deliveries:
            await store.dead_letter(entry_id, job, "too_many_deliveries")
            metrics.record_queue_dropped("too_many_deliveries")
            await store.record_result(
                job["request_id"],
                {"status": "dropped", "reason": "too_many_deliveries", "tenant": job["tenant"]},
            )
            return 1

    if deferrable.is_expired(job):
        # Serving this now would answer a question nobody is waiting for.
        await store.record_result(
            job["request_id"],
            {"status": "dropped", "reason": "too_old", "tenant": job["tenant"]},
        )
        metrics.record_queue_dropped("too_old")
        await acknowledge(store, entry_id)
        logger.warning(f"queue_dropped request_id={job['request_id']} reason=too_old")
        return 1

    if not await claim(store, job, takeover=deliveries > 1):
        await acknowledge(store, entry_id)
        return 1

    meta = RequestMetadata(
        tenant_id=job["tenant"],
        feature=job["feature"],
        request_id=job["request_id"],
        request_class="deferrable",
    )
    body = ChatRequest(**job["body"])

    try:
        result = await gateway_service.handle_chat(body, meta)
    except GatewayError as error:
        # Still no provider. Leave the entry unacknowledged: it stays pending and
        # another consumer, or this one later, claims it again.
        logger.info(f"queue_still_waiting request_id={job['request_id']} reason={error.error_type}")
        return 0

    payload = {"status": "done", "tenant": job["tenant"], "payload": result.model_dump(mode="json")}
    if hasattr(store, "finish_job"):
        await store.finish_job(job["request_id"], {"state": "done", "result": payload})
    await store.record_result(job["request_id"], payload)
    await acknowledge(store, entry_id)
    metrics.record_queue_drained()
    logger.info(f"queue_served request_id={job['request_id']} provider={result.gateway_metadata.provider}")
    return 1


async def run(stop: asyncio.Event) -> None:
    settings = get_settings()
    logger.info(f"queue_worker_started poll_seconds={settings.queue_poll_seconds}")

    while not stop.is_set():
        try:
            await drain_once()
        except Exception:
            # A broken job must not stop the worker for every other tenant.
            logger.exception("queue_worker_error")

        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.queue_poll_seconds)
        except asyncio.TimeoutError:
            continue
