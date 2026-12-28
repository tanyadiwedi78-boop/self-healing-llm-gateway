"""One pooled Redis client for the whole process.

The pool is built once in the FastAPI lifespan and closed on shutdown. Opening
a connection per request is the classic way to leak sockets the moment two
clients send traffic at the same time.
"""

import logging

import redis.asyncio as redis

from app.core.config import get_settings

logger = logging.getLogger(__name__)

_client = None


def get_client():
    return _client


async def connect() -> bool:
    """Build the pool and prove it works. False means run without Redis."""
    global _client

    settings = get_settings()
    pool = redis.ConnectionPool.from_url(
        settings.redis_url,
        max_connections=settings.redis_max_connections,
        decode_responses=True,
    )
    client = redis.Redis(connection_pool=pool)

    try:
        await client.ping()
    except Exception as error:
        logger.warning(f"redis_unavailable url={settings.redis_url} reason={error}")
        await client.aclose()
        _client = None
        return False

    _client = client
    logger.info(f"redis_connected max_connections={settings.redis_max_connections}")
    return True


async def disconnect() -> None:
    global _client

    if _client is None:
        return
    await _client.aclose()
    _client = None
    logger.info("redis_disconnected")
