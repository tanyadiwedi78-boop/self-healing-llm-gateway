"""The chaos endpoint, used to break a provider on purpose.

Behind ENABLE_CHAOS and behind the admin key: a public endpoint that can make
every provider fail is a denial of service with a friendly name.
"""

import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.core.auth import TenantContext, require_admin
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, InvalidRequestError
from app.providers import chaos

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chaos", tags=["chaos"])


class ChaosRule(BaseModel):
    provider: str
    error: str | None = None
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    fail_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    drop_after: int | None = Field(default=None, ge=0, le=10_000)


def check_enabled() -> None:
    if not get_settings().enable_chaos:
        raise ForbiddenError("Chaos is disabled. Set ENABLE_CHAOS=true to use it.")


@router.post("/inject")
async def inject(rule: ChaosRule, admin: TenantContext = Depends(require_admin)):
    check_enabled()
    try:
        applied = chaos.set_rule(
            rule.provider,
            error=rule.error,
            latency_ms=rule.latency_ms,
            fail_rate=rule.fail_rate,
            drop_after=rule.drop_after,
        )
    except ValueError as error:
        raise InvalidRequestError(str(error)) from None

    return {"applied": applied}


@router.post("/reset")
async def reset(admin: TenantContext = Depends(require_admin)):
    check_enabled()
    chaos.reset()
    return {"rules": chaos.current()}


@router.get("")
async def rules(admin: TenantContext = Depends(require_admin)):
    check_enabled()
    return {"rules": chaos.current()}
