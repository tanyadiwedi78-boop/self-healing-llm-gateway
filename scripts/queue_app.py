"""The app a queue-recovery test starts.

It wraps the mock provider so every provider call is counted in Redis, because
the assertion that matters is across processes: a re-delivered job must bill the
provider once, and only a shared counter can show that.

    MOCK_LATENCY_MS=30000 uvicorn queue_app:app --app-dir scripts --port 8096
"""

import os

import redis as redis_client

from app.providers import mock

LATENCY_MS = int(os.environ.get("MOCK_LATENCY_MS", "0"))
COUNTER_KEY = os.environ.get("PROVIDER_COUNTER_KEY", "test:provider_calls")
REDIS_PORT = int(os.environ.get("REDIS_PORT_FOR_COUNTER", "6379"))

counter = redis_client.Redis(port=REDIS_PORT)
real_call = mock.call_mock


async def counting_call(provider, request, timeout_seconds=None):
    counter.incr(COUNTER_KEY)
    return await real_call(provider, request, timeout_seconds)


mock.call_mock = counting_call
mock.set_behavior("mock", latency_ms=LATENCY_MS)

from app.main import app  # noqa: E402,F401
