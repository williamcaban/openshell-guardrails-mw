# openshell-guardrails-mw

[![ci](https://github.com/williamcaban/openshell-guardrails-mw/actions/workflows/ci.yml/badge.svg)](https://github.com/williamcaban/openshell-guardrails-mw/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Guardrails for agents running in [OpenShell](https://github.com/NVIDIA/OpenShell) sandboxes. This supervisor
middleware sends the HTTP requests an agent makes, and optionally the responses it gets back, to a
NeMo Guardrails `POST /v1/checks` endpoint, and blocks whatever the rails do not pass. The agent needs
no code changes, and the rails are configured on the NeMo server.

**Status: experimental.** Request and response checks work end to end through a real OpenShell 0.1.11
gateway and sandbox with TLS + JWT. Read [test status](docs/test-status.md) and the
[remaining limits](docs/roadmap.md#remaining-limits) before relying on it. By default only the
latest user message and text outside the messages are checked; tool traffic, earlier user turns and
responses need the [policy options](#policy-network_middlewaresidconfig) below.

> OpenShell supervisor middleware is a research preview; its contracts may change
> without compatibility guarantees. The gRPC stubs are generated from OpenShell commit
> `1baf3f5`. The two protos used are identical in releases 0.1.9 and 0.1.11.

## What it does
- **Checks requests:** chat messages, text outside them such as `system` and `metadata`, and non-chat bodies. Tool calls and tool results are opt-in.
- **Checks responses** (opt-in): model replies, tool calls, web pages and error bodies, with the output rails. Streamed replies are blocked.
- **Decides:** allow, block, or forward a masked rewrite. `observe` mode records findings without blocking.
- **Fails closed:** an unreachable or slow NeMo, an unexpected answer or an uninspectable body blocks the traffic.
- **Secure by default:** refuses to start without TLS, gateway JWT validation and an `https` checks URL.

## Architecture
![Request and response paths: sandbox agent, OpenShell supervisor, guardrails middleware, NeMo Guardrails /v1/checks](docs/architecture.svg)

The supervisor applies network policy first, then sends the request body to this middleware. The middleware posts the messages to NeMo `/v1/checks` and returns a verdict: allow, deny (403 `middleware_denied`), or allow with a rewritten body (`on_modified: rewrite`). With `responses: check`, the upstream's response body takes the same two hops before the sandbox receives it. Middleware errors and timeouts fail closed: 403 `middleware_failed` for a request, 502 `response_delivery_failed` for a response. TLS + JWT secures the supervisor-to-middleware link. The middleware-to-NeMo hop is HTTPS unless plaintext is opted into; in the committed OpenShift manifest it is plain HTTP inside the cluster.

## Documentation
| Document | Contents |
|---|---|
| [Request behavior](docs/behavior.md) | How a request body is read, what is sent to NeMo, and when it is denied or rewritten |
| [Response checks](docs/responses.md) | What `responses: check` inspects, delivers, rewrites and blocks |
| [Running the tests](docs/testing.md) | Test suites, local NeMo setup, benchmarks |
| [Test status](docs/test-status.md) | What has been verified, where, and what has not |
| [Latency and load](docs/performance.md) | Measurements and timeout sizing |
| [Roadmap and remaining limits](docs/roadmap.md) | Open items and known limits |
| [AGENTS.md](AGENTS.md) | How AI agents (and people) run, test and deploy this repo |

## Quick start
Needs Python 3.12 or later, [uv](https://docs.astral.sh/uv/), git and network access.
```bash
uv sync                          # creates .venv from uv.lock
uv run bash scripts/gen_stubs.sh # fetches the OpenShell protos at the pinned commit, writes gen/
uv run pytest -q                 # tests that need a NeMo server are skipped without one
```
To start the middleware locally without TLS, authentication or NeMo (development only; the built-in
demo regex is NOT a security control):
```bash
ALLOW_INSECURE_TRANSPORT=1 uv run python -m guardrails_mw --bind 127.0.0.1:50051
```

## Configuration

### Process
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

### Policy (`network_middlewares.<id>.config`)
Set per sandbox policy; [`deploy/policy.example.yaml`](deploy/policy.example.yaml) shows a complete one.
Unknown keys are rejected.

| Key | Values | Effect |
|---|---|---|
| `mode` | `enforce` (default), `observe` | `observe` records a finding and allows; never rewrites |
| `responses` | `skip` (default), `check` | `check` runs the NeMo output rails on responses. The server must have output rails. See [Response checks](docs/responses.md) |
| `on_modified` | `deny` (default), `rewrite` | For a rail that masks content (NeMo `status: modified`). `rewrite` forwards the request with the last user message replaced by the masked text (for responses see [Response checks](docs/responses.md)). Denies (`unmappable_rewrite`) unless the checked message is the last user message and has text to replace |
| `rail_types` | list of `input`, `output`, `dialog`, `retrieval`, `tool_call`, `tool_result` | Opt-in, requests only. Forwards the full history. Tool rails need NeMo 0.25.0 with the IORails engine. NeMo 0.25.0 and 0.24.0.dev0 reject `dialog` and `retrieval` (422, so the request fails closed) |
| `input_scope` | `latest_user` (default), `all_user_turns` | `all_user_turns` makes input rails see every user turn. One unsafe turn then denies every later request that carries it. With more than one user turn, a `modified` answer is denied |
| `tool_history` | `together` (default), `per_exchange` | `per_exchange` needs `tool_call` or `tool_result` in `rail_types`. See [Request behavior](docs/behavior.md) and the trade-offs in the [roadmap](docs/roadmap.md#addressed-with-caveats) |
| `non_text_parts` | `deny` (default), `allow_text_only` | Messages with image, audio or file parts are denied, or checked on their text only |

For an agent that uses tools, this checks tool traffic and every user turn, and keeps check time flat as the session grows:
```yaml
rail_types: [input, tool_call, tool_result]
input_scope: all_user_turns
tool_history: per_exchange
```

## Deploy on OpenShift
Tested with TLS + JWT on a Helm-managed gateway, chart 0.1.11.

1. Create the middleware namespace (the manifests use `openshell-guardrails-mw`) and build the image there: an OpenShift binary Docker build named `guardrails-mw`, from a directory holding `Dockerfile`, `pyproject.toml`, `uv.lock`, `guardrails_mw/` and the generated `gen/`. The image installs the runtime dependencies exactly as locked. Generate `gen/` with the same lock (`uv run bash scripts/gen_stubs.sh`).
2. Edit `deploy/k8s.yaml` for your NeMo URL, model and `JWT_ISSUER` (`gateway_id` is in the gateway config), then `oc apply -f deploy/k8s.yaml`. The tested NeMo service is plain HTTP, so the manifest sets `GUARDRAILS_ALLOW_HTTP=1`; with an `https` NeMo URL remove it and set `GUARDRAILS_CA_FILE` if the CA is private. The Service annotation makes the service CA issue Secret `guardrails-mw-tls`.
3. Copy the gateway's JWT **public** key (`public.pem` in the gateway's `openshell-jwt-keys` Secret) into ConfigMap `gateway-jwt-public` in the middleware namespace.
4. In the gateway namespace, create ConfigMap `guardrails-mw-ca` annotated `service.beta.openshift.io/inject-cabundle: "true"`.
5. Start the middleware first: the gateway aborts startup if `Describe` fails. Then merge `deploy/gateway-values.tls.example.yaml` into the gateway Helm values and `helm upgrade` (add `--force-conflicts` only if the gateway ConfigMap was ever edited by hand). The registration belongs in chart values: `helm upgrade` overwrites manual ConfigMap edits.
6. Attach the middleware to a sandbox with a policy like `deploy/policy.example.yaml`.
7. Rollback: `helm rollback <release> <revision>`.

`deploy/k8s.yaml` runs 2 replicas with a PodDisruptionBudget, a restricted security context (non-root, no privilege escalation, all capabilities dropped, read-only root filesystem, RuntimeDefault seccomp) and no service account token. The server certificate and the JWT key file are re-read when the files change. `deploy/networkpolicy.example.yaml` limits ingress to the gateway and sandbox namespaces and egress to DNS and NeMo; edit its placeholders before applying.

`deploy/gateway.toml.example` shows the same registration for a gateway configured by TOML file.

### Upgrading and variations
Upgrading from 0.3.x adds the response binding. The gateway and sandbox supervisors read it when they connect, so restart the gateway after deploying, then re-apply policies or recreate sandboxes. From the OpenShell docs, not tested here: to keep the middleware request-only, register it with `binding_policy = "allowlist"` and `bindings = ["http_request_pre_credentials"]`; a policy with `responses: check` is then silently not enforced on responses.

With `JWKS_URL` on a private CA, set `SSL_CERT_FILE` to its bundle (`GUARDRAILS_CA_FILE` covers only the checks URL).

### Guarding upstreams with a private CA
A guarded call to an in-cluster HTTPS service whose certificate is signed by the OpenShift service CA fails by default (empty reply, `NET:FAIL`): the sandbox supervisor does not trust that CA. Fix, verified on 0.1.11: put the CA certificate in a ConfigMap (key `ca.crt`) in the gateway namespace, set the chart value `supervisor.network.additionalCaConfigMapName`, upgrade (the gateway restarts) and recreate sandboxes. The sandbox policy also needs `allowed_ips` for the service's cluster IP. Every sandbox created afterwards trusts that CA for its upstream connections.

## Project layout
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
| `docs/` | Architecture diagram and the documents listed under [Documentation](#documentation) |
| `deploy/` | OpenShift manifests, network policy, gateway and policy examples, test NeMo servers (`test-nemo-mask/`, `test-nemo-llm/`) |
| `deploy/testbed/` | Test-only HTTPS upstream, checks proxy and JWKS server for cluster validation |
| `tests/` | pytest suites `unit/`, `integration/`, `nemo/`; `helpers.py` (in-process middleware, fake NeMo); NeMo test configs |

## License
[Apache License 2.0](LICENSE). The OpenShell protos fetched by `scripts/gen_stubs.sh` are NVIDIA's, also Apache-2.0, and are not stored in this repo.
