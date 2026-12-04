"""The response hook over gRPC, against the recording fake checks server."""
import pytest

from guardrails_mw._proto import ext, pb

TOOL = {"id": "c", "type": "function", "function": {"name": "run", "arguments": "bad"}}


def completion(content, **message):
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": content, **message}}]}


@pytest.fixture
def mw(fake_nemo, middleware):
    return middleware(fake_nemo.url)


def test_describe_declares_both_http_bindings(mw):
    gateway = ext.PeerMetadata(supported_capabilities=["openshell.supervisor-middleware.contract"])
    bindings = mw.control.Describe(pb.MiddlewareDescribeRequest(gateway=gateway)).bindings
    assert [(b.operation, b.phase) for b in bindings] == [
        (pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST, pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS),
        (pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_RESPONSE, pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_RETURN)]


def test_skip_policy_does_not_inspect(mw, fake_nemo):
    assert mw.respond(completion("bad"), responses="skip") == ("SKIP", None)
    assert fake_nemo.payloads == []


@pytest.mark.parametrize("body, outcome", [
    (completion("fine"), ("PASS", None)),
    (completion("bad"), ("DENY", "fake_rail")),
    (completion(None, tool_calls=[TOOL]), ("DENY", "fake_rail")),
    (completion("fine", reasoning_content="bad"), ("DENY", "fake_rail")),
    (b"a bad web page", ("DENY", "fake_rail")),
    (completion("mask me"), ("DENY", "status_modified")),
    (completion("nostatus"), ("DENY", "no_rails_evidence")),
    (b"\x00\x01", ("DENY", "non_text_content")),
    (b"x" * 262145, ("DENY", "body_over_limit")),
    (b"", ("PASS", None)),
])
def test_decisions(mw, body, outcome):
    assert mw.respond(body) == outcome


def test_get_responses_are_checked(mw):
    assert mw.respond(b"bad", method="GET") == ("DENY", "fake_rail")


def test_rewrite_removes_integrity_headers(mw):
    result = mw.response_results(completion("mask me"), on_modified="rewrite", headers=["etag", "content-digest", "x-a"])
    body = result[-1].whole_body_result
    assert b'"[X]"' in body.replacement
    assert [m.remove.name for m in body.header_mutations] == ["content-digest", "etag"]


def test_masked_tool_call_cannot_be_rewritten(mw):
    call = {"function": {"name": "run", "arguments": "mask"}}
    assert mw.respond(completion("fine", tool_calls=[call]), on_modified="rewrite") == ("DENY", "unmappable_rewrite")


def test_observe_records_and_delivers(mw):
    result = mw.response_results(completion("bad"), mode="observe")[-1].whole_body_result
    assert result.WhichOneof("body") == "unchanged" and result.diagnostics.reason_code == "guardrail_observed"


@pytest.mark.parametrize("reason, outcome", [
    (pb.HTTP_BODY_UNAVAILABLE_REASON_BODYLESS, "SKIP"),
    (pb.HTTP_BODY_UNAVAILABLE_REASON_OPEN_ENDED, "DENY"),
    (pb.HTTP_BODY_UNAVAILABLE_REASON_ENCODED, "DENY"),
    (pb.HTTP_BODY_UNAVAILABLE_REASON_OVER_LIMIT, "DENY"),
])
def test_bodies_that_cannot_be_inspected(mw, reason, outcome):
    assert mw.respond(None, body_modes=(), unavailable=reason)[0] == outcome


def test_invalid_config_blocks(mw):
    assert mw.respond(completion("fine"), responses="yes") == ("DENY", "invalid_config")


def test_unreachable_checks_server_fails_the_stream(middleware):
    assert middleware("http://127.0.0.1:9/v1/checks").respond(completion("fine"))[0] == "RPC_ERROR"
