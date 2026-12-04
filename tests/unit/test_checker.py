import json
import threading
import time

import pytest

from guardrails_mw.checker import Call, Decision, GuardrailChecker, interpret
from guardrails_mw.client import GuardrailsError
from guardrails_mw.messages import parse_body
from guardrails_mw.policy import Policy, parse_policy
from guardrails_mw.settings import Settings

U = {"role": "user", "content": "hi"}
CALL = {"role": "assistant", "content": None, "tool_calls": [
    {"id": "1", "type": "function", "function": {"name": "sh", "arguments": '{"cmd": "rm -rf /"}'}}]}
RESULT = {"role": "tool", "tool_call_id": "1", "content": "done"}


class FakeClient:
    """Answers with `answer(payload)` and records every payload."""

    def __init__(self, answer=lambda payload: {"status": "passed"}):
        self.answer = answer
        self.payloads = []
        self.lock = threading.Lock()

    def check(self, payload):
        with self.lock:
            self.payloads.append(payload)
        return self.answer(payload)


def checker(client, **settings):
    s = Settings(guardrails_url="https://nemo/v1/checks", guardrails_model="m", **settings)
    return GuardrailChecker(s, client=client)


def run(client, obj, **config):
    return checker(client).check(parse_body(json.dumps(obj).encode()), parse_policy(config))


def text_of(payload):
    return " ".join(m["content"] for m in payload["messages"] if m.get("content"))


# -- answers -------------------------------------------------------------------
CONVERSATION = Call({"messages": [U]}, "hi", maps_to_last_user=True, cacheable=False)


@pytest.mark.parametrize("answer, decision, label", [
    ({"status": "passed"}, Decision.ALLOW, ""),
    ({"status": "success", "rails_status": {"a": {"status": "success"}}}, Decision.ALLOW, ""),
    ({"status": "success", "rails_status": {}}, Decision.DENY, "no_rails_evidence"),
    ({}, Decision.DENY, "no_rails_evidence"),
    ({"status": "blocked", "rail": "pii check"}, Decision.DENY, "pii_check"),
    ({"status": "blocked", "rails_status": {"a": {"status": "blocked"}}}, Decision.DENY, "a"),
    ({"status": "weird"}, Decision.DENY, "status_weird"),
    ({"status": "blocked", "rail": {"not": "a string"}}, Decision.DENY, "{'not':_'a_string'}"),
])
def test_interpret(answer, decision, label):
    verdict = interpret(answer, CONVERSATION, Policy())
    assert (verdict.decision, verdict.label) == (decision, label)


def test_modified_is_spurious_only_when_text_is_unchanged():
    assert interpret({"status": "modified", "content": " hi "}, CONVERSATION, Policy()).decision is Decision.ALLOW
    assert interpret({"status": "modified", "content": "[X]"}, CONVERSATION, Policy()).label == "status_modified"


def test_modified_with_no_text_is_not_spurious():
    """Regression: a tool call has no content, and `modified` with empty content used to pass."""
    client = FakeClient(lambda p: {"status": "modified", "content": None})
    for config in ({"rail_types": ["tool_call"]}, {"rail_types": ["tool_call"], "tool_history": "per_exchange"}):
        assert run(client, {"messages": [U, CALL]}, **config).decision is Decision.DENY


def test_rewrite_only_maps_to_the_last_user_message():
    client = FakeClient(lambda p: {"status": "modified", "content": "[X]"})
    verdict = run(client, {"messages": [U]}, on_modified="rewrite")
    assert verdict.decision is Decision.REWRITE and verdict.rewritten_text == "[X]"
    # With rail_types the history is not trimmed: the checked message is the tool result.
    verdict = run(client, {"messages": [U, CALL, RESULT]}, on_modified="rewrite", rail_types=["input"])
    assert (verdict.decision, verdict.label) == (Decision.DENY, "unmappable_rewrite")
    verdict = run(client, {"prompt": "hi"}, on_modified="rewrite")
    assert (verdict.decision, verdict.label) == (Decision.DENY, "unmappable_rewrite")


# -- requests that never reach the server -----------------------------------------
@pytest.mark.parametrize("raw, label", [
    (b'{"messages":[{"role":"user","content":"x"}],"messages":[{"role":"user","content":"hi"}]}', "ambiguous_json"),
    (b'{"messages":[{"role":"user","content":"hi"},{"role":1,"content":"x"}]}', "malformed_messages"),
    (b'{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"x"}}]}]}', "non_text_content"),
])
def test_denied_before_any_call(raw, label):
    client = FakeClient()
    verdict = checker(client).check(parse_body(raw), Policy())
    assert (verdict.decision, verdict.label) == (Decision.DENY, label)
    assert client.payloads == []


# -- text outside the messages ----------------------------------------------------
def test_extra_text_is_checked_and_can_deny():
    client = FakeClient(lambda p: {"status": "blocked", "rail": "pii"} if "123-45" in text_of(p) else {"status": "passed"})
    verdict = run(client, {"system": "ssn 123-45-6789", "messages": [U]})
    assert verdict.decision is Decision.DENY
    assert sorted(text_of(p) for p in client.payloads) == ["hi", "ssn 123-45-6789"]


def test_extra_text_uses_conversation_rails_and_cache():
    client = FakeClient()
    c = checker(client)
    obj = {"metadata": {"k": "v"}, "messages": [U, CALL]}
    policy = parse_policy({"rail_types": ["input", "tool_call"]})
    c.check(parse_body(json.dumps(obj).encode()), policy)
    extra = [p for p in client.payloads if text_of(p) == "k\nv"]
    assert extra and extra[0]["guardrails"] == {"rail_types": ["input"]}
    client.payloads.clear()
    c.check(parse_body(json.dumps(obj).encode()), policy)
    assert [text_of(p) for p in client.payloads] == ["hi"]  # the passed extra text is cached


def test_extra_text_skipped_for_tool_only_policies():
    client = FakeClient()
    run(client, {"system": "x", "messages": [U, CALL]}, rail_types=["tool_call"])
    assert len(client.payloads) == 1


# -- execution ---------------------------------------------------------------------
def test_errors_propagate_so_the_supervisor_fails_closed():
    def broken(payload):
        raise GuardrailsError("down")
    with pytest.raises(GuardrailsError):
        run(FakeClient(broken), {"messages": [U]})


def test_waiting_for_a_slot_counts_against_the_timeout():
    release = threading.Event()

    def slow(payload):
        release.wait(2)
        return {"status": "passed"}

    c = checker(FakeClient(slow), max_inflight_checks=1, guardrails_timeout_s=0.2)
    body = parse_body(json.dumps({"messages": [U]}).encode())
    first = threading.Thread(target=c.check, args=(body, Policy()))
    first.start()
    time.sleep(0.05)
    try:
        with pytest.raises(GuardrailsError, match="no free check slot"):
            c.check(body, Policy())
    finally:
        release.set()
        first.join()


def test_demo_mode_uses_policy_patterns():
    c = GuardrailChecker(Settings(allow_insecure=True))
    raw = parse_body(b'{"messages":[{"role":"user","content":"my api_key"}]}')
    assert c.check(raw, parse_policy({"patterns": {"secret": "api_key"}})).label == "secret"
    assert c.check(raw, Policy()).decision is Decision.ALLOW
