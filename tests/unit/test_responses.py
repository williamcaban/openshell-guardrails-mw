"""Parsing and rewriting response bodies, and the calls planned for them."""
import json

import pytest

from guardrails_mw import messages
from guardrails_mw.checker import GuardrailChecker
from guardrails_mw.settings import Settings


def completion(*contents, **message):
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "m",
            "choices": [{"index": i, "finish_reason": "stop", "message": {"role": "assistant", "content": c, **message}}
                        for i, c in enumerate(contents)]}


def parse(obj):
    return messages.parse_response(json.dumps(obj).encode())


def test_chat_completion_text_without_envelope():
    body = parse(completion("hello"))
    assert (body.texts, body.extra_text, body.rewritable, body.has_non_text_parts) == (["hello"], "", True, False)


def test_every_choice_is_judged_and_only_one_can_be_rewritten():
    body = parse(completion("a", "b"))
    assert body.texts == ["a", "b"] and not body.rewritable


def test_tool_calls_and_other_output_are_extra_text():
    call = {"id": "call_1", "type": "function", "function": {"name": "run_sql", "arguments": '{"q":"DROP"}'}}
    body = parse(completion(None, tool_calls=[call], reasoning_content="thinking", refusal=None))
    assert body.texts == [] and not body.rewritable
    assert body.extra_text == 'tool call run_sql: {"q":"DROP"}\nthinking'


def test_unknown_fields_are_checked():
    obj = completion("ok")
    obj["note"] = "top"
    obj["choices"][0]["other"] = "choice"
    assert {"top", "choice"} <= set(parse(obj).extra_text.split("\n"))


@pytest.mark.parametrize("raw, texts", [
    (b"<html>plain page</html>", ["<html>plain page</html>"]),
    (b'{"content":[{"type":"text","text":"hi"}]}', ["content\ntype\ntext\ntext\nhi"]),
    (b'{"choices":[{"text":"legacy"}]}', ["choices\ntext\nlegacy"]),
    (b"", []),
    (b"{}", []),
])
def test_other_bodies_are_one_text(raw, texts):
    body = messages.parse_response(raw)
    assert body.texts == texts and not body.rewritable and not body.has_non_text_parts


@pytest.mark.parametrize("raw", [b"\x89PNG\r\n\x1a\n\x00\x00", b"\xff\xfe"])
def test_binary_bodies_are_flagged(raw):
    assert messages.parse_response(raw).has_non_text_parts


def test_audio_output_is_flagged():
    assert parse(completion(None, audio={"data": "AAAA"})).has_non_text_parts


def test_duplicate_keys_are_ambiguous():
    assert messages.parse_response(b'{"choices":[],"choices":[]}').ambiguous


def test_rewrite_replaces_text_and_drops_logprobs():
    obj = completion("secret")
    obj["choices"][0]["logprobs"] = {"content": [{"token": "secret"}]}
    new = json.loads(messages.replace_response_content(parse(obj), "[X]"))
    assert new["choices"][0]["message"]["content"] == "[X]"
    assert new["choices"][0]["logprobs"] is None and new["id"] == "chatcmpl-1"


def test_rewrite_needs_a_single_text():
    assert messages.replace_response_content(parse(completion("a", "b")), "x") is None
    assert messages.replace_response_content(messages.parse_response(b"plain"), "x") is None


def test_response_calls_use_output_rails_whatever_the_request_rail_types():
    checker = GuardrailChecker(Settings(guardrails_url="http://127.0.0.1:9/v1/checks", guardrails_model="m"))
    calls = checker.plan_response(parse(completion("hi", reasoning="r")))
    assert [c.payload["guardrails"] for c in calls] == [{"rail_types": ["output"]}] * 2
    assert [c.payload["messages"] for c in calls] == [[{"role": "assistant", "content": t}] for t in ("hi", "r")]
    assert [c.rewritable for c in calls] == [True, False]
