"""Run the chaos experiment and print a table you can paste into the README.

Four phases against a running gateway: healthy, one provider broken, every
provider broken, then recovery. Each phase records what the caller saw (status
and latency) and what the gateway reported about itself (/metrics).

    python scripts/chaos_run.py --tenant-key sk-... --admin-key master-...

Standard library only, so it runs anywhere the gateway runs. The numbers it
prints are the ones the README table is filled from; nothing is estimated.
"""

import argparse
import json
import statistics
import threading
import time
import urllib.error
import urllib.request


def post(url, body, headers, timeout=30):
    data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={**headers, "Content-Type": "application/json"})
    started = time.perf_counter()
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
        return response.status, (time.perf_counter() - started) * 1000, response.read()
    except urllib.error.HTTPError as error:
        return error.code, (time.perf_counter() - started) * 1000, error.read()
    except Exception:
        return 0, (time.perf_counter() - started) * 1000, b""


def get(url, headers, timeout=10):
    request = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(request, timeout=timeout).read().decode()


def percentile(values, fraction):
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


def scrape(url, headers):
    """The counters we need, as a flat dict of series -> value."""
    wanted = (
        "gateway_requests_total",
        "gateway_errors_total",
        "gateway_fallbacks_total",
        "gateway_breaker_opens_total",
        "gateway_cost_usd_total",
    )
    values = {}
    for line in get(url + "/metrics", headers).splitlines():
        if line.startswith("#"):
            continue
        for name in wanted:
            if line.startswith(name):
                series, value = line.rsplit(" ", 1)
                values[series] = float(value)
    return values


def total(values, prefix):
    return sum(value for series, value in values.items() if series.startswith(prefix))


class Phase:
    def __init__(self, name):
        self.name = name
        self.statuses = []
        self.latencies = []
        self.fallbacks = 0.0
        self.cost_usd = 0.0

    def record(self, status, latency_ms):
        self.statuses.append(status)
        self.latencies.append(latency_ms)

    def ok(self):
        return sum(1 for status in self.statuses if status == 200)

    def accepted(self):
        return sum(1 for status in self.statuses if status == 202)

    def failed(self):
        return sum(1 for status in self.statuses if status not in (200, 202))

    def error_rate(self):
        if not self.statuses:
            return 0.0
        return self.failed() / len(self.statuses)

    def p50(self):
        return percentile(self.latencies, 0.50)

    def p95(self):
        return percentile(self.latencies, 0.95)


def run_phase(name, url, headers, requests, concurrency, body, extra_headers=None):
    phase = Phase(name)
    before = scrape(url, headers)
    lock = threading.Lock()
    index = {"next": 0}

    def worker():
        while True:
            with lock:
                if index["next"] >= requests:
                    return
                index["next"] += 1
            status, latency, _ = post(url + "/v1/chat/completions", body, {**headers, **(extra_headers or {})})
            with lock:
                phase.record(status, latency)

    threads = [threading.Thread(target=worker) for _ in range(concurrency)]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    elapsed = time.perf_counter() - started
    after = scrape(url, headers)
    phase.throughput = len(phase.statuses) / elapsed if elapsed else 0.0
    phase.fallbacks = total(after, "gateway_fallbacks_total") - total(before, "gateway_fallbacks_total")
    phase.cost_usd = total(after, "gateway_cost_usd_total") - total(before, "gateway_cost_usd_total")
    return phase


def wait_for_recovery(url, headers, body, limit_seconds=60):
    """Time from a reset to the first successful answer."""
    started = time.perf_counter()
    while time.perf_counter() - started < limit_seconds:
        status, _, _ = post(url + "/v1/chat/completions", body, headers)
        if status == 200:
            return time.perf_counter() - started
        time.sleep(0.2)
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--tenant-key", required=True)
    parser.add_argument("--admin-key", required=True)
    parser.add_argument("--requests", type=int, default=120)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--providers", default="gemini,openrouter", help="comma separated, first is broken first")
    parser.add_argument("--label", default="local run")
    args = parser.parse_args()

    tenant = {"Authorization": "Bearer " + args.tenant_key, "X-Feature": "chaos-run"}
    admin = {"Authorization": "Bearer " + args.admin_key, "X-Feature": "chaos-run"}
    body = {"messages": [{"role": "user", "content": "explain what a circuit breaker does"}]}
    providers = [name.strip() for name in args.providers.split(",") if name.strip()]

    before = scrape(args.url, tenant)
    phases = []

    phases.append(run_phase("all healthy", args.url, tenant, args.requests, args.concurrency, body))

    post(args.url + "/chaos/inject", {"provider": providers[0], "error": "server_error"}, admin)
    phases.append(run_phase(f"{providers[0]} failing", args.url, tenant, args.requests, args.concurrency, body))

    for provider in providers:
        post(args.url + "/chaos/inject", {"provider": provider, "error": "server_error"}, admin)
    phases.append(run_phase("every provider failing", args.url, tenant, args.requests, args.concurrency, body))
    queued = run_phase(
        "deferrable, every provider failing",
        args.url,
        tenant,
        max(1, args.requests // 4),
        args.concurrency,
        body,
        {"X-Request-Class": "deferrable"},
    )
    phases.append(queued)

    post(args.url + "/chaos/reset", {}, admin)
    recovery_seconds = wait_for_recovery(args.url, tenant, body)
    phases.append(run_phase("after reset, cooldown included", args.url, tenant, args.requests, args.concurrency, body))

    # Once the cooldown has passed and the probes have closed the breakers.
    time.sleep(6)
    phases.append(run_phase("steady state", args.url, tenant, args.requests, args.concurrency, body))

    after = scrape(args.url, tenant)

    print()
    print(f"## Chaos run: {args.label}")
    print()
    print("| Phase | Requests | 200 | 202 queued | 503/504 | p50 | p95 | Throughput | Fallbacks | Cost USD |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for phase in phases:
        print(
            f"| {phase.name} | {len(phase.statuses)} | {phase.ok()} | {phase.accepted()} | {phase.failed()} | "
            f"{phase.p50():.0f} ms | {phase.p95():.0f} ms | {phase.throughput:.1f} rps | "
            f"{phase.fallbacks:.0f} | {phase.cost_usd:.6f} |"
        )

    print()
    print("Gateway totals over the whole run, from /metrics:")
    print()
    for name, prefix, digits in (
        ("requests", "gateway_requests_total", 0),
        ("errors", "gateway_errors_total", 0),
        ("fallbacks", "gateway_fallbacks_total", 0),
        ("breaker opens", "gateway_breaker_opens_total", 0),
        ("cost usd", "gateway_cost_usd_total", 6),
    ):
        delta = total(after, prefix) - total(before, prefix)
        print(f"- {name}: {delta:.{digits}f}")

    print()
    print(f"- recovery time from reset to first 200: "
          f"{'never' if recovery_seconds is None else f'{recovery_seconds:.2f} s'}")
    print(f"- p50 of the healthy phase: {phases[0].p50():.0f} ms, p95 {phases[0].p95():.0f} ms")


if __name__ == "__main__":
    main()
