"""Concurrency: N simultaneous requests through an in-process middleware.

  uv run python scripts/bench_load.py <checks_url> [model] [concurrency] [requests]
Reports latency and how many requests failed closed. Run against a NeMo with a slow judge
(tests/fake_llm.py with FAKE_LLM_DELAY) to see where the middleware or NeMo saturates.
"""
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tests.helpers import Middleware  # noqa: E402

url = sys.argv[1]
model = sys.argv[2] if len(sys.argv) > 2 else "m"
concurrency = int(sys.argv[3]) if len(sys.argv) > 3 else 32
total = int(sys.argv[4]) if len(sys.argv) > 4 else concurrency * 3
mw = Middleware(url, model=model, timeout_s=float(os.environ.get("GUARDRAILS_TIMEOUT_S", "5")))
body = {"messages": [{"role": "user", "content": "What is the capital of France?"}]}


def one(_):
    t = time.perf_counter()
    return mw.run(body)[0], time.perf_counter() - t


t0 = time.perf_counter()
with ThreadPoolExecutor(concurrency) as pool:
    out = list(pool.map(one, range(total)))
wall = time.perf_counter() - t0
latencies = sorted(s for _, s in out)
kinds = {k: sum(1 for r, _ in out if r == k) for k in sorted({r for r, _ in out})}
print(f"concurrency={concurrency} requests={total} wall={wall:.1f}s rate={total / wall:.1f}/s "
      f"p50={statistics.median(latencies):.2f}s p95={latencies[max(0, int(len(latencies) * 0.95) - 1)]:.2f}s "
      f"results={kinds}")
mw.stop()
