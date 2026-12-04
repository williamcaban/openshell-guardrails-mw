# Request behavior

[Back to the README](../README.md). Response checks are described in [responses.md](responses.md).

## Reading the request
- Binding: `HTTP_REQUEST`, `PRE_CREDENTIALS`, HTTP hooks (`HttpHooks.EvaluateHttpRequestHook`), whole-body mode, bodies up to 256 KiB.
- Requests with `GET`, `HEAD` and `OPTIONS` skip body inspection. WebSockets are not bound.
- The body is parsed once. JSON with duplicate keys, `NaN`/`Infinity` or extreme nesting is denied (`ambiguous_json`): the upstream parser could read different content than the rails saw. A `messages` entry that is not an object with a string `role` and string, list or null `content` is denied (`malformed_messages`).
- An invalid policy config is denied at preflight (`invalid_config`). Unknown config keys are invalid, so a typo cannot fall back to a weaker default.

## What is sent to NeMo
- By default it posts `{"model", "messages"}` with no `guardrails` object, so the server applies its own rails. Messages after the last user message are trimmed.
- With policy `rail_types`, it posts the whole message history plus `guardrails.rail_types` (and `tools` when `tool_call` is listed).
- With `input_scope: all_user_turns`, the text of every user turn is joined into the last user message before the check.
- With `tool_history: per_exchange`, conversation rails run on the non-tool messages and tool rails run on each tool exchange (preceding user message, assistant tool calls, their results). Passed exchanges are cached in process memory; denials are not.
- Text outside the forwarded message fields is checked as one extra user message with the conversation rails: top-level fields such as `system`, `metadata`, `user` or `prompt` next to `messages`, and message keys such as `name`. Not checked this way: `tools`, and fields that only select model behavior (`model`, `tool_choice`, `response_format`, `service_tier`, `reasoning_effort`, `modalities`, `thinking`, `stream_options`). Passes are cached like tool exchanges. Skipped when `rail_types` lists only tool rails.
- A body that is not a chat `messages` array is wrapped as a single user message holding every string in it, object keys included.
- All calls for one request run in parallel, at most `GUARDRAILS_PARALLEL_CHECKS` at once. The first denial decides.

## Decisions
- Allow: `status` is `passed` (OSS `/v1/checks`) or `success` (microservice and platform response shapes).
- Deny (`guardrail_blocked`): `blocked`, a missing or unknown status, and `modified` unless the content is unchanged or policy sets `on_modified: rewrite`. "Unchanged" needs text to compare: a `modified` answer for a message without text (an assistant tool call) denies.
- `on_modified: rewrite` applies only when the checked message is the request's last user message; otherwise the request is denied (`unmappable_rewrite`). A rewrite removes the `Content-Digest`, `Repr-Digest`, `Content-MD5` and `Digest` request headers, which would no longer match the body.

## Failures and logging
- NeMo unreachable, a timeout, a non-2xx status, a redirect (never followed) or an answer that is not a JSON object of at most 1 MiB raises an error, and the supervisor fails closed.
- Every decision is logged on the `guardrails_mw.audit` logger: decision, label, method, host, path, request id, sandbox id, milliseconds. Bodies and tokens are never logged.
