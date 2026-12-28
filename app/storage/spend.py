"""What each tenant has spent in the current budget period.

The budget used to be checked before a request and charged after it, which is
two operations and therefore a race: two workers can both read a total that has
room for one request, both send it, and both charge afterwards. The tenant ends
up over budget and nobody did anything wrong locally.

So a request now *reserves* its worst case before it is sent, in one atomic
operation, and reconciles to the real cost when it finishes:

- the reserve is a Lua script, so the read of the total and the write are one
  step inside Redis and two workers cannot both pass a budget with room for one;
- the reservation is the estimated maximum cost of the request, prompt plus the
  completion cap, so a request that could overshoot the budget is refused rather
  than allowed to overshoot it;
- the difference is refunded when the answer arrives, so a tenant is charged
  what it actually used, not the worst case.

The cost of that safety is a conservative refusal: a request whose worst case
does not fit is refused even if its real cost would have. That is the honest
direction to be wrong in for a budget.

A request that dies between reserving and settling leaves its reservation in
place until the period ends. The alternative is a refund path that cannot tell a
crashed request from a slow one, which would hand back money still being spent.
"""

import logging
import time

from app.core.config import get_settings
from app.storage import redis_client

logger = logging.getLogger(__name__)

# KEYS[1] the period's total, ARGV[1] the amount to reserve, ARGV[2] the budget
# (0 means no limit), ARGV[3] the TTL in seconds. Returns {admitted, total after}.
RESERVE_SCRIPT = """
local key = KEYS[1]
local amount = tonumber(ARGV[1])
local budget = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local current = tonumber(redis.call('GET', key) or '0')
if budget > 0 and current + amount > budget then
  return {0, tostring(current)}
end
local after = redis.call('INCRBYFLOAT', key, amount)
redis.call('EXPIRE', key, ttl)
return {1, tostring(after)}
"""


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

    async def reserve(self, tenant: str, amount: float, budget: float) -> tuple[bool, float]:
        # One step, with no await between the read and the write, so nothing in
        # this process can interleave. Across processes this store is not used.
        key = (tenant, period_start())
        current = self.totals.get(key, 0.0)
        if budget and current + amount > budget:
            return False, current
        self.totals[key] = current + amount
        for stale in [item for item in self.totals if item[1] != period_start()]:
            self.totals.pop(stale, None)
        return True, self.totals[key]

    async def settle(self, tenant: str, reserved: float, actual: float) -> float:
        key = (tenant, period_start())
        self.totals[key] = self.totals.get(key, 0.0) + (actual - reserved)
        return self.totals[key]

    async def add_spend(self, tenant: str, cost_usd: float) -> float:
        return await self.settle(tenant, 0.0, cost_usd)

    async def close(self) -> None:
        self.totals.clear()


class RedisSpendStore:
    backend = "redis"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()
        self.reserve_script = self.client.register_script(RESERVE_SCRIPT)

    async def get_spent(self, tenant: str) -> float:
        raw = await self.client.get(spend_key(tenant, period_start()))
        return float(raw) if raw is not None else 0.0

    async def reserve(self, tenant: str, amount: float, budget: float) -> tuple[bool, float]:
        key = spend_key(tenant, period_start())
        admitted, total = await self.reserve_script(
            keys=[key],
            args=[amount, budget or 0, get_settings().budget_period_seconds * 2],
        )
        return bool(int(admitted)), float(total)

    async def settle(self, tenant: str, reserved: float, actual: float) -> float:
        key = spend_key(tenant, period_start())
        difference = actual - reserved
        if not difference:
            return await self.get_spent(tenant)
        # INCRBYFLOAT takes a negative value, so a refund is the same operation
        # as a charge and cannot lose a concurrent worker's update.
        total = await self.client.incrbyfloat(key, difference)
        return float(total)

    async def add_spend(self, tenant: str, cost_usd: float) -> float:
        return await self.settle(tenant, 0.0, cost_usd)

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
