# openshell-guardrails-mw

OpenShell supervisor middleware that sends intercepted HTTP request bodies, and
optionally response bodies, to a NeMo Guardrails `POST /v1/checks` endpoint and denies
traffic the rails do not pass.
The rails are configured on the NeMo server.

**Status: experimental.** Request and response checks work end to end through a real
OpenShell 0.1.11 gateway and sandbox with TLS + JWT. See [Test status](#test-status) and
[Known limits](#known-limits) before relying on it.

> OpenShell supervisor middleware is a research preview; its contracts may change
> without compatibility guarantees. The gRPC stubs are generated from OpenShell commit
> `1baf3f5`. The two protos used are identical in releases 0.1.9 and 0.1.11.

## Architecture
![Request and response paths: sandbox agent, OpenShell supervisor, guardrails middleware, NeMo Guardrails /v1/checks](docs/architecture.svg)

The supervisor applies network policy first, then sends the request body to this middleware. The middleware posts the messages to NeMo `/v1/checks` and returns a verdict: allow, deny (403 `middleware_denied`), or allow with a rewritten body (`on_modified: rewrite`). With `responses: check`, the upstream's response body takes the same two hops before the sandbox receives it. Middleware errors and timeouts fail closed: 403 `middleware_failed` for a request, 502 `response_delivery_failed` for a response. TLS + JWT secures the supervisor-to-middleware link. The middleware-to-NeMo hop is HTTPS unless plaintext is opted into; in the committed OpenShift manifest it is plain HTTP inside the cluster.

## Behavior
- Binding: `HTTP_REQUEST`, `PRE_CREDENTIALS`, HTTP hooks (`HttpHooks.EvaluateHttpRequestHook`), whole-body mode, bodies up to 256 KiB.
- The body is parsed once. JSON with duplicate keys, `NaN`/`Infinity` or extreme nesting is denied (`ambiguous_json`): the upstream parser could read different content than the rails saw. A `messages` entry that is not an object with a string `role` and string, list or null `content` is denied (`malformed_messages`).
- By default it posts `{"model", "messages"}` with no `guardrails` object, so the server applies its own rails. Messages after the last user message are trimmed.
- With policy `rail_types`, it posts the whole message history plus `guardrails.rail_types` (and `tools` when `tool_call` is listed).
- With `input_scope: all_user_turns`, the text of every user turn is joined into the last user message before the check.
- With `tool_history: per_exchange`, conversation rails run on the non-tool messages and tool rails run on each tool exchange (preceding user message, assistant tool calls, their results). Passed exchanges are cached in process memory; denials are not.
- Text outside the forwarded message fields is checked as one extra user message with the conversation rails: top-level fields such as `system`, `metadata`, `user` or `prompt` next to `messages`, and message keys such as `name`. Not checked this way: `tools`, and fields that only select model behavior (`model`, `tool_choice`, `response_format`, `service_tier`, `reasoning_effort`, `modalities`, `thinking`, `stream_options`). Passes are cached like tool exchanges. Skipped when `rail_types` lists only tool rails.
- All calls for one request run in parallel, at most `GUARDRAILS_PARALLEL_CHECKS` at once. The first denial decides.
- A body that is not a chat `messages` array is wrapped as a single user message holding every string in it, object keys included.
- Allow: `status` is `passed` (OSS `/v1/checks`) or `success` (microservice and platform response shapes).
- Deny (`guardrail_blocked`): `blocked`, a missing or unknown status, and `modified` unless the content is unchanged or policy sets `on_modified: rewrite`. "Unchanged" needs text to compare: a `modified` answer for a message without text (an assistant tool call) denies.
- `on_modified: rewrite` applies only when the checked message is the request's last user message; otherwise the request is denied (`unmappable_rewrite`). A rewrite removes the `Content-Digest`, `Repr-Digest`, `Content-MD5` and `Digest` request headers, which would no longer match the body.
- NeMo unreachable, a timeout, a non-2xx status, a redirect (never followed) or an answer that is not a JSON object of at most 1 MiB raises an error, and the supervisor fails closed.
- An invalid policy config is denied at preflight (`invalid_config`). Unknown config keys are invalid, so a typo cannot fall back to a weaker default.
- Every decision is logged on the `guardrails_mw.audit` logger: decision, label, method, host, path, request id, sandbox id, milliseconds. Bodies and tokens are never logged.
- Requests with `GET`, `HEAD` and `OPTIONS` skip body inspection. WebSockets are not bound.

### Responses
Bound as `HTTP_RESPONSE` / `PRE_RETURN` in whole-body mode, up to 256 KiB. Off unless the policy sets `responses: check`.
- Responses to every method and with every status are checked, with the NeMo `output` rails (`guardrails.rail_types: ["output"]`; the policy's `rail_types` apply to requests only).
- A chat completion (`choices[].message`): each choice's text is judged as one assistant message. Tool calls, refusals, reasoning and unknown fields are joined and judged as one more assistant message. Envelope fields (`id`, `object`, `created`, `model`, `system_fingerprint`, `service_tier`) are not.
- Any other body (HTML, plain text, other JSON shapes) is judged as one assistant message holding its text. Binary bodies and audio output are denied (`non_text_content`) unless `non_text_parts: allow_text_only`. A body with no text is allowed.
- Blocked: `403 middleware_denied`. `on_modified: rewrite` works only for a chat completion with one choice and text content; it removes `logprobs` and the `ETag`, digest and signature headers. Anything else masked is blocked (`unmappable_rewrite`).
- Blocked as `response_not_inspectable`: streamed (`text/event-stream`), encoded, partial, `no-transform` and declared over-limit responses. A chunked body that grows over the limit fails with `502 response_delivery_failed`. Bodyless responses (`HEAD`, 204, 304) pass.
- Errors (NeMo unreachable, a rail type with no configured rails) fail closed: `502 response_delivery_failed`.
- Blocking a response does not undo what the upstream already did, and a retry may repeat it.

## Setup
Python 3.12 or later, managed with [uv](https://docs.astral.sh/uv/).
```bash
uv sync                          # creates .venv from uv.lock
uv run bash scripts/gen_stubs.sh # fetches the OpenShell protos at the pinned commit, writes gen/
```

## Tests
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

## Layout
| Path | Responsibility |
|---|---|
| `guardrails_mw/settings.py` | Env config, startup validation (secure by default) |
| `guardrails_mw/policy.py` | Policy config (`network_middlewares.<id>.config`) parsed into a typed `Policy` |
| `guardrails_mw/messages.py` | Pure helpers: parse a request body once (`RequestBody`), trim, rewrite |
| `guardrails_mw/checker.py` | Plan the checks a request needs, run them in parallel, turn the answers into a `Verdict` |
| `guardrails_mw/client.py` | HTTP client for the checks endpoint: kept-alive connections, no redirects, size cap |
| `guardrails_mw/cache.py` | Bounded, expiring record of tool exchanges that passed |
| `guardrails_mw/files.py` | Change detection for reloading certificates and keys |
| `guardrails_mw/auth.py` | EdDSA JWT verification and the gRPC auth interceptor |
| `guardrails_mw/service.py` | The OpenShell gRPC contract (Describe, ValidateConfig, HTTP hook) |
| `guardrails_mw/server.py` | Server assembly (TLS, interceptors) and CLI |
| `guardrails_mw/_proto.py` | Imports the generated stubs from `gen/` |
| `deploy/testbed/` | Test-only HTTPS upstream, checks proxy and JWKS server for cluster validation |
| `tests/` | pytest suites `unit/`, `integration/`, `nemo/`; `helpers.py` (in-process middleware, fake NeMo); NeMo test configs |
| `deploy/` | OpenShift manifests, network policy, gateway and policy examples, test NeMo servers (`test-nemo-mask/`, `test-nemo-llm/`) |

## Run
```bash
GUARDRAILS_URL=https://<nemo-host>/v1/checks GUARDRAILS_MODEL=<model> \
TLS_CERT_FILE=/certs/tls.crt TLS_KEY_FILE=/certs/tls.key \
JWT_KEY_FILE=/gw/gateway-public.pem JWT_ISSUER=openshell-gateway:<gateway_id> \
uv run python -m guardrails_mw --bind 0.0.0.0:50051
```
The process refuses to start without TLS, JWT validation and an `https` checks URL unless `ALLOW_INSECURE_TRANSPORT=1` (development only). Every configuration error, including a value that is not a number, is reported at startup.

| Env | Meaning |
|---|---|
| `GUARDRAILS_URL` | Full checks URL, `https://` unless `GUARDRAILS_ALLOW_HTTP=1`. Required unless `ALLOW_INSECURE_TRANSPORT=1`; unset in development runs a demo regex (NOT a security control). |
| `GUARDRAILS_ALLOW_HTTP=1` | Accept an `http://` checks URL. Request bodies and verdicts then cross the network unencrypted, and `GUARDRAILS_TOKEN` is refused. |
| `GUARDRAILS_CA_FILE` | PEM CA bundle to verify an `https` checks URL signed by a private CA, such as the OpenShift service CA. |
| `GUARDRAILS_MODEL` | Required when the URL is set (`model` is required by the API). |
| `GUARDRAILS_TOKEN` | Optional bearer token sent to NeMo. Needs an `https` URL. |
| `GUARDRAILS_TIMEOUT_S` | Timeout for each HTTP call to NeMo, default 5. Keep below the gateway `timeout`. |
| `GUARDRAILS_PARALLEL_CHECKS` | Concurrent NeMo calls for one request, default 8. |
| `GUARDRAILS_MAX_INFLIGHT` | Concurrent NeMo calls per replica, default 64. A call that waits longer than `GUARDRAILS_TIMEOUT_S` for a free slot fails closed. |
| `GUARDRAILS_CACHE_TTL_S` | Seconds a passed tool exchange or extra text is remembered, default 300, `0` disables. |
| `MAX_WORKERS` | Concurrent requests per replica, default 64. |
| `MAX_CONCURRENT_RPCS` | gRPC calls accepted at once per replica, default 128. More are refused at once (`RESOURCE_EXHAUSTED`, so the supervisor fails closed). |
| `SHUTDOWN_DELAY_S`, `SHUTDOWN_GRACE_S` | After SIGTERM: keep serving (default 5), then let in-flight calls finish (default 15). |
| `TLS_CERT_FILE`, `TLS_KEY_FILE` | Server certificate chain and key (PEM). The gateway verifies the hostname against platform roots or `tls_ca_cert_path`. No mTLS (not offered by OpenShell). |
| `JWT_KEY_FILE` or `JWKS_URL` | Gateway public signing key (PEM) or JWKS JSON file, or an https JWKS endpoint. The operator supplies it; do not trust an unverified source. |
| `JWT_ISSUER` | `openshell-gateway:<gateway_id>`. Required with JWT validation. |
| `JWT_AUDIENCE` | Default `urn:openshell:extension:middleware:guardrails-check`; must equal the registration `audience`. Returned as `expected_audience` in Describe. |
| `ALLOW_INSECURE_TRANSPORT=1` | Allows plaintext, no token check, the demo checker, and an `http` checks URL with a token. Development only. |

JWT checks (all calls, including Describe): `typ=openshell-ext+jwt`, `alg=EdDSA` pinned (HS256 and `none` rejected), signature, `iss`, `aud`, `exp`. A repeated `jti` is accepted, per the OpenShell docs. With `JWKS_URL` the key set is cached for 5 minutes, and a token with an unknown `kid` refetches it at most once a minute (5 s timeout), so unauthenticated callers cannot drive outbound requests. Key and certificate files are re-checked for changes at most once a second. The header `authorization: Bearer` is assumed; the docs read did not name it, and it worked against the live gateway.

## Policy config (`network_middlewares.<id>.config`)
Unknown keys are rejected.

| Key | Values | Effect |
|---|---|---|
| `mode` | `enforce` (default), `observe` | `observe` records a finding and allows; never rewrites |
| `responses` | `skip` (default), `check` | `check` runs the NeMo output rails on responses. The server must have output rails. See [Responses](#responses) |
| `on_modified` | `deny` (default), `rewrite` | For a rail that masks content (NeMo `status: modified`). `rewrite` forwards the request with the last user message replaced by the masked text (for responses see [Responses](#responses)). Denies (`unmappable_rewrite`) unless the checked message is the last user message and has text to replace |
| `rail_types` | list of `input`, `output`, `dialog`, `retrieval`, `tool_call`, `tool_result` | Opt-in, requests only. Forwards the full history. Tool rails need NeMo 0.25.0 with the IORails engine. NeMo 0.25.0 and 0.24.0.dev0 reject `dialog` and `retrieval` (422, so the request fails closed) |
| `input_scope` | `latest_user` (default), `all_user_turns` | `all_user_turns` makes input rails see every user turn. One unsafe turn then denies every later request that carries it. With more than one user turn, a `modified` answer is denied |
| `tool_history` | `together` (default), `per_exchange` | `per_exchange` needs `tool_call` or `tool_result` in `rail_types`. See Behavior and the trade-offs under [Known limits](#known-limits) |
| `non_text_parts` | `deny` (default), `allow_text_only` | Messages with image, audio or file parts are denied, or checked on their text only |

For an agent that uses tools, this checks tool traffic and every user turn, and keeps check time flat as the session grows:
```yaml
rail_types: [input, tool_call, tool_result]
input_scope: all_user_turns
tool_history: per_exchange
```

## Deploy on OpenShift (TLS + JWT, Helm-managed gateway, chart 0.1.11)
1. Create the middleware namespace (the manifests use `openshell-guardrails-mw`) and build the image there: an OpenShift binary Docker build named `guardrails-mw`, from a directory holding `Dockerfile`, `pyproject.toml`, `uv.lock`, `guardrails_mw/` and the generated `gen/`. The image installs the runtime dependencies exactly as locked. Generate `gen/` with the same lock (`uv run bash scripts/gen_stubs.sh`).
2. Edit `deploy/k8s.yaml` for your NeMo URL, model and `JWT_ISSUER` (`gateway_id` is in the gateway config), then `oc apply -f deploy/k8s.yaml`. The tested NeMo service is plain HTTP, so the manifest sets `GUARDRAILS_ALLOW_HTTP=1`; with an `https` NeMo URL remove it and set `GUARDRAILS_CA_FILE` if the CA is private. The Service annotation makes the service CA issue Secret `guardrails-mw-tls`.
3. Copy the gateway's JWT **public** key (`public.pem` in the gateway's `openshell-jwt-keys` Secret) into ConfigMap `gateway-jwt-public` in the middleware namespace.
4. In the gateway namespace, create ConfigMap `guardrails-mw-ca` annotated `service.beta.openshift.io/inject-cabundle: "true"`.
5. Start the middleware first: the gateway aborts startup if `Describe` fails. Then merge `deploy/gateway-values.tls.example.yaml` into the gateway Helm values and `helm upgrade` (add `--force-conflicts` only if the gateway ConfigMap was ever edited by hand). The registration belongs in chart values: `helm upgrade` overwrites manual ConfigMap edits.
6. Attach the middleware to a sandbox with a policy like `deploy/policy.example.yaml`.

Upgrading from 0.3.x adds the response binding. The gateway and sandbox supervisors read it when they connect, so restart the gateway after deploying, then re-apply policies or recreate sandboxes. From the OpenShell docs, not tested here: to keep the middleware request-only, register it with `binding_policy = "allowlist"` and `bindings = ["http_request_pre_credentials"]`; a policy with `responses: check` is then silently not enforced on responses.

With `JWKS_URL` on a private CA, set `SSL_CERT_FILE` to its bundle (`GUARDRAILS_CA_FILE` covers only the checks URL).
7. Rollback: `helm rollback <release> <revision>`.

`deploy/k8s.yaml` runs 2 replicas with a PodDisruptionBudget, a restricted security context (non-root, no privilege escalation, all capabilities dropped, read-only root filesystem, RuntimeDefault seccomp) and no service account token. The server certificate and the JWT key file are re-read when the files change. `deploy/networkpolicy.example.yaml` limits ingress to the gateway and sandbox namespaces and egress to DNS and NeMo; edit its placeholders before applying.

`deploy/gateway.toml.example` shows the same registration for a gateway configured by TOML file.

### Guarding upstreams with a private CA
A guarded call to an in-cluster HTTPS service whose certificate is signed by the OpenShift service CA fails by default (empty reply, `NET:FAIL`): the sandbox supervisor does not trust that CA. Fix, verified on 0.1.11: put the CA certificate in a ConfigMap (key `ca.crt`) in the gateway namespace, set the chart value `supervisor.network.additionalCaConfigMapName`, upgrade (the gateway restarts) and recreate sandboxes. The sandbox policy also needs `allowed_ips` for the service's cluster IP. Every sandbox created afterwards trusts that CA for its upstream connections.

## Test status
Environment: OpenShift with OpenShell 0.1.11; NeMo Guardrails 0.24.0.dev0 (RHOAI image) and 0.25.0 (pip and test image). `/v1/checks` does not exist in 0.17.0. "Real judge" means `thinkingmachines/Inkling-2-Mini` on vLLM behind a 0.25.0 test NeMo (`deploy/test-nemo-llm/`). "Testbed" is the controllable HTTPS upstream and checks proxy in `deploy/testbed/`. All cases are small and hand-written: they test the wiring, not detection quality. Rows marked 0.4.0 were run in sandboxes or on the cluster on 2026-12-04.

| Behavior | Verified | Where |
|---|---|---|
| 0.4.0: responses blocked (chat text, reasoning, HTML page, 500 error body), clean, 204, 404 and `HEAD` delivered; binary, gzip, SSE and over-limit blocked; chunked over-limit gets 502; request checks unaffected | Yes | Sandbox, testbed upstream, masking test NeMo |
| 0.4.0: response `rewrite` (incl. multi-byte text, `ETag` removed), `unmappable_rewrite`, `observe`, `allow_text_only`, `responses: skip` | Yes (with the row above, 31 of 31) | Sandbox, masking test NeMo |
| 0.4.0: output rails judged by a model: clean reply and clean tool call allowed, leaked secret and exfiltrating tool call blocked; a real chat completion delivered | Yes | Sandbox, real judge; same cases on the RHOAI image with that judge |
| 0.4.0: `input` + `tool_call` + `tool_result` with `all_user_turns`, both `tool_history` modes, incl. 8 clean exchanges; model upstream with default options | Yes | Sandbox, real judge |
| 0.4.0: tool rails on the RHOAI NeMo image (0.24.0.dev0) | **Not supported**: it rejects `tool_call` / `tool_result` (422), so such policies fail closed (`middleware_failed`) | Sandbox |
| 0.4.0: a rail type the server has no rails for (output checks on the RHOAI regex server) fails closed | Yes (502) | Sandbox |
| 0.4.0: `https` checks URL with `GUARDRAILS_CA_FILE` and `GUARDRAILS_TOKEN`; wrong token, missing CA, redirect, slow server fail closed; empty `modified` answer denied | Yes | Sandbox, testbed checks proxy |
| 0.4.0: timeout while waiting for a free check slot; pass cache expiry | Yes | Sandbox, testbed checks proxy (cache: real judge) |
| 0.4.0: certificate rotation (service CA reissue) and JWT key file reload, without restarts | Yes | Cluster and sandbox |
| 0.4.0: `JWKS_URL` (https, private CA through `SSL_CERT_FILE`); 25 unknown key ids caused 2 fetches (cache load and one refresh) | Yes | Cluster; JWKS served by the testbed |
| 0.4.0: TLS + JWT from the live gateway; plaintext, missing token and bogus token rejected | Yes | Live gateway; port-forward to a pod |
| 0.4.0: SIGTERM exits with code 0; rolling restart under clean traffic, 300 of 300 got 200 | Yes | Cluster, sandbox |
| 0.4.0: `deploy/networkpolicy.example.yaml`: checks work; other ingress and egress blocked | Yes | Cluster, RHOAI regex NeMo |
| 0.4.0: `observe` mode, image part denied, `allow_text_only` on requests | Yes | Sandbox |
| Allow and deny on input (PII, secret keyword), unguarded host unaffected, non-chat JSON | Yes | Sandbox, RHOAI NeMo |
| 0.3.0: fail closed with the middleware scaled to 0, and recovery | Yes | Sandbox (403 `middleware_failed`) |
| 0.3.0: request rewrite masks SSN (incl. multi-byte text); `Content-Digest` handling; `unmappable_rewrite` cases | Yes, 11 of 11 | Sandbox, masking test NeMo |
| 0.3.0: PII in top-level `system`, `metadata` and message `name` denied; duplicate keys, null role, gzip and unknown policy keys rejected | Yes | Sandbox, live gateway |
| 0.3.0: hardened `deploy/k8s.yaml` under the `restricted` pod security profile; audit log lines | Yes | Cluster |
| Guarded calls to an upstream with a private CA, through the gateway chart value | Yes | Sandbox (also every testbed case) |
| `dialog` / `retrieval` rail types | Rejected by both tested servers | Direct calls |
| Response checks when a response stream crosses a middleware restart | Not verified | |
| Judge accuracy | Not tested (out of scope) | |

### Measured latency and load
Input check with the real judge, 30 calls over `oc port-forward`: NeMo alone p50 744 ms, p95 760 ms; through the middleware p50 749 ms, p95 757 ms. With regex rails only, sandbox requests took about 60 ms with or without the middleware.

**Regex rails, 2 replicas, sandbox:** 8, 32 and 64 concurrent denied bodies all answered correctly; p50 0.11 / 0.30 / 0.53 s, max 0.94 s.

**Tool history, real judge, growing clean session, 5 s per-call timeout, sandbox:**

| Tool exchanges | `together` | `per_exchange` |
|---|---|---|
| 1 to 3 | 2.8, 3.5, 4.4 s | 3.0, 3.6, 3.4 s |
| 4 and more | denied at 5 s (`middleware_failed`) | 2.4 to 3.7 s up to 12 |

`per_exchange` with nothing cached: 8 exchanges 4.1 s, 16 took 6.9 s, 32 was denied at 10 s (the registration `timeout`) and passed on retry in 2.1 s.

0.3.0 runs every check of a request in parallel (conversation and exchanges together). `per_exchange` with nothing cached, two runs each, same judge on a different day: 1 exchange 1.6 / 2.2 s, 2: 2.4 / 1.9 s, 3: 2.0 / 2.0 s, 8: 4.0 / 3.6 s, 16: 5.6 / 5.9 s. The judge is shared, so compare trends, not single values.

**Concurrency with the real judge (one request = input check plus one tool exchange), sandbox:**

| Concurrent requests | 5 s timeout, two runs (allowed / sent) | 20 s timeout, one run |
|---|---|---|
| 1 | 1/1 (second run) | 1/1 |
| 4 | 4/4, then 2/4 | 4/4 |
| 8 | 0/8, then 8/8 | 8/8, max 6.1 s |
| 16 | 0/16, 0/16 | 16/16, max 7.1 s |

All requests were safe; every one not allowed was a fail-closed denial. Some allowed requests got 429 from the public echo (inferred upstream rate limit). Judge calls logged by NeMo during the later runs: p50 1.5 s, p95 9.6 s, max 19.7 s. The judge is a single shared model, so results vary between runs. Size `GUARDRAILS_TIMEOUT_S` and the registration `timeout` to your judge's tail latency.

## Known limits
### Addressed by opt-in options or deployment changes
| Earlier limit | Now | What remains |
|---|---|---|
| Input rails saw only the latest user message | `input_scope: all_user_turns` | Off by default. Judge accuracy on joined turns is untested; masked content cannot be rewritten |
| Tool history cost blocked sessions from the 4th exchange | `tool_history: per_exchange` | Off by default. Assumes tool rails can judge one exchange on its own. A passed exchange is not rechecked for the cache TTL, including after a server rail change. The cache is per process. Large cold histories can still time out |
| One replica; restarts dropped checks | 2 replicas, graceful SIGTERM, PodDisruptionBudget | NeMo and the judge are still single points of failure |
| Concurrency capped by 16 worker threads | `MAX_WORKERS`, default 64 | Throughput is bounded by NeMo and the judge |
| Static certificate and key | Files re-read on change | Verified on the cluster |

### Remaining
- **Opt-in checks.** Without `rail_types`, and with `rail_types: [input]`, tool calls and results in requests are not checked. Responses are not checked without `responses: check`.
- **What the conversation rails read.** Tool definitions (`tools`) reach only the `tool_call` rail. `system` and assistant messages inside `messages` are sent as history; whether a rail reads them depends on the server config. Top-level key names are not checked, only their values.
- **Extra call.** A body with text outside the messages costs one more NeMo call (run in parallel, and skipped when the same text passed within `GUARDRAILS_CACHE_TTL_S`).
- **No streaming responses.** With `responses: check`, streamed replies are blocked: agents must call models with `stream: false`.
- **Response context.** Output rails see only the reply, not the request that led to it. Tool calls in a response are judged as text by the output rails, not by the `tool_call` rail, which needs tool definitions the response hook does not get.
- **Compression.** Because the middleware declares a response binding, upstreams of guarded endpoints receive `Accept-Encoding: identity`, even with `responses: skip` (observed in a sandbox).
- **No findings export.** Verdicts reach OpenShell as middleware diagnostics; there is no OTEL or OCSF emission from the middleware itself.
- **Default config required.** With `guardrails` omitted, `/v1/checks` returns 422 unless the server has a default config (`--default-config-id <id>`; the RHOAI operator sets `default: true`). Every request is then denied.
- **No rail evidence.** `passed` carries no per-rail evidence on the OSS server, so a server with zero rails also returns `passed`. A missing `status` or empty `rails_status` is denied (`no_rails_evidence`).
- **Rewrite scope.** Only the last user message is masked.
- **Non-text content.** Text parts are flattened for the check. Images, audio and files are denied (`non_text_content`); with `allow_text_only` they pass unevaluated.
- **Tool rail server requirements.** NeMo 0.25.0 (the tested RHOAI 0.24.0.dev0 image does not support them), `NEMO_GUARDRAILS_IORAILS_ENGINE=1` and a config whose tool flows are `tool call validation` / `tool result validation`, with LLM-judged checks attached through `per_tool`. The server rejects `name` on messages (the middleware drops it) and `tools` unless `tool_call` is requested.
- **Judge behavior.** With a low output cap (`max_tokens: 50`) the tested reasoning judge returned no content. An unparseable tool verdict fails closed. Slow judge calls turn into denials.
- **Availability.** If the middleware or NeMo is down or slow, all guarded traffic is blocked.
- **OpenShell coverage.** WebSocket traffic and `tls: skip` are outside what this middleware inspects. Compressed and over-limit bodies are denied (`body_not_inspectable`): OpenShell offers no whole-body mode for them (gzip verified in a sandbox).

AI agents: see `AGENTS.md` for how to run, test and deploy.

## License
[Apache License 2.0](LICENSE). The OpenShell protos fetched by `scripts/gen_stubs.sh` are NVIDIA's, also Apache-2.0, and are not stored in this repo.
