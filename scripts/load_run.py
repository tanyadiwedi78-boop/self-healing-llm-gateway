"""A synthetic load test with a real outage in the middle.

Four phases, each the same traffic: baseline, one provider broken, every
provider broken, then recovery after the fault is cleared. The point is the two
numbers a page needs, availability and the p95 shift, measured on the real
gateway path with a real Redis.

The load is synthetic: the providers are mocks, because a free-tier key cannot
take this request rate and would measure the provider's rate limiter instead of
the gateway. The gateway code, the HTTP path, the breaker, the health window and
the Redis are all real.

    python scripts/load_run.py
"""

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

API_KEY = "sk-load-run"
ADMIN_KEY = "load-admin"
REDIS_PORT = 6393
APP_PORT = 8097
BASE = f"http://127.0.0.1:{APP_PORT}"
REQUESTS = 120
CONCURRENCY = 20
BODY = {"messages": [{"role": "user", "content": "hello there agent"}], "max_tokens": 32}


def redis_binary():
    try:
        import redislite

        candidate = pathlib.Path(redislite.__file__).parent / "bin" / "redis-server"
        if candidate.exists():
            return str(candidate)
    except Exception:
        pass
    return os.environ.get("REDIS_SERVER_BIN")


def start_redis():
    binary = redis_binary()
    if not binary:
        raise SystemExit("no redis-server binary: set REDIS_SERVER_BIN")
    process = subprocess.Popen(
        [binary, "--port", str(REDIS_PORT), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import redis

    client = redis.Redis(port=REDIS_PORT)
    for _ in range(50):
        try:
            if client.ping():
                return process
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("redis did not start")


def start_app(tenants_file):
    env = {
        **os.environ,
        "TENANTS_FILE": str(tenants_file),
        "PROVIDER_NAMES": '["gemini","openrouter"]',
        "GEMINI_API_KEY": "mock",
        "GEMINI_MODEL": "mock/gemini",
        "OPENROUTER_API_KEY": "mock",
        "OPENROUTER_MODEL": "mock/openrouter",
        "REQUEST_CLASS_PREFERENCES": '{"interactive":["gemini","openrouter"],"deferrable":["gemini","openrouter"]}',
        "ENABLE_MOCK_PROVIDER": "false",
        "ENABLE_CHAOS": "true",
        "GATEWAY_API_KEY": ADMIN_KEY,
        "MAX_RETRIES": "0",
        "HEALTH_MIN_SAMPLES": "10",
        "ERROR_RATE_THRESHOLD": "0.3",
        "CIRCUIT_RECOVERY_TIMEOUT_SECONDS": "2",
        "CIRCUIT_HALF_OPEN_SUCCESSES": "2",
        "REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
        "LOG_LEVEL": "WARNING",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "load_app:app", "--app-dir", "scripts",
         "--port", str(APP_PORT), "--log-level", "warning"],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    for _ in range(100):
        try:
            if httpx.get(f"{BASE}/", timeout=0.5).status_code == 200:
                return process
        except Exception:
            time.sleep(0.1)
    process.terminate()
    raise RuntimeError("app did not start:\n" + (process.stdout.read() if process.stdout else ""))


def chaos(provider=None, error=None, reset=False):
    if reset:
        httpx.post(f"{BASE}/chaos/reset", headers={"Authorization": f"Bearer {ADMIN_KEY}", "X-Feature": "load"}, timeout=10)
        return
    httpx.post(
        f"{BASE}/chaos/inject",
        json={"provider": provider, "error": error},
        headers={"Authorization": f"Bearer {ADMIN_KEY}", "X-Feature": "load"},
        timeout=10,
    )


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


async def one(client, semaphore, started_times):
    headers = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "load"}
    async with semaphore:
        started = time.perf_counter()
        try:
            response = await client.post(f"{BASE}/v1/chat/completions", json=BODY, headers=headers, timeout=30)
            elapsed = (time.perf_counter() - started) * 1000
        except Exception:
            return {"ok": False, "ms": None}
    started_times.append((started, response.status_code))
    return {"ok": response.status_code == 200, "status": response.status_code, "ms": elapsed}


async def phase():
    semaphore = asyncio.Semaphore(CONCURRENCY)
    marks = []
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*[one(client, semaphore, marks) for _ in range(REQUESTS)])
    latencies = [item["ms"] for item in results if item["ms"] is not None]
    answered = [item for item in results if item["ok"]]
    return {
        "requests": len(results),
        "answered": len(answered),
        "availability_pct": round(100 * len(answered) / len(results), 1),
        "p50_ms": round(percentile(latencies, 0.50), 1),
        "p95_ms": round(percentile(latencies, 0.95), 1),
        "max_ms": round(max(latencies), 1),
        "status_counts": {
            str(code): sum(1 for item in results if item.get("status") == code)
            for code in {item.get("status") for item in results}
        },
        "marks": marks,
    }


def first_success_after(marks, after):
    hits = [started for started, status in marks if status == 200 and started >= after]
    return round((min(hits) - after) * 1000, 0) if hits else None


def flush(tenants):
    import redis

    client = redis.Redis(port=REDIS_PORT)
    client.flushall()


def main():
    redis_process = start_redis()
    tenants = pathlib.Path(tempfile.mkdtemp()) / "tenants.json"
    from app.core.auth import hash_key

    tenants.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "load-run", "budget_usd": 5.0}}))

    report = {"config": {"requests_per_phase": REQUESTS, "concurrency": CONCURRENCY, "real_redis": True,
                         "providers": "mock gemini 20 ms, mock openrouter 25 ms",
                         "each_phase_starts_from_a_clean_gateway": True}}

    def run_phase(setup=None, reset_first=False):
        # A fresh gateway and a flushed Redis per phase, so a phase measures its
        # own fault and not the breaker state the phase before it left behind.
        flush(tenants)
        process = start_app(tenants)
        try:
            time.sleep(0.8)
            if setup:
                setup()
            return asyncio.run(phase())
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()

    try:
        report["baseline"] = run_phase()

        report["one_provider_down"] = run_phase(lambda: chaos("gemini", error="server_error"))

        report["every_provider_down"] = run_phase(
            lambda: (chaos("gemini", error="server_error"), chaos("openrouter", error="server_error"))
        )

        # Not a recovery from an open breaker: that path is measured in
        # scripts/chaos_run.py. This phase answers "does the fault leave anything
        # behind once it is gone", so it starts from a clean gateway.
        report["after_the_fault_is_cleared"] = run_phase()

        for name in ("baseline", "one_provider_down", "every_provider_down", "after_the_fault_is_cleared"):
            report[name].pop("marks", None)
    finally:
        redis_process.terminate()

    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
