# Response checks

[Back to the README](../README.md). Request checks are described in [behavior.md](behavior.md).

## Rules
Bound as `HTTP_RESPONSE` / `PRE_RETURN` in whole-body mode, up to 256 KiB. Off unless the policy sets `responses: check`.
- Responses to every method and with every status are checked, with the NeMo `output` rails (`guardrails.rail_types: ["output"]`; the policy's `rail_types` apply to requests only).
- A chat completion (`choices[].message`): each choice's text is judged as one assistant message. Tool calls, refusals, reasoning and unknown fields are joined and judged as one more assistant message. Envelope fields (`id`, `object`, `created`, `model`, `system_fingerprint`, `service_tier`) are not.
- Any other body (HTML, plain text, other JSON shapes) is judged as one assistant message holding its text. Binary bodies and audio output are denied (`non_text_content`) unless `non_text_parts: allow_text_only`. A body with no text is allowed.
- Blocked: `403 middleware_denied`. `on_modified: rewrite` works only for a chat completion with one choice and text content; it removes `logprobs` and the `ETag`, digest and signature headers. Anything else masked is blocked (`unmappable_rewrite`).
- Blocked as `response_not_inspectable`: streamed (`text/event-stream`), encoded, partial, `no-transform` and declared over-limit responses. A chunked body that grows over the limit fails with `502 response_delivery_failed`. Bodyless responses (`HEAD`, 204, 304) pass.
- Errors (NeMo unreachable, a rail type with no configured rails) fail closed: `502 response_delivery_failed`.
- Blocking a response does not undo what the upstream already did, and a retry may repeat it.

## Enabling
```yaml
responses: check          # in network_middlewares.<id>.config
# on_modified: rewrite    # deliver masked text instead of blocking
```
The NeMo server must have output rails, and agents must call models with `stream: false`.
What was verified is listed in [test-status.md](test-status.md); open items are in [roadmap.md](roadmap.md).
