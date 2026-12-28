"""Measure what hedging buys and what it costs, through the real HTTP endpoint.

Same traffic twice: once as a plain request, once with X-Hedge: on. Both runs
go through the real gateway code, a real Redis, and the real request path. The
providers are mocks with injected latency, because the point is the gateway's
own behaviour under a slow tail and a real provider would add its own noise.

It prints latency percentiles, availability, how many provider calls were made,
and the money and tokens spent on answers nobody read.

    python scripts/hedge_run.py
"""

import asyncio
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

API_KEY = "sk-hedge-run"
ADMIN_KEY = "hedge-admin"
REDIS_PORT = 6392
APP_PORT = 8098
BASE = f"http://127.0.0.1:{APP_PORT}"
REQUESTS = 40
CONCURRENCY = 8
BODY = {"messages": [{"role": "user", "content": "hello there agent"}]}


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
        "HEDGE_ENABLED": "true",
        "GATEWAY_API_KEY": ADMIN_KEY,
        "MAX_RETRIES": "0",
        "REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
        "LOG_LEVEL": "WARNING",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hedge_app:app", "--app-dir", "scripts",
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


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


async def one_request(client, semaphore, hedged):
    headers = {"Authorization": f"Bearer {API_KEY}", "X-Feature": "hedge-run"}
    if hedged:
        headers["X-Hedge"] = "on"
    async with semaphore:
        started = time.perf_counter()
        try:
            response = await client.post(f"{BASE}/v1/chat/completions", json=BODY, headers=headers, timeout=30)
            elapsed = (time.perf_counter() - started) * 1000
        except Exception as error:
            return {"ok": False, "error": type(error).__name__, "ms": None}
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    metadata = body.get("gateway_metadata", {})
    return {
        "ok": response.status_code == 200,
        "status": response.status_code,
        "ms": elapsed,
        "provider": metadata.get("provider"),
        "hedged": metadata.get("hedged"),
        "losers": metadata.get("hedge_losers"),
        "extra_tokens": metadata.get("hedge_extra_tokens"),
        "extra_cost": metadata.get("hedge_extra_cost_usd"),
        "waste_known": metadata.get("hedge_waste_known"),
        "cost": metadata.get("cost_usd"),
    }


async def run_phase(hedged):
    semaphore = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient() as client:
        return await asyncio.gather(*[one_request(client, semaphore, hedged) for _ in range(REQUESTS)])


def summarise(results):
    latencies = [item["ms"] for item in results if item["ms"] is not None]
    answered = [item for item in results if item["ok"]]
    return {
        "requests": len(results),
        "answered": len(answered),
        "availability_pct": round(100 * len(answered) / len(results), 1),
        "p50_ms": round(percentile(latencies, 0.50), 1),
        "p95_ms": round(percentile(latencies, 0.95), 1),
        "max_ms": round(max(latencies), 1),
        "mean_ms": round(statistics.mean(latencies), 1),
        "by_provider": {
            name: sum(1 for item in answered if item["provider"] == name)
            for name in {item["provider"] for item in answered}
        },
        "hedged": sum(1 for item in answered if item.get("hedged")),
        "extra_tokens_known": sum(item.get("extra_tokens") or 0 for item in answered),
        "extra_cost_usd": round(sum(item.get("extra_cost") or 0 for item in answered), 8),
        "waste_unknown_calls": sum(1 for item in answered if item.get("waste_known") is False),
        "request_cost_usd": round(sum(item.get("cost") or 0 for item in answered), 8),
    }


def metrics():
    text = httpx.get(f"{BASE}/metrics/", timeout=10).text
    wanted = {}
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        for name in (
            "gateway_requests_total",
            "gateway_hedged_requests_total",
            "gateway_hedge_cancelled_total",
            "gateway_hedge_loser_tokens_total",
            "gateway_hedge_loser_cost_usd_total",
            "gateway_cost_usd_total",
        ):
            if line.startswith(name):
                wanted.setdefault(name, []).append(line)
    return wanted


def main():
    redis_process = start_redis()
    tenants = pathlib.Path(tempfile.mkdtemp()) / "tenants.json"
    from app.core.auth import hash_key

    tenants.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "hedge-run", "budget_usd": 5.0}}))

    app_process = start_app(tenants)
    try:
        time.sleep(1.0)
        plain = asyncio.run(run_phase(False))
        hedged = asyncio.run(run_phase(True))
        report = {
            "config": {
                "requests_per_phase": REQUESTS,
                "concurrency": CONCURRENCY,
                "providers": "gemini mock: 80 ms + up to 320 ms jitter; openrouter mock: 120 ms + up to 40 ms jitter",
                "real_redis": True,
            },
            "unhedged": summarise(plain),
            "hedged": summarise(hedged),
            "metrics": metrics(),
        }
    finally:
        app_process.terminate()
        try:
            app_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            app_process.kill()
        redis_process.terminate()

    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
