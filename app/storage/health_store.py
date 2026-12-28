"""Which health store this process uses.

One decision, made once at startup: Redis when it answers, the in process store
when it does not. Everything above this module just calls get_store().
"""

import logging

from app.storage import redis_client
from app.storage.memory_store import MemoryHealthStore
from app.storage.redis_store import RedisHealthStore

logger = logging.getLogger(__name__)

_store = None


async def init_store() -> None:
    global _store

    connected = await redis_client.connect()
    if not connected:
        logger.warning("health_store=memory reason=redis_unavailable")
        _store = MemoryHealthStore()
        return

    logger.info("health_store=redis")
    _store = RedisHealthStore()


def get_store():
    global _store

    if _store is None:
        # No lifespan ran (a test, or a script). Behave, but say so.
        logger.warning("health_store=memory reason=store_not_initialised")
        _store = MemoryHealthStore()
    return _store


async def close_store() -> None:
    global _store

    if _store is not None:
        await _store.close()
    _store = None
