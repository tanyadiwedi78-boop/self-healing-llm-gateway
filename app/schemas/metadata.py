from typing import Literal

from pydantic import BaseModel, Field


class RequestMetadata(BaseModel):
    """Require metadata on every request: tenant, feature, and request id."""

    
    tenant_id: str


    feature: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")

    request_id: str = Field(min_length=1, max_length=64)

    # "interactive": a user is waiting, so fail fast.
    # "deferrable": can wait, so it may be queued and retried later (Phase 4).
    request_class: Literal["interactive", "deferrable"] = "interactive"

    # Optional. Phase 4 needs it so a retried request cannot run its side effect twice.
    idempotency_key: str | None = Field(default=None, max_length=64)

    # How long this request may take in total, retries and fallback included.
    # The caller may shorten it with X-Deadline-Ms; the gateway default applies
    # when the header is absent.
    deadline_ms: int = Field(default=15_000, ge=100, le=120_000)

    # Send the same request to two providers and take the first good answer.
    # Costs roughly twice as much for the requests that use it, so it is opt in.
    hedge: bool = False

    # From the tenant, never from a header. None means no limit.
    budget_usd: float | None = None
