# Test status

[Back to the README](../README.md). How to run the tests: [testing.md](testing.md).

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
