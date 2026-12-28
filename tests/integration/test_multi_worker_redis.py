"""Two processes, one real Redis: the state the gateway shares has to hold.

A budget, an idempotency key and a half-open probe are all decisions that only
work if exactly one worker can win them. Testing that with two coroutines in one
process proves nothing, because they share memory; these tests start a real
redis-server and two real Python processes.
"""

import json
import os
import pathlib
import socket
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.integration

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKER = ROOT / "tests" / "integration" / "worker.py"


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


@pytest.fixture(scope="module")
def redis_url():
    binary = redis_binary()
    if not binary:
        pytest.skip("no redis-server binary available (set REDIS_SERVER_BIN)")
    port = free_port()
    process = subprocess.Popen(
        [binary, "--port", str(port), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import redis

    client = redis.Redis(port=port)
    for _ in range(50):
        try:
            if client.ping():
                break
        except Exception:
            time.sleep(0.1)
    else:
        process.terminate()
        pytest.skip("redis did not start")

    yield f"redis://127.0.0.1:{port}/0"

    client.flushall()
    process.terminate()


def run_worker(redis_url, *args):
    result = subprocess.run(
        [sys.executable, str(WORKER), *args, "--redis", redis_url],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_two_workers_cannot_double_spend_a_budget_with_room_for_one(redis_url):
    # 11e-6 per reservation, 12e-6 of budget: one worker gets in, the other does not.
    results = [
        run_worker(redis_url, "budget", "--amount", "0.000011", "--budget", "0.000012", "--tries", "5"),
        run_worker(redis_url, "budget", "--amount", "0.000011", "--budget", "0.000012", "--tries", "5"),
    ]

    assert all(item["backend"] == "redis" for item in results)
    admitted = sum(item["admitted"] for item in results)
    assert admitted == 1
    assert max(item["spent"] for item in results) <= 0.000012 + 1e-12


def test_two_workers_cannot_both_claim_one_idempotency_key(redis_url):
    results = [
        run_worker(redis_url, "idempotency"),
        run_worker(redis_url, "idempotency"),
    ]

    states = sorted(item["state"] for item in results)
    assert states == ["claimed", "conflict"]


def test_two_workers_cannot_both_take_the_half_open_probe(redis_url):
    # Open the breaker with a cooldown of zero so a probe is due immediately.
    import redis

    url = redis_url
    port = int(url.split(":")[2].split("/")[0])
    client = redis.Redis(port=port)
    client.hset(
        "gw:breaker:provider-x",
        mapping={"state": "open", "opened_at_ms": "0", "failures": "5", "cooldown_ms": "0", "probes": "0"},
    )

    results = [run_worker(redis_url, "breaker"), run_worker(redis_url, "breaker")]

    assert all(item["backend"] == "redis" for item in results)
    assert sum(1 for item in results if item["allowed"]) == 1
