# Roadmap and remaining limits

[Back to the README](../README.md). No dates or releases are committed.

## Open items
| Item | State |
|---|---|
| Check streamed responses instead of blocking them (the protocol's `DUPLEX` body mode) | Not started |
| Verify a response check that is in progress while the middleware restarts | Not verified |
| Findings export (OTEL or OCSF) to a trace stack | Deferred to a separate project |
| Judge accuracy on a labelled set | Out of scope for this project |

## Remaining limits
### What is checked
- **Opt-in checks.** Without `rail_types`, and with `rail_types: [input]`, tool calls and results in requests are not checked. Responses are not checked without `responses: check`.
- **What the conversation rails read.** Tool definitions (`tools`) reach only the `tool_call` rail. `system` and assistant messages inside `messages` are sent as history; whether a rail reads them depends on the server config. Top-level key names are not checked, only their values.
- **Rewrite scope.** Only the last user message is masked.
- **Non-text content.** Text parts are flattened for the check. Images, audio and files are denied (`non_text_content`); with `allow_text_only` they pass unevaluated.
- **OpenShell coverage.** WebSocket traffic and `tls: skip` are outside what this middleware inspects. Compressed and over-limit bodies are denied (`body_not_inspectable`): OpenShell offers no whole-body mode for them (gzip verified in a sandbox).

### Responses
- **No streaming responses.** With `responses: check`, streamed replies are blocked: agents must call models with `stream: false`.
- **Response context.** Output rails see only the reply, not the request that led to it. Tool calls in a response are judged as text by the output rails, not by the `tool_call` rail, which needs tool definitions the response hook does not get.
- **Compression.** Because the middleware declares a response binding, upstreams of guarded endpoints receive `Accept-Encoding: identity`, even with `responses: skip` (observed in a sandbox).

### NeMo server and judge
- **Default config required.** With `guardrails` omitted, `/v1/checks` returns 422 unless the server has a default config (`--default-config-id <id>`; the RHOAI operator sets `default: true`). Every request is then denied.
- **No rail evidence.** `passed` carries no per-rail evidence on the OSS server, so a server with zero rails also returns `passed`. A missing `status` or empty `rails_status` is denied (`no_rails_evidence`).
- **Tool rail server requirements.** NeMo 0.25.0 (the tested RHOAI 0.24.0.dev0 image does not support them), `NEMO_GUARDRAILS_IORAILS_ENGINE=1` and a config whose tool flows are `tool call validation` / `tool result validation`, with LLM-judged checks attached through `per_tool`. The server rejects `name` on messages (the middleware drops it) and `tools` unless `tool_call` is requested.
- **Judge behavior.** With a low output cap (`max_tokens: 50`) the tested reasoning judge returned no content. An unparseable tool verdict fails closed. Slow judge calls turn into denials.
- **Extra call.** A body with text outside the messages costs one more NeMo call (run in parallel, and skipped when the same text passed within `GUARDRAILS_CACHE_TTL_S`).

### Operations
- **Availability.** If the middleware or NeMo is down or slow, all guarded traffic is blocked.
- **No findings export.** Verdicts reach OpenShell as middleware diagnostics; there is no OTEL or OCSF emission from the middleware itself.

## Addressed, with caveats
Earlier limits that now have an opt-in option or a deployment change.

| Earlier limit | Now | What remains |
|---|---|---|
| Input rails saw only the latest user message | `input_scope: all_user_turns` | Off by default. Judge accuracy on joined turns is untested; masked content cannot be rewritten |
| Tool history cost blocked sessions from the 4th exchange | `tool_history: per_exchange` | Off by default. Assumes tool rails can judge one exchange on its own. A passed exchange is not rechecked for the cache TTL, including after a server rail change. The cache is per process. Large cold histories can still time out |
| One replica; restarts dropped checks | 2 replicas, graceful SIGTERM, PodDisruptionBudget | NeMo and the judge are still single points of failure |
| Concurrency capped by 16 worker threads | `MAX_WORKERS`, default 64 | Throughput is bounded by NeMo and the judge |
| Static certificate and key | Files re-read on change | Verified on the cluster |
