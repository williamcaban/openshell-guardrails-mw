# AGENTS.md

Guidance for AI agents working on or operating this repo. Humans: see README.md and `docs/`.

## What this is
An experimental OpenShell supervisor middleware (gRPC, HTTP hooks, `HTTP_REQUEST` / `PRE_CREDENTIALS`, and `HTTP_RESPONSE` / `PRE_RETURN`, whole-body mode). It sends request bodies, and with `responses: check` response bodies, to a NeMo Guardrails `POST /v1/checks` endpoint, using only that endpoint with the rails the server has configured, and turns the answer into allow, deny (403) or allow-with-rewritten-body. Research-preview contract: protos are pinned to OpenShell commit `1baf3f5` (identical in releases 0.1.9 and 0.1.11).

## Layout
| Path | Purpose |
|---|---|
| `guardrails_mw/settings.py` | Env config and startup validation (secure by default) |
| `guardrails_mw/policy.py` | Policy config parsed into a typed `Policy`; `validate_config` |
| `guardrails_mw/messages.py` | Pure body helpers: `parse_body` (once per request), trim, rewrite. No I/O |
| `guardrails_mw/checker.py` | Plans the calls a request needs, runs them in parallel, returns a `Verdict` |
| `guardrails_mw/client.py` | HTTP client for `/v1/checks`: kept-alive connections, no redirects, size cap |
| `guardrails_mw/cache.py` | Expiring record of passed tool exchanges |
| `guardrails_mw/files.py` | File change detection for cert and key reload |
| `guardrails_mw/auth.py` | EdDSA JWT verification and gRPC interceptor |
| `guardrails_mw/service.py` | OpenShell contract: Describe, ValidateConfig, HTTP hook |
| `guardrails_mw/server.py` | Server assembly (TLS, interceptors), CLI |
| `guardrails_mw/_proto.py` | Imports generated stubs from `gen/` |
| `tests/` | pytest: `unit/` (no servers), `integration/` (fake NeMo, TLS + JWT, process), `nemo/` (real NeMo); `helpers.py`, `conftest.py`, NeMo test configs |
| `deploy/` | `k8s.yaml`, `networkpolicy.example.yaml`, gateway registration and policy examples, `test-nemo-mask/`, `test-nemo-llm/` |
| `docs/` | `architecture.svg` (embedded in README), `behavior.md`, `responses.md`, `testing.md`, `test-status.md`, `performance.md`, `roadmap.md` |

Put new logic in the module that owns it. Keep `messages.py` free of I/O and `service.py` free of guardrails policy. Parse policy config with `parse_policy`, never read the raw dict.

## Setup
```bash
uv sync                          # creates .venv from uv.lock
uv run bash scripts/gen_stubs.sh # required first: creates gen/ and .openshell-src/ (both git-ignored)
```
Use `uv` for Python environments and installs, not `python -m venv` or bare `pip`. Dependencies live in `pyproject.toml` and `uv.lock`: change them with `uv add` / `uv lock`, commit both, and regenerate `gen/` after a `grpcio-tools` or `protobuf` change. `grpcio-tools` is in the `dev` group and is not installed in the image. Python 3.12 or later for the middleware. A local NeMo server needs Python 3.12 or earlier (3.13+ breaks `nemoguardrails`), so it gets its own environment:
```bash
uv venv --python 3.12 .venv-nemo
uv pip install --python .venv-nemo "nemoguardrails[server]==0.25.0"
```

## Run
```bash
# development (plaintext, no auth): must opt in explicitly
ALLOW_INSECURE_TRANSPORT=1 GUARDRAILS_URL=http://127.0.0.1:8099/v1/checks GUARDRAILS_MODEL=m \
  uv run python -m guardrails_mw --bind 127.0.0.1:50051
```
Without `ALLOW_INSECURE_TRANSPORT=1` the process exits unless `TLS_CERT_FILE`, `TLS_KEY_FILE`, `JWT_KEY_FILE` or `JWKS_URL` plus `JWT_ISSUER`, and an `https` `GUARDRAILS_URL` (or `GUARDRAILS_ALLOW_HTTP=1`) are set. The env table and policy keys (`mode`, `responses`, `on_modified`, `rail_types`, `input_scope`, `tool_history`, `non_text_parts`) are in README.md. Unset `GUARDRAILS_URL` runs a local regex demo, which is NOT a security control and is allowed only with `ALLOW_INSECURE_TRANSPORT=1`.

## Test (run before claiming a change works)
```bash
uv run ruff check . && uv run mypy   # lint and types
uv run pytest -q                     # unit, integration, and real-NeMo tests (skipped without .venv-nemo)
```
The NeMo fixtures in `tests/conftest.py` start NeMo 0.25.0 from `.venv-nemo` on free ports (masking config, and an IORails config judged by `tests/fake_llm.py`). Point them at existing servers with `NEMO_MASK_URL`, or `NEMO_LLM_URL` plus `NEMO_LLM_MODEL`. `tests/helpers.py` has the in-process middleware driver (`Middleware`) and the recording fake NeMo (`FakeChecks`). Benchmarks: `scripts/bench_latency.py`, `scripts/bench_load.py`.

A fake-backed or in-process pass is not proof. A bug that made the real gateway reject every `rail_types` policy passed local tests. Confirm contract-facing changes through a real sandbox.

