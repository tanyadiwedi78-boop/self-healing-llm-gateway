"""Run the gateway against the real provider, for agent-shaped traffic.

Three things this proves that a mock cannot: a real provider's tool call comes
back through the gateway intact, a real streamed answer carries the provider's
own usage block (or honestly does not), and what a real provider's fragments
look like before the gateway merges them.

It costs a handful of requests on the free tier, so it is a deliberate run, not
a test. Nothing here is asserted: it prints what happened and the numbers are
what the README quotes.

    GEMINI_API_KEY=... python scripts/real_agent_run.py

The key is read from the environment and never printed. Redis is started from
the redislite binary when one is available, so the run uses a real Redis server.
"""

import argparse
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

API_KEY = "sk-real-run-tenant"
ADMIN_KEY = "real-run-admin"
REDIS_PORT = 6391
APP_PORT = 8099
BASE = f"http://127.0.0.1:{APP_PORT}"

BODY_PROSE = {"messages": [{"role": "user", "content": "Name two colours, comma separated."}]}

WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "City name"},
                "unit": {"type": "string", "enum": ["c", "f"]},
            },
            "required": ["city"],
        },
    },
}


def redis_binary() -> str | None:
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
        print("no redis-server binary found, the run will use the in-process store")
        return None
    process = subprocess.Popen(
        [binary, "--port", str(REDIS_PORT), "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(50):
        try:
            import redis

            client = redis.Redis(port=REDIS_PORT)
            if client.ping():
                return process
        except Exception:
            time.sleep(0.1)
    process.terminate()
    raise RuntimeError("redis did not start")


def start_app(env_extra: dict):
    env = {
        **os.environ,
        **env_extra,
        "TENANTS_FILE": env_extra["TENANTS_FILE"],
        "REQUEST_CLASS_PREFERENCES": '{"interactive":["gemini","mock"],"deferrable":["gemini","mock"]}',
        "ENABLE_MOCK_PROVIDER": "true",
        "ENABLE_CHAOS": "true",
        "HEDGE_ENABLED": "true",
        "GATEWAY_API_KEY": ADMIN_KEY,
        "MAX_RETRIES": "1",
        "PROVIDER_TIMEOUT_SECONDS": "10",
        "REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
        "LOG_LEVEL": "WARNING",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(APP_PORT), "--log-level", "warning"],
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


def events(text: str):
    payloads = []
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[len("data: "):]
        payloads.append("[DONE]" if body == "[DONE]" else json.loads(body))
    return payloads


def metadata_of(payloads):
    for payload in payloads:
        if isinstance(payload, dict) and "gateway_metadata" in payload:
            return payload["gateway_metadata"]
    return None


def tool_calls_of(payloads):
    calls = []
    for payload in payloads:
        if payload == "[DONE]" or "choices" not in payload:
            continue
        delta = payload["choices"][0].get("delta") or {}
        calls.extend(delta.get("tool_calls") or [])
    return calls


def headers(feature="agent", **extra):
    return {"Authorization": f"Bearer {API_KEY}", "X-Feature": feature, **extra}


def post(path, body, **header_extra):
    return httpx.post(f"{BASE}{path}", json=body, headers=headers(**header_extra), timeout=60)


def metrics_text():
    # The mounted exporter answers on /metrics/ ; /metrics redirects to it.
    return httpx.get(f"{BASE}/metrics/", timeout=10).text


def metric_value(text, name, labels=None):
    for line in text.splitlines():
        if not line.startswith(name):
            continue
        if labels and labels not in line:
            continue
        try:
            return float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="", help="comma separated: tools,stream,hedge")
    args = parser.parse_args()
    wanted = {item for item in args.only.split(",") if item}

    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is not set")

    results = {}
    redis_process = start_redis()

    tenants = pathlib.Path(tempfile.mkdtemp()) / "tenants.json"
    from app.core.auth import hash_key

    tenants.write_text(json.dumps({hash_key(API_KEY): {"tenant_id": "agent-run", "budget_usd": 1.0}}))

    app_process = start_app({"GEMINI_API_KEY": api_key, "TENANTS_FILE": str(tenants)})
    try:
        time.sleep(1.0)

        if not wanted or "tools" in wanted:
            response = post("/v1/chat/completions", {
                "messages": [{"role": "user", "content": "What is the weather in Lucknow right now?"}],
                "tools": [WEATHER_TOOL],
                "tool_choice": "auto",
            })
            body = response.json()
            message = body.get("choices", [{}])[0].get("message", {})
            results["tool_call_buffered"] = {
                "status": response.status_code,
                "finish_reason": body.get("choices", [{}])[0].get("finish_reason"),
                "tool_calls": message.get("tool_calls"),
                "provider": body.get("gateway_metadata", {}).get("provider"),
                "usage": body.get("usage"),
                "cost_usd": body.get("gateway_metadata", {}).get("cost_usd"),
            }

            stream = post("/v1/chat/completions", {
                "messages": [{"role": "user", "content": "What is the weather in Lucknow right now?"}],
                "tools": [WEATHER_TOOL],
                "tool_choice": "auto",
                "stream": True,
            })
            payloads = events(stream.text)
            results["tool_call_streamed"] = {
                "status": stream.status_code,
                "tool_calls": tool_calls_of(payloads),
                "metadata": metadata_of(payloads),
                "error": next((p["error"] for p in payloads if isinstance(p, dict) and "error" in p), None),
            }

        if not wanted or "hedge" in wanted:
            # A real provider racing a deliberately slow mock. The point is that
            # a real answer can win a hedge, and that the losing call is reported
            # as cancelled with its cost unknown rather than as free.
            httpx.post(
                f"{BASE}/chaos/inject",
                json={"provider": "mock", "latency_ms": 3000},
                headers={"Authorization": f"Bearer {ADMIN_KEY}", "X-Feature": "hedge"},
                timeout=10,
            )
            hedged = []
            for _ in range(3):
                response = post("/v1/chat/completions", BODY_PROSE, **{"X-Hedge": "on"})
                hedged.append({"status": response.status_code, "metadata": response.json().get("gateway_metadata")})
                time.sleep(1.2)
            httpx.post(
                f"{BASE}/chaos/reset",
                headers={"Authorization": f"Bearer {ADMIN_KEY}", "X-Feature": "hedge"},
                timeout=10,
            )
            results["hedged_against_slow_mock"] = hedged

        if not wanted or "stream" in wanted:
            streamed = []
            for index in range(2):
                started = time.perf_counter()
                response = post("/v1/chat/completions", {
                    "messages": [{"role": "user", "content": "Name two colours, comma separated."}],
                    "stream": True,
                })
                payloads = events(response.text)
                text = "".join(
                    (payload["choices"][0].get("delta") or {}).get("content") or ""
                    for payload in payloads
                    if payload != "[DONE]" and "choices" in payload
                )
                streamed.append({
                    "text": text,
                    "metadata": metadata_of(payloads),
                    "wall_ms": (time.perf_counter() - started) * 1000,
                })
                time.sleep(1.2)   # the free tier throws 429 above about one request a second
            results["prose_streams"] = streamed

        text = metrics_text()
        results["metrics"] = {
            "stream_usage_provider": metric_value(text, "gateway_stream_usage_total", 'source="provider"'),
            "stream_usage_estimated": metric_value(text, "gateway_stream_usage_total", 'source="estimated"'),
            "stream_tokens_provider": metric_value(text, "gateway_stream_tokens_total", 'source="provider"'),
            "tool_call_restarts": metric_value(text, "gateway_tool_call_restarts_total"),
            "cost_total": metric_value(text, "gateway_cost_usd_total"),
        }
    finally:
        app_process.terminate()
        try:
            app_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            app_process.kill()
        if redis_process is not None:
            redis_process.terminate()

    print(json.dumps(results, indent=2, default=str))


if __name__ == "__main__":
    main()
