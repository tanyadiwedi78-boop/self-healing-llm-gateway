from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.health import tracker
from app.providers.registry import get_enabled_providers

router = APIRouter(tags=["health"])


@router.get("/health")
async def health():
    # process is alive
    return {"status": "ok"}


@router.get("/health/ready")
async def ready():
    # ready only if at least one provider can answer
    enabled = get_enabled_providers()
    if not enabled:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "reason": "no enabled provider"},
        )

    # Provider names stay out of this body on purpose: the health endpoint is
    # not authenticated, and the names say which vendors the app depends on.
    state = await tracker.summary()

    return {
        "status": "ready",
        "enabled_providers": len(enabled),
        "store": state["store"],
        "open_breakers": state["open_breakers"],
    }