## End-to-end through a real gateway
1. Build and deploy: OpenShift binary build from a clean directory containing `Dockerfile`, `pyproject.toml`, `uv.lock`, `guardrails_mw/`, `gen/`; then `oc apply -f deploy/k8s.yaml` and restart the Deployment. Steps for TLS + JWT and gateway registration are in README.md.
2. Create a sandbox from an image that has `curl` (for example `ubi9/ubi-minimal`) with `deploy/policy.test.yaml` (guarded `httpbin.org`, unguarded control `httpbingo.org`). Send clean and PII bodies: expect 200 and 403 `middleware_denied`.
3. Rewrite: same with `deploy/policy.rewrite-test.yaml` against a masking NeMo (`deploy/test-nemo-mask/`).
4. Tool rails: add `rail_types: [input, tool_call, tool_result]` to the policy config and point the middleware at an IORails NeMo (`deploy/test-nemo-llm/`).
5. Fail closed: scale the middleware to 0 and WAIT for the pod to be deleted (a Terminating pod keeps serving about 30 s), then expect 403 `middleware_failed`.
6. Response rails and failure paths: apply `deploy/testbed/k8s.yaml` (see its header; it needs the `nemo-mask` image) and guard its host with `responses: check`. The gateway needs the service CA for the testbed (README "Guarding upstreams with a private CA") and the sandbox policy needs `allowed_ips` with its cluster IP. Output rails need a NeMo that has them (`deploy/test-nemo-mask/`, `deploy/test-nemo-llm/`).
7. Afterwards delete test sandboxes and test servers, and restore the middleware with `oc apply -f deploy/k8s.yaml`.
   Delete local credential copies only after `sandbox list` shows the sandboxes gone: the CLI needs them to delete.
   Sandbox names are limited to 19 characters. httpbin.org allows 2 body-echo requests per second (429 above that).

`test-nemo-mask/Dockerfile` copies `nemo_mask_config`, so build it from a directory that holds both.

## Gotchas
- `oc apply` does not remove variables or volumes added with `oc set env` / `oc set volume`: after such tests use `oc replace` with the Deployment from `deploy/k8s.yaml`.
- After changing the bindings in `Describe`, restart the gateway and re-apply policies or recreate sandboxes.
- The `tool_call` rail blocks every call when the request carries no `tools` definitions.
- Policy `config` values arrive as protobuf `Struct`: convert with `MessageToDict`, never `dict()` (lists would fail validation).
- Unknown policy config keys are rejected, and an invalid config denies every request (`invalid_config`). Check existing sandbox policies before upgrading from 0.2.x.
- Key and certificate files are re-checked at most once a second: a test that rotates them must wait past that.
- All NeMo calls for one request run in parallel, so tests must not depend on the order the fake server receives them.
- Start the middleware before the gateway: a failed `Describe` aborts gateway startup.
- Keep `MAX_PAYLOAD` (256 KiB) at or below the registration `max_payload_bytes`.
- On a Helm-managed gateway, change registration in chart values only.
- After a rollout, wait for the old pods to disappear before testing.
- `GUARDRAILS_TIMEOUT_S` is per NeMo call; the registration `timeout` bounds the whole request.
- The pass cache is per process. Restart the Deployment after changing server-side rails if cached passes must be dropped at once.
- Re-diff the two protos on every OpenShell upgrade.

## Rules for agents
- Keep the docs with the change: behavior in `docs/behavior.md` or `docs/responses.md`, verification in `docs/test-status.md`, measurements in `docs/performance.md`, limits and open items in `docs/roadmap.md`.
- Ask the user before changing a shared gateway config, restarting the gateway, registering a middleware, or reading or copying any credential. Back up first (git-ignored `deploy/*.local.yaml`).
- Never print or commit tokens, private keys, kubeconfig contexts, internal hostnames or cluster names. Use generic wording ("RHAI 3.6 EA2 cluster") in committed files.
- Use `oc`, not `kubectl`. In zsh a variable holding flags is not word-split, so write flags literally.
- Fail closed: any error path must deny. Do not add fallbacks that allow traffic on failure.
- Never turn off certificate or token verification to make a test pass.
- Keep local working notes out of tracked files: any local notes file is git-ignored, so do not commit it or link to it from README.md, AGENTS.md or deploy files.
- Do not commit unless the user asks.
- Style: no em-dashes, direct statements, label "verified" versus "not verified".

## Known limits (do not claim otherwise)
Evidence and detail are in `docs/test-status.md` and `docs/roadmap.md`.
- Defaults are unchanged: input rails see only the latest user message (`input_scope: all_user_turns` changes this), tool traffic is checked only with `rail_types` listing `tool_call` / `tool_result`, and responses only with `responses: check`.
- Text outside the messages (`system`, `metadata`, message `name`, ...) is checked; `tools` definitions and top-level key names are not.
- With default `tool_history: together` and the tested real judge at 5 s, requests fail closed from the fourth tool exchange. `per_exchange` avoids this but assumes each exchange can be judged alone and skips cached passes.
- Judge latency tails cause fail-closed denials under concurrency.
- A server with zero rails also returns `passed` when no rail type is requested; this cannot be detected.
- Streamed responses are blocked when responses are checked. Output rails see the reply without its request. No OTEL/OCSF emission.
- Tool rails do not work on the tested RHOAI NeMo image (0.24.0.dev0). `dialog` / `retrieval` rail types are rejected by both tested servers.
- Not verified: a response stream crossing a middleware restart. Not tested, and out of scope: judge accuracy.
