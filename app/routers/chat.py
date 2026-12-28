from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.auth import TenantContext, get_tenant
from app.core.config import get_settings
from app.core.exceptions import (
    AllProvidersFailedError,
    GatewayError,
    IdempotencyConflictError,
    IdempotencyKeyReusedError,
    InvalidRequestError,
    NotFoundError,
    QueueFullError,
    RequestTooLargeError,
)
from app.middleware.auth import get_metadata
from app.observability import metrics
from app.queue import deferrable
from app.schemas.metadata import RequestMetadata
from app.schemas.requests import ChatRequest
from app.services import gateway_service
from app.services.gateway_service import handle_chat
from app.services import stream_service
from app.storage import idempotency

router = APIRouter(prefix="/v1")


def check_size(body):
    settings = get_settings()

    if len(body.messages) > settings.max_messages:
        raise RequestTooLargeError(f"Too many messages (max {settings.max_messages}).")

    # A tool message may carry no text at all, only the result of a call.
    total_chars = sum(len(message.content or "") for message in body.messages)
    if total_chars > settings.max_request_chars:
        raise RequestTooLargeError(f"Request too large (max {settings.max_request_chars} characters).")


async def run_request(body, meta):
    """Answer one request. Returns (status, payload, headers)."""

    try:
        result = await handle_chat(body, meta)
    except AllProvidersFailedError:
        # Interactive callers get the failure now. Deferrable work can wait for
        # a provider to come back, so it goes on the queue instead of being lost.
        if meta.request_class != "deferrable":
            raise
        if not get_settings().queue_enabled:
            raise

        job = deferrable.build_job(body, meta)
        accepted = await deferrable.get_store().push(job)
        if not accepted:
            raise QueueFullError("The deferrable queue is full. Try again later.")

        metrics.record_queue_enqueued()
        depth = await deferrable.get_store().depth()
        metrics.set_queue_depth(depth)
        return 202, {"status": "queued", "request_id": meta.request_id, "queue_depth": depth}, {}

    payload = result.model_dump(mode="json")
    return 200, payload, {"X-Gateway-Provider": result.gateway_metadata.provider}


async def with_idempotency(body, meta):
    store = idempotency.get_store()
    body_fingerprint = idempotency.fingerprint(body)
    claim = await store.claim(meta.tenant_id, meta.idempotency_key, body_fingerprint)

    if claim.state == "conflict":
        raise IdempotencyConflictError(
            "A request with this Idempotency-Key is still in flight."
        )

    if claim.state == "mismatch":
        raise IdempotencyKeyReusedError(
            "This Idempotency-Key was used with a different request body."
        )

    if claim.state == "replay":
        metrics.record_idempotent_replay()
        headers = {"X-Idempotency-Replay": "true"}
        return JSONResponse(status_code=claim.status, content=claim.body, headers=headers)

    # The claim is ours, so nothing else can be sent for this key right now.
    try:
        status, payload, headers = await run_request(body, meta)
    except GatewayError:
        # Nothing worth replaying happened, so free the key for a real retry.
        await store.release(meta.tenant_id, meta.idempotency_key)
        raise

    await store.finish(meta.tenant_id, meta.idempotency_key, status, payload)
    return JSONResponse(status_code=status, content=payload, headers=headers)


@router.post("/chat/completions")
async def chat_completions(
    body: ChatRequest,
    meta: RequestMetadata = Depends(get_metadata),
):
    check_size(body)

    if body.stream:
        return await stream_response(body, meta)

    if meta.idempotency_key:
        return await with_idempotency(body, meta)

    status, payload, headers = await run_request(body, meta)
    return JSONResponse(status_code=status, content=payload, headers=headers)


async def stream_response(body, meta):
    # A stream cannot be stored and replayed, and a queued stream would have
    # nobody left to stream to, so both combinations are refused up front.
    if meta.idempotency_key:
        raise InvalidRequestError("An Idempotency-Key cannot be used with stream=true.")

    if meta.request_class != "interactive":
        raise InvalidRequestError("stream=true is only available for the interactive class.")

    # The budget is claimed here, before the response starts, so a refusal is a
    # 429 and not an error event inside a stream that already answered 200.
    settings = get_settings()
    providers = gateway_service.choose_providers(meta)
    max_tokens = min(body.max_tokens or settings.max_output_tokens, settings.max_output_tokens)
    reservation = (
        await gateway_service.reserve_budget(meta, body, providers[0], max_tokens)
        if providers
        else gateway_service.Reservation(meta.tenant_id, 0.0)
    )

    return StreamingResponse(
        stream_service.stream_chat(body, meta, reservation),
        media_type="text/event-stream",
        headers={"X-Request-Id": meta.request_id, "Cache-Control": "no-cache"},
    )


@router.get("/requests/{request_id}")
async def request_result(
    request_id: str,
    tenant: TenantContext = Depends(get_tenant),
):
    """Where a deferrable caller collects the answer it queued."""
    stored = await deferrable.get_store().get_result(request_id)

    # A key from another tenant must look exactly like a key that does not exist.
    if stored is None or stored.get("tenant") != tenant.tenant_id:
        raise NotFoundError("No result for that request id.")

    if stored["status"] == "dropped":
        return JSONResponse(
            status_code=410,
            content={"status": "dropped", "reason": stored["reason"]},
        )

    return JSONResponse(status_code=200, content=stored["payload"])
