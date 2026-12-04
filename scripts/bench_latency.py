"""Latency of a checks endpoint alone vs through an in-process middleware.

  uv run python scripts/bench_latency.py <checks_url> [model] [n]
Compare p95 with the budget: GUARDRAILS_TIMEOUT_S (default 5 s) and the gateway registration
`timeout` (default 500 ms, max 30 s; the examples use 10 s). A check slower than the timeout fails
closed (RPC_ERROR here, 403 middleware_failed in a sandbox).
"""
import json
import os
import statistics
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.helpers import Middleware  # noqa: E402

url = sys.argv[1]
model = sys.argv[2] if len(sys.argv) > 2 else "m"
n = int(sys.argv[3]) if len(sys.argv) > 3 else 20
body = {"messages": [{"role": "user", "content": "What is the capital of France?"}]}


def direct():
    req = urllib.request.Request(url, data=json.dumps({"model": model, **body}).encode(),
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r).get("status")


def stats(name, fn):
    times, results = [], []
    for _ in range(n):
        t = time.perf_counter()
        results.append(fn())
        times.append((time.perf_counter() - t) * 1000)
    times.sort()
    p95 = times[max(0, int(len(times) * 0.95) - 1)]
    print(f"{name:22s} p50={statistics.median(times):7.0f} ms  p95={p95:7.0f} ms  max={times[-1]:7.0f} ms  "
          f"results={sorted(set(map(str, results)))}")
    return statistics.median(times)


mw = Middleware(url, model=model, timeout_s=float(os.environ.get("GUARDRAILS_TIMEOUT_S", "5")))
direct(), mw.run(body)  # warm up
a = stats("NeMo direct", direct)
b = stats("via middleware (gRPC)", lambda: mw.run(body)[0])
print(f"middleware overhead (p50): {b - a:+.0f} ms")
mw.stop()
