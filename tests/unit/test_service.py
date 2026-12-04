"""The HTTP hook contract, driven directly (no gRPC transport). Needs the generated stubs in gen/."""
import json

from google.protobuf import struct_pb2

from guardrails_mw._proto import pb
from guardrails_mw.checker import ALLOW, Decision, Verdict, deny
from guardrails_mw.service import MAX_PAYLOAD, GuardrailsMiddleware
from guardrails_mw.settings import Settings


class FixedChecker:
    def __init__(self, verdict):
        self.verdict = verdict

    def check(self, body, policy):
        return self.verdict


def hook(verdict, body, config=None, headers=(), method="POST"):
    struct = struct_pb2.Struct()
    struct.update(config or {})

    def events():
        yield pb.HttpRequestHookEvent(preflight=pb.HttpRequestHookPreflight(
            request=pb.HttpRequestPreflightHead(
                target=pb.HttpRequestTarget(method=method, host="api.example.com", path="/v1/chat"),
                headers=[pb.HttpHeader(name=n, value=v) for n, v in headers]),
            config=struct, permitted_body_modes=[pb.HTTP_BODY_MODE_WHOLE_BODY],
            limits=pb.HttpBodyLimits(max_whole_body_bytes=MAX_PAYLOAD)))
        yield pb.HttpRequestHookEvent(whole_body=pb.HttpWholeBody(data=body))

    middleware = GuardrailsMiddleware(Settings(allow_insecure=True), FixedChecker(verdict))
    return list(middleware.EvaluateHttpRequestHook(events(), None))


CHAT = json.dumps({"messages": [{"role": "user", "content": "ssn 1"}]}).encode()
MASKED = Verdict(Decision.REWRITE, "mask", 1.0, rewritten_text="ssn [X]")


def test_allow_and_deny():
    assert hook(ALLOW, CHAT)[-1].whole_body_result.HasField("unchanged")
    denied = hook(deny("pii"), CHAT)[-1]
    assert denied.deny.diagnostics.reason_code == "guardrail_blocked"
    assert denied.deny.diagnostics.findings[0].label == "pii"


def test_rewrite_removes_integrity_headers_that_are_present():
    result = hook(MASKED, CHAT, headers=[("content-digest", "sha-256=:x:"), ("x-other", "1")])[-1].whole_body_result
    assert json.loads(result.replacement)["messages"][0]["content"] == "ssn [X]"
    assert [m.remove.name for m in result.header_mutations] == ["content-digest"]


def test_observe_reports_a_rewrite_without_changing_the_body():
    result = hook(MASKED, CHAT, config={"mode": "observe"})[-1].whole_body_result
    assert result.HasField("unchanged")
    assert result.diagnostics.reason_code == "guardrail_observed"
    assert result.diagnostics.findings[0].label == "mask"


def test_invalid_policy_denies_at_preflight():
    results = hook(ALLOW, CHAT, config={"mode": "enforce", "rail_type": ["input"]})
    assert len(results) == 1 and results[0].deny.diagnostics.reason_code == "invalid_config"


def test_safe_methods_skip_the_body():
    results = hook(deny("x"), b"", method="GET")
    assert len(results) == 1 and results[0].preflight_result.HasField("continue_without_body")


def test_oversized_body_is_denied():
    denied = hook(ALLOW, b"x" * (MAX_PAYLOAD + 1))[-1]
    assert denied.deny.diagnostics.findings[0].label == "body_over_limit"
