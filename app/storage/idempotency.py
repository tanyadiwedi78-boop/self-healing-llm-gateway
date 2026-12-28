"""Idempotency keys: one key, one effect, one stored answer.

A request that carries an Idempotency-Key claims that key before anything is
sent to a provider. While the claim is held, a second request with the same key
gets a 409 and never reaches a provider. When the first finishes, its response
is stored against the key, and a repeat returns that stored response with no
provider call at all.

The key is scoped to the tenant, so two tenants cannot collide, and it carries
a fingerprint of the body: the same key with a different body is a client bug
(422), not a replay of an answer to a different question.
"""

import hashlib
import json
import logging
import time

from app.core.config import get_settings
from app.storage import redis_client

logger = logging.getLogger(__name__)

IN_FLIGHT = "in_flight"


def idempotency_key(tenant: str, key: str) -> str:
    return f"gw:idem:{tenant}:{key}"


def fingerprint(body) -> str:
    # Canonical form, so key order and whitespace cannot change the answer.
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class Claim:
    """What the store says about this key right now."""

    def __init__(self, state, status=0, body=None):
        self.state = state        # "claimed", "replay", "conflict", "mismatch"
        self.status = status
        self.body = body


class MemoryIdempotencyStore:
    backend = "memory"

    def __init__(self):
        self.entries = {}    # (tenant, key) -> dict

    def _entry(self, tenant, key):
        entry = self.entries.get((tenant, key))
        if entry is None:
            return None
        if entry["expires_at"] <= time.time():
            self.entries.pop((tenant, key), None)
            return None
        return entry

    async def claim(self, tenant: str, key: str, body_fingerprint: str) -> Claim:
        entry = self._entry(tenant, key)

        if entry is not None and entry["state"] == IN_FLIGHT:
            return Claim("conflict")

        if entry is not None:
            if entry["fingerprint"] != body_fingerprint:
                return Claim("mismatch")
            return Claim("replay", entry["status"], entry["body"])

        self.entries[(tenant, key)] = {
            "state": IN_FLIGHT,
            "fingerprint": body_fingerprint,
            "status": 0,
            "body": None,
            "expires_at": time.time() + get_settings().idempotency_in_flight_ttl_seconds,
        }
        return Claim("claimed")

    async def finish(self, tenant: str, key: str, status: int, body: dict) -> None:
        entry = self._entry(tenant, key)
        if entry is None:
            return
        entry.update(
            state="done",
            status=status,
            body=body,
            expires_at=time.time() + get_settings().idempotency_ttl_seconds,
        )

    async def release(self, tenant: str, key: str) -> None:
        # A failed request had no answer worth replaying, so the key is free again.
        self.entries.pop((tenant, key), None)

    async def close(self) -> None:
        self.entries.clear()


class RedisIdempotencyStore:
    backend = "redis"

    def __init__(self, client=None):
        self.client = client or redis_client.get_client()

    async def claim(self, tenant: str, key: str, body_fingerprint: str) -> Claim:
        redis_key = idempotency_key(tenant, key)
        payload = json.dumps(
            {
                "state": IN_FLIGHT,
                "fingerprint": body_fingerprint,
                "status": 0,
                "body": None,
            }
        )

        # SET NX is the whole claim: exactly one caller can win it.
        won = await self.client.set(
            redis_key,
            payload,
            nx=True,
            ex=get_settings().idempotency_in_flight_ttl_seconds,
        )
        if won:
            return Claim("claimed")

        raw = await self.client.get(redis_key)
        if raw is None:
            # The claim expired between the two calls. Try once more.
            return await self.claim(tenant, key, body_fingerprint)

        entry = json.loads(raw)
        if entry["state"] == IN_FLIGHT:
            return Claim("conflict")
        if entry["fingerprint"] != body_fingerprint:
            return Claim("mismatch")
        return Claim("replay", entry["status"], entry["body"])

    async def finish(self, tenant: str, key: str, status: int, body: dict) -> None:
        redis_key = idempotency_key(tenant, key)
        raw = await self.client.get(redis_key)
        entry = json.loads(raw) if raw else {"fingerprint": None}

        entry.update(state="done", status=status, body=body)
        await self.client.set(redis_key, json.dumps(entry), ex=get_settings().idempotency_ttl_seconds)

    async def release(self, tenant: str, key: str) -> None:
        await self.client.delete(idempotency_key(tenant, key))

    async def close(self) -> None:
        return None


_store = None


def init_store() -> None:
    global _store

    if redis_client.get_client() is None:
        logger.info("idempotency_store=memory")
        _store = MemoryIdempotencyStore()
        return

    logger.info("idempotency_store=redis")
    _store = RedisIdempotencyStore()


def get_store():
    global _store

    if _store is None:
        logger.warning("idempotency_store=memory reason=store_not_initialised")
        _store = MemoryIdempotencyStore()
    return _store


def close_store() -> None:
    global _store
    _store = None
