"""The OpenShell contract over gRPC, against an in-process middleware and a fake checks server."""
import json

import pytest
from google.protobuf import struct_pb2

from guardrails_mw import __version__
from guardrails_mw._proto import ext, pb
from tests.helpers import tool_call, tool_result, user

CONTRACT = "openshell.supervisor-middleware.contract"
HOOKS = "openshell.supervisor-middleware.http-hooks"


def struct(**values):
    s = struct_pb2.Struct()
    s.update(values)
    return s


def test_describe(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    gateway = ext.PeerMetadata(protocol_version=ext.ProtocolVersion(major=1, minor=0),
                               supported_capabilities=[CONTRACT, HOOKS], required_capabilities=[CONTRACT])
    manifest = mw.control.Describe(pb.MiddlewareDescribeRequest(gateway=gateway), timeout=5)
    assert manifest.name == "guardrails-check"
    assert list(manifest.extension.required_capabilities) == [CONTRACT, HOOKS]
    assert manifest.extension.implementation_version == __version__
    assert manifest.bindings[0].max_payload_bytes == 262144


@pytest.mark.parametrize("config, valid", [
    ({"mode": "enforce"}, True),
    ({"rail_types": ["tool_call", "tool_result"]}, True),  # lists arrive as protobuf ListValue
    ({"mode": "nope"}, False),
    ({"rail_types": ["bogus"]}, False),
    ({"rail_type": ["input"]}, False),
])
def test_validate_config(fake_nemo, middleware, config, valid):
    mw = middleware(fake_nemo.url)
    answer = mw.control.ValidateConfig(pb.ValidateConfigRequest(config=struct(**config), middleware_name="guardrails-check"))
    assert answer.valid is valid and bool(answer.reason) is not valid


@pytest.mark.parametrize("body, config, outcome", [
    ({"messages": [user("hello")]}, {}, ("PASS", None)),
    ({"messages": [user("this is bad")]}, {}, ("DENY", "fake_rail")),
    ({"p": "bad"}, {"mode": "observe"}, ("PASS", None)),
    ({"messages": [user("nostatus")]}, {}, ("DENY", "no_rails_evidence")),
    ({"messages": [user("mask me")]}, {}, ("DENY", "status_modified")),
    ({"messages": [user("spurious")]}, {}, ("PASS", None)),
    ({"messages": [user("hi")]}, {"rail_type": ["input"]}, ("DENY", "invalid_config")),
])
def test_decisions(fake_nemo, middleware, body, config, outcome):
    assert middleware(fake_nemo.url).run(body, **config) == outcome


def test_safe_methods_and_uninspectable_bodies(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    get = mw.results(None, method="GET")
    assert len(get) == 1 and get[0].preflight_result.HasField("continue_without_body")
    no_body_mode = mw.results(None, body_modes=())
    assert no_body_mode[0].deny.diagnostics.reason_code == "body_not_inspectable"
    assert fake_nemo.payloads == []


def test_default_trims_to_last_user_and_drops_name(fake_nemo, middleware):
    body = {"messages": [user("hi"), tool_call("c1", "{}"), tool_result("c1", "ok", name="f")]}
    assert middleware(fake_nemo.url).run(body) == ("PASS", None)
    conversation = [p for p in fake_nemo.payloads if p["messages"] != [user("f")]]  # the other call checks `name`
    assert conversation == [{"model": "m", "messages": [user("hi")]}]


def test_rail_types_forward_the_history(fake_nemo, middleware):
    body = {"messages": [user("hi"), tool_call("c1", "{}"), tool_result("c1", "ok", name="f")]}
    middleware(fake_nemo.url).run(body, rail_types=["tool_call", "tool_result"])
    [sent] = fake_nemo.payloads
    assert sent["guardrails"] == {"rail_types": ["tool_call", "tool_result"]}
    assert sent["messages"][1]["tool_calls"][0]["id"] == "c1" and sent["messages"][2] == tool_result("c1", "ok")


def test_text_outside_messages_is_checked(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    assert mw.run({"system": "bad", "messages": [user("hello")]}) == ("DENY", "fake_rail")
    assert mw.run({"metadata": {"note": "bad"}, "messages": [user("hello")]})[0] == "DENY"


def test_duplicate_keys_never_reach_the_server(fake_nemo, middleware):
    raw = b'{"messages":[{"role":"user","content":"bad"}],"messages":[{"role":"user","content":"hi"}]}'
    assert middleware(fake_nemo.url).run(raw) == ("DENY", "ambiguous_json")
    assert fake_nemo.payloads == []


def test_rewrite(fake_nemo, middleware):
    mw = middleware(fake_nemo.url)
    kind, new_body = mw.run({"messages": [user("mask me")], "temperature": 0.2}, on_modified="rewrite")
    assert kind == "REWRITE" and new_body == {"messages": [user("[X]")], "temperature": 0.2}
    raw = mw.results({"messages": [user("mask me")]}, on_modified="rewrite")[-1].whole_body_result.replacement
    assert json.loads(raw)["messages"][0]["content"] == "[X]"
