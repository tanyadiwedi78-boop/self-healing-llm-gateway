"""The queue in the request path: a dead worker, and a job that comes back.

Two real gateway processes share one real Redis. The first takes a job and is
killed while holding it; the second must claim it, serve it, and answer the
caller's poll. A second job delivered twice must bill the provider once.
"""

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import pytest

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).resolve().parents[2]
API_KEY = "sk-queue-tenant"
TENANT = "queue-tenant"


def redis_binary():
    try:
        import redislite

        candidate = pathlib.Path(redislite.__file__).parent / "bin" / "redis-server"
        if candidate.exists():
            return str(candidate)
    except Exception:
        pass
    return os.environ.get("REDIS_SERVER_BIN")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def env():
    binary = redis_binary()
    if not binary:
        pytest.skip("no redis-server binary available")
    import redis

    redis_port = free_port()
    redis_process = subprocess.Popen(
        [binary, "--port", str(redis_port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    probe = redis.Redis(port=redis_port)
    for _ in range(50):
        try:
            if probe.ping():
                break
        except Exception:
            time.sleep(0.1)

    tenants = pathlib.Path(tempfile.mkdtemp()) / "tenants.json"
    from app.core.auth import hash_key

    tenants.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": TENANT, "budget_usd": 1.0}}))

    apps = []

    def start(latency_ms):
        port = free_port()
        env_vars = {
            **os.environ,
            "TENANTS_FILE": str(tenants),
            "ENABLE_MOCK_PROVIDER": "true",
            "REQUEST_CLASS_PREFERENCES": '{"interactive":["mock"],"deferrable":["mock"]}',
            "QUEUE_ENABLED": "true",
            "QUEUE_POLL_SECONDS": "0.2",
            "QUEUE_CLAIM_IDLE_MS": "500",
            "MAX_RETRIES": "0",
            "PROVIDER_TIMEOUT_SECONDS": "30",
            "REDIS_URL": f"redis://127.0.0.1:{redis_port}/0",
            "REDIS_PORT_FOR_COUNTER": str(redis_port),
            "MOCK_LATENCY_MS": str(latency_ms),
            "LOG_LEVEL": "WARNING",
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "queue_app:app", "--app-dir", "scripts",
             "--port", str(port), "--log-level", "warning"],
            cwd=str(ROOT), env=env_vars,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        apps.append(process)
        return process, port

    yield {"redis": probe, "start": start, "redis_port": redis_port}

    for process in apps:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
    redis_process.terminate()


def push_job(redis_port, request_id, body=None):
    import redis

    client = redis.Redis(port=redis_port)
    job = {
        "request_id": request_id,
        "tenant": TENANT,
        "feature": "queue",
        "enqueued_at": int(time.time()),
        "body": body or {"messages": [{"role": "user", "content": "hello"}]},
    }
    client.xadd("gw:queue:stream", {"job": json.dumps(job)})


def pending(redis_port):
    import redis

    client = redis.Redis(port=redis_port)
    info = client.xpending("gw:queue:stream", "gw-workers")
    return info["pending"]


def poll_result(port, request_id, timeout=25.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        response = httpx.get(
            f"http://127.0.0.1:{port}/v1/requests/{request_id}",
            headers={"Authorization": f"Bearer {API_KEY}", "X-Feature": "queue"},
            timeout=5,
        )
        last = response
        if response.status_code == 200:
            return response
        time.sleep(0.4)
    return last


def test_a_job_held_by_a_dead_worker_is_served_by_another(env):
    redis_port = env["redis_port"]

    worker_a, _port_a = env["start"](30000)     # takes the job and hangs
    time.sleep(1.0)
    push_job(redis_port, "req-dead-worker")

    for _ in range(50):
        if pending(redis_port) >= 1:
            break
        time.sleep(0.1)
    assert pending(redis_port) >= 1

    # The worker holding it dies.
    worker_a.kill()
    worker_a.wait(timeout=10)

    _worker_b, port_b = env["start"](0)         # healthy, claims the abandoned entry

    response = poll_result(port_b, "req-dead-worker")

    assert response is not None
    assert response.status_code == 200, response.text
    # The poll returns the stored completion itself, not the envelope.
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "mock answer from mock"
    assert body["gateway_metadata"]["provider"] == "mock"


def test_a_redelivered_job_bills_the_provider_once(env):
    redis_port = env["redis_port"]
    _worker, port = env["start"](0)
    time.sleep(1.0)

    push_job(redis_port, "req-twice")
    push_job(redis_port, "req-twice")   # the same job delivered twice

    response = poll_result(port, "req-twice")
    assert response is not None and response.status_code == 200, getattr(response, "text", "")
    time.sleep(1.0)

    calls = int(env["redis"].get("test:provider_calls") or 0)
    assert calls == 1
