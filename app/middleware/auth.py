from fastapi import Depends, Request
from pydantic import ValidationError

from app.core.auth import TenantContext, get_tenant
from app.core.config import get_settings
from app.core.exceptions import InvalidMetadataError, InvalidRequestError, MissingMetadataError
from app.schemas.metadata import RequestMetadata

INVALID_MESSAGE = (
    "Invalid header. X-Feature: a-z, 0-9, - or _ (max 40 characters). "
    "X-Request-Class: interactive or deferrable. Idempotency-Key: max 64 characters. "
    "X-Deadline-Ms: 100 to 120000."
)

DEADLINE_HEADER = "X-Deadline-Ms"
HEDGE_HEADER = "X-Hedge"

TRUE_VALUES = {"on", "1", "true", "yes"}
FALSE_VALUES = {"off", "0", "false", "no", ""}


def read_deadline(request: Request) -> int:
    # No header means the gateway default. An unreadable value is rejected
    # rather than silently replaced, so a caller cannot think it set a budget
    # it did not set.
    raw = request.headers.get(DEADLINE_HEADER, "").strip()
    if not raw:
        return get_settings().request_deadline_ms
    try:
        return int(raw)
    except ValueError:
        raise InvalidMetadataError(INVALID_MESSAGE) from None


def read_hedge(request: Request) -> bool:
    """Whether the caller asked for this request to be hedged.

    An unreadable value is refused rather than treated as off, so a caller that
    asked for the tail-latency protection knows it did not get it.
    """
    raw = request.headers.get(HEDGE_HEADER, "").strip().lower()
    if raw in FALSE_VALUES:
        return False
    if raw in TRUE_VALUES:
        if not get_settings().hedge_enabled:
            raise InvalidRequestError(
                "Hedging is not enabled on this gateway. X-Hedge is accepted only when "
                "HEDGE_ENABLED is true, because it roughly doubles the provider cost of "
                "every request that uses it."
            )
        return True
    raise InvalidMetadataError(INVALID_MESSAGE)


def get_metadata(
    request: Request,
    tenant: TenantContext = Depends(get_tenant),
) -> RequestMetadata:
    feature = request.headers.get("X-Feature", "").strip()
    if not feature:
        raise MissingMetadataError("Header X-Feature is required.")

    request_class = request.headers.get("X-Request-Class", "interactive").strip().lower()
    idempotency_key = request.headers.get("Idempotency-Key") or None

    try:
        return RequestMetadata(
            tenant_id=tenant.tenant_id,   # from the key, never from a header
            feature=feature,
            request_id=getattr(request.state, "request_id", "-"),
            request_class=request_class,
            idempotency_key=idempotency_key,
            deadline_ms=read_deadline(request),
            budget_usd=tenant.budget_usd,
            hedge=read_hedge(request),
        )
    except ValidationError:
        raise InvalidMetadataError(INVALID_MESSAGE) from None
