"""The drain loop for deferrable work.

One job at a time, and a job that still cannot be served goes back to the front
of the queue instead of spinning. The loop waits on the stop event between
polls, so shutdown does not have to wait for a sleep to finish.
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


async def drain_once() -> int:
    """Serve one queued job. Returns 1 if a job was finished, 0 otherwise."""
    store = deferrable.get_store()
    job = await store.pop()
    metrics.set_queue_depth(await store.depth())
    if job is None:
        return 0

    if deferrable.is_expired(job):
        # Serving this now would answer a question nobody is waiting for.
        await store.record_result(
            job["request_id"],
            {"status": "dropped", "reason": "too_old", "tenant": job["tenant"]},
        )
        metrics.record_queue_dropped("too_old")
        logger.warning(f"queue_dropped request_id={job['request_id']} reason=too_old")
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
        # Still no provider. Put it back and wait for the next poll.
        await store.push_front(job)
        logger.info(f"queue_still_waiting request_id={job['request_id']} reason={error.error_type}")
        return 0

    await store.record_result(
        job["request_id"],
        {"status": "done", "tenant": job["tenant"], "payload": result.model_dump(mode="json")},
    )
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

    logger.info("queue_worker_stopped")
