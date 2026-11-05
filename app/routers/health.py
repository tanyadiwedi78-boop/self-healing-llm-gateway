from fastapi import APIRouter
from fastapi.responses import JSONResponse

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
    return {"status": "ready", "enabled_providers": len(enabled)}