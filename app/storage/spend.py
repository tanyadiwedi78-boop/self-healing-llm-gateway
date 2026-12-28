"""What each tenant has spent in the current budget period.

The budget is checked before a request is sent and the real cost is added after
it is answered, so a tenant cannot be refused after the money is already gone.
One request can overshoot the budget by its own cost, which is the price of not
reserving an estimate: a reservation needs a guess at the completion length, and
a wrong guess either refuses work that fits or lets work through that does not.

The period is fixed length, counted from the epoch, so every worker agrees on
where the window starts without storing one.
"""

import logging
import time

from app.core.config import get_settings
from app.storage import redis_client

logger = logging.getLogger(__name__)


def period_start(now: float | None = None) -> int:
    period = get_settings().budget_period_seconds
    moment = int(now if now is not None else time.time())
    return moment - (moment % period)


def spend_key(tenant: str, start: int) -> str:
    return f"gw:spend:{tenant}:{start}"


class MemorySpendStore:
    backend = "memory"

    def __init__(self):
        self.totals = {}   # (tenant, period_start) -> float

    async def get_spent(self, tenant: str) -> float:
        return self.totals.get((tenant, period_start()), 0.0)

    async def add_spend(self, tenant: str, cost_usd: float) -> float:
        key = (tenant, period_start())
        self.totals[key] = self.totals.get(key, 0.0) + cost_usd
        # Drop periods nobody can still be inside.
        for stale in [k for k in self.totals if k[1] != period_start()]:
            self.totals.pop(stale, None)
        return self.totals[key]

    async def close(self) -> None:
        self.totals.clear()


class RedisSpendStore:
    backend = "redis"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()

    async def get_spent(self, tenant: str) -> float:
        raw = await self.client.get(spend_key(tenant, period_start()))
        return float(raw) if raw is not None else 0.0

    async def add_spend(self, tenant: str, cost_usd: float) -> float:
        key = spend_key(tenant, period_start())
        # INCRBYFLOAT is atomic, so two workers cannot lose a charge.
        total = await self.client.incrbyfloat(key, cost_usd)
        await self.client.expire(key, get_settings().budget_period_seconds * 2)
        return float(total)

    async def close(self) -> None:
        return None


_store = None


def init_store() -> None:
    global _store

    if redis_client.get_client() is None:
        logger.info("spend_store=memory")
        _store = MemorySpendStore()
        return

    logger.info("spend_store=redis")
    _store = RedisSpendStore()


def get_store():
    global _store

    if _store is None:
        logger.warning("spend_store=memory reason=store_not_initialised")
        _store = MemorySpendStore()
    return _store


def close_store() -> None:
    global _store
    _store = None
