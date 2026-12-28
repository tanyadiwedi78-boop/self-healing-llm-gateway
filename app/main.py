"""The application object.

Run it with: uvicorn app.main:app --reload

Everything this file does is wiring. The decisions live in the modules it
includes: routing in app/routers, provider choice and fallback in
app/services/gateway_service.py, provider calls in app/providers.
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from prometheus_client import make_asgi_app

from app.core.config import get_settings
from app.core.exceptions import GatewayError
from app.core.logging import setup_logging
from app.middleware.request_id import RequestIdMiddleware
from app.providers.registry import check_providers_ready, get_enabled_providers
from app.routers import chat, chaos, health
from app.queue import deferrable, worker
from app.storage import idempotency, spend
from app.storage.health_store import close_store, init_store

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging()
    logger.info(
        f"gateway_starting name={settings.app_name} version={settings.app_version} "
        f"environment={settings.environment}"
    )
    # One pooled connection for the process, and one store for health state.
    await init_store()
    idempotency.init_store()
    await deferrable.init_store()
    spend.init_store()

    stop_worker = asyncio.Event()
    worker_task = None
    if settings.queue_enabled:
        worker_task = asyncio.create_task(worker.run(stop_worker))

    try:
        check_providers_ready()
    except RuntimeError as error:
        # Start anyway, so /health/ready can explain why no request can be served.
        # A gateway that refuses to boot on a missing key is harder to diagnose
        # than one that boots and reports the reason.
        logger.warning(f"gateway_starting_without_providers reason={error}")
    yield

    if worker_task is not None:
        stop_worker.set()
        await worker_task
    deferrable.close_store()
    idempotency.close_store()
    spend.close_store()
    await close_store()
    logger.info("gateway_stopping")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="One service every model call goes through: provider choice, "
        "health, fallback, and per tenant cost.",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        lifespan=lifespan,
    )

    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(GatewayError)
    async def handle_gateway_error(request: Request, error: GatewayError) -> JSONResponse:
        # The one place our error classes become an OpenAI style body.
        # Without this, every GatewayError would surface as a plain 500.
        response = JSONResponse(status_code=error.http_status, content=error.to_dict())
        response.headers["X-Request-Id"] = getattr(request.state, "request_id", "-")
        return response

    app.include_router(chat.router)
    app.include_router(health.router)
    if settings.enable_chaos:
        app.include_router(chaos.router)

    # Prometheus scrapes this. It is the same series a chaos run is read from.
    app.mount("/metrics", make_asgi_app())

    @app.get("/", tags=["health"])
    async def root():
        return {
            "service": settings.app_name,
            "version": settings.app_version,
            "enabled_providers": len(get_enabled_providers()),
        }

    return app


app = create_app()
