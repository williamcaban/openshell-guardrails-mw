# Running the tests

[Back to the README](../README.md). Verified results are in [test-status.md](test-status.md).

Set up the project first (see [Quick start](../README.md#quick-start)).

All tests are pytest. `uv run pytest -q` runs everything; the NeMo-backed tests start local NeMo servers from `.venv-nemo` and are skipped without it.

| Command | Covers |
|---|---|
| `uv run pytest -q` | All of the below |
| `uv run pytest -q tests/unit` | Body parsing, policy, decisions, HTTP client, settings, hook contract. No servers |
| `uv run pytest -q tests/integration` | gRPC contract and policy options against a fake NeMo, TLS + JWT, key and certificate rotation, startup refusal, SIGTERM |
| `uv run pytest -q -m nemo` | Real NeMo 0.25.0: masking and rewrite of requests and responses (`tests/nemo_mask_config`), input, output and tool rails with the IORails engine and `tests/fake_llm.py` as judge |
| `uv run ruff check .`, `uv run mypy` | Lint and type check (also run in `.github/workflows/ci.yml`) |

To run the NeMo tests against servers you already have (for example a real judge), set `NEMO_MASK_URL`, or `NEMO_LLM_URL` and `NEMO_LLM_MODEL`. `tests/make_llm_config.py` writes the LLM-judged NeMo config. Benchmarks, not tests: `scripts/bench_latency.py <checks_url> [model] [n]` and `scripts/bench_load.py <checks_url> [model] [concurrency] [requests]`.

NeMo needs Python 3.12 or earlier (3.13+ breaks `nemoguardrails`), so give it its own environment:
```bash
uv venv --python 3.12 .venv-nemo
uv pip install --python .venv-nemo "nemoguardrails[server]==0.25.0"
```

## Cluster validation
The end-to-end steps through a real gateway and sandbox are in [AGENTS.md](../AGENTS.md#end-to-end-through-a-real-gateway). `deploy/testbed/` provides a controllable upstream, checks proxy and JWKS server for them.
