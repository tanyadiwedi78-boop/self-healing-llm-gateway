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
from app.resilience import retry
from app.schemas.metadata import RequestMetadata
from app.schemas.requests import ChatRequest
from app.services import gateway_service

logger = logging.getLogger(__name__)


def retry_delay(attempts: int) -> float:
    """How long a failed job waits before its next attempt.

    The same jittered backoff the provider retries use, with the job's own
    attempt count as the exponent, so the second wait is longer than the first
    and two workers that failed together do not come back together. The cap
    keeps a long outage from parking work past its own maximum age.
    """
    settings = get_settings()
    return retry.backoff_seconds(
        attempts,
        settings.retry_base_delay_seconds,
        settings.retry_max_delay_seconds,
    )


def split(entry):
    """(entry_id, job) from a stream queue, or (None, job) from the in memory one."""
    if entry is None:
        return None, None
    if isinstance(entry, tuple):
        return entry[0], entry[1]
    return None, entry


async def acknowledge(store, entry_id):
    if entry_id is not None and hasattr(store, "ack"):
        await store.ack(entry_id)


async def give_up(store, entry_id, job, reason: str) -> None:
    """Stop trying: dead letter the entry, and tell the caller why."""
    await store.dead_letter(entry_id, job, reason)
    metrics.record_queue_dropped(reason)
    await store.record_result(
        job["request_id"],
        {"status": "dropped", "reason": reason, "tenant": job["tenant"]},
    )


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

    # A job that has been attempted too many times is not a slow job, it is a
    # poison job. It goes to the dead letter stream instead of looping forever.
    # The count travels in the job because a retry is re-added as a new entry,
    # which the stream counts as a first delivery; a stream delivery count above
    # one means a worker died holding the entry, so that attempt counts too.
    attempts = int(job.get("attempts", 0))
    deliveries = 1
    if entry_id is not None and hasattr(store, "deliveries"):
        deliveries = await store.deliveries(entry_id)
        attempts = max(attempts, deliveries - 1)
    if entry_id is not None and attempts >= settings.queue_max_deliveries:
        await give_up(store, entry_id, job, "too_many_deliveries")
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
        # Still no provider. The job is not lost: it goes back with a wait of its
        # own, longer after every attempt, instead of being retried on every poll.
        attempts += 1
        if entry_id is not None and attempts >= settings.queue_max_deliveries:
            await give_up(store, entry_id, job, "too_many_deliveries")
            return 1

        if not hasattr(store, "schedule_retry"):
            logger.info(f"queue_still_waiting request_id={job['request_id']} reason={error.error_type}")
            return 0

        job["attempts"] = attempts
        delay = retry_delay(attempts - 1)
        await store.schedule_retry(job, delay)
        # The claim goes back before the entry does, so a crash between the two
        # leaves a job whose next attempt can claim it rather than a dead one.
        await store.release_job(job["request_id"])
        await acknowledge(store, entry_id)
        logger.info(
            f"queue_retry_scheduled request_id={job['request_id']} attempt={attempts} "
            f"delay_ms={delay * 1000:.0f} error_type={error.error_type}"
        )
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
