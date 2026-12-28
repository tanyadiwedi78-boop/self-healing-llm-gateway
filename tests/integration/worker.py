"""One worker process for the multi-worker tests.

It is a separate process on purpose: two coroutines in one process can share a
dictionary and would prove nothing about Redis. Everything it touches is the
real store code the gateway uses.

    python tests/integration/worker.py budget --redis redis://... --amount 0.000011 --budget 0.000012 --tries 5
"""

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


async def connect():
    # The stores decide Redis vs memory by whether a client exists, and the
    # client only exists after an explicit connect.
    from app.storage import redis_client

    return await redis_client.connect()


async def budget(args):
    from app.core.config import get_settings
    from app.storage import spend

    get_settings.cache_clear()
    await connect()
    spend.init_store()
    store = spend.get_store()
    admitted = 0
    for _ in range(args.tries):
        ok, _total = await store.reserve("tenant-race", args.amount, args.budget)
        admitted += 1 if ok else 0
    return {"admitted": admitted, "spent": await store.get_spent("tenant-race"), "backend": store.backend}


async def idempotency(args):
    from app.core.config import get_settings
    from app.storage import idempotency

    get_settings.cache_clear()
    await connect()
    idempotency.init_store()
    store = idempotency.get_store()
    claim = await store.claim("tenant-race", "same-key", "fingerprint-1")
    return {"state": claim.state, "backend": store.backend}


async def breaker(args):
    from app.core.config import get_settings
    from app.storage import health_store

    get_settings.cache_clear()
    await health_store.init_store()
    store = health_store.get_store()
    allowed = await store.breaker_acquire("provider-x")
    return {"allowed": allowed, "backend": store.backend}


MODES = {"budget": budget, "idempotency": idempotency, "breaker": breaker}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("--redis", default=os.environ.get("REDIS_URL", ""))
    parser.add_argument("--amount", type=float, default=0.0)
    parser.add_argument("--budget", type=float, default=0.0)
    parser.add_argument("--tries", type=int, default=1)
    args = parser.parse_args()

    if args.redis:
        os.environ["REDIS_URL"] = args.redis

    print(json.dumps(asyncio.run(MODES[args.mode](args))))


if __name__ == "__main__":
    main()
