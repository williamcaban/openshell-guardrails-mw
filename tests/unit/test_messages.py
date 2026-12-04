import json

from guardrails_mw import messages
from guardrails_mw.messages import parse_body


def body(obj) -> bytes:
    return json.dumps(obj).encode()


def test_chat_body_forwards_only_message_keys_and_flattens_text_parts():
    b = parse_body(body({"model": "m", "messages": [
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]},
        {"role": "tool", "tool_call_id": "1", "content": "r", "name": "f"},
    ]}))
    assert b.is_chat and not b.ambiguous and not b.malformed_messages
    assert b.messages == [{"role": "user", "content": "a\nb"}, {"role": "tool", "tool_call_id": "1", "content": "r"}]


def test_text_outside_messages_is_collected():
    b = parse_body(body({
        "model": "gpt", "temperature": 0.2, "tool_choice": "auto", "tools": [{"description": "run sql"}],
        "system": "ssn 123-45-6789", "metadata": {"note": "secret", "key with data": 1},
        "messages": [{"role": "user", "content": "hi", "name": "alice"}],
    }))
    assert b.extra_text.split("\n") == ["ssn 123-45-6789", "note", "secret", "key with data", "alice"]


def test_only_setting_fields_means_no_extra_text():
    b = parse_body(body({"model": "m", "stream": True, "response_format": {"type": "json_object"},
                         "messages": [{"role": "user", "content": "hi"}]}))
    assert b.extra_text == ""


def test_duplicate_keys_are_ambiguous():
    b = parse_body(b'{"messages":[{"role":"user","content":"EVIL"}],"messages":[{"role":"user","content":"hi"}]}')
    assert b.ambiguous


def test_nan_and_deep_nesting_are_ambiguous():
    assert parse_body(b'{"messages":[{"role":"user","content":"x"}],"t":NaN}').ambiguous
    assert parse_body(b"[" * 100_000 + b"]" * 100_000).ambiguous


def test_malformed_messages():
    assert parse_body(body({"messages": [{"role": "user", "content": "hi"}, {"role": None, "content": "x"}]})).malformed_messages
    assert parse_body(body({"messages": [{"role": "user", "content": {"text": "x"}}]})).malformed_messages
    assert parse_body(body({"messages": ["just a string"]})).malformed_messages
    assert not parse_body(body({"messages": [{"role": "assistant", "content": None, "tool_calls": []}]})).malformed_messages


def test_non_chat_bodies_are_wrapped_with_every_string():
    b = parse_body(body({"prompt": "hello", "options": {"label": "x"}}))
    assert not b.is_chat
    assert b.messages == [{"role": "user", "content": "prompt\nhello\noptions\nlabel\nx"}]
    assert parse_body(b"plain \xff text").messages == [{"role": "user", "content": "plain � text"}]
    assert parse_body(body({"messages": []})).is_chat is False


def test_non_text_parts():
    image = {"type": "image_url", "image_url": {"url": "x"}}
    assert parse_body(body({"messages": [{"role": "user", "content": [image]}]})).has_non_text_parts
    bad_text = {"type": "text", "text": 5}
    assert parse_body(body({"messages": [{"role": "user", "content": [bad_text]}]})).has_non_text_parts
    assert not parse_body(body({"messages": [{"role": "user", "content": [{"type": "text", "text": "a"}]}]})).has_non_text_parts


def test_replace_last_user_content_keeps_the_original_body():
    b = parse_body(body({"messages": [{"role": "user", "content": "one"}, {"role": "user", "content": [
        {"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": "x"}}, {"type": "text", "text": "b"}]}]}))
    out = json.loads(messages.replace_last_user_content(b, "[X]"))
    assert out["messages"][1]["content"] == [{"type": "text", "text": "[X]"}, {"type": "image_url", "image_url": {"url": "x"}}]
    assert b.obj["messages"][1]["content"][0]["text"] == "a"  # not mutated


def test_replace_last_user_content_needs_a_chat_body():
    assert messages.replace_last_user_content(parse_body(body({"prompt": "x"})), "y") is None
    assert messages.replace_last_user_content(parse_body(body({"messages": [{"role": "assistant", "content": "x"}]})), "y") is None


def test_split_exchanges():
    u, a = {"role": "user", "content": "go"}, {"role": "assistant", "content": "ok"}
    call = {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]}
    result = {"role": "tool", "tool_call_id": "1", "content": "r"}
    orphan = {"role": "tool", "tool_call_id": "9", "content": "o"}
    rest, exchanges = messages.split_exchanges([u, call, result, a, orphan])
    assert rest == [u, a]
    assert exchanges == [[u, call, result], [u, orphan]]


def test_join_user_turns_and_normalize():
    msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "x"}, {"role": "user", "content": "b"}]
    assert messages.join_user_turns(msgs)[-1]["content"] == "a\nb"
    assert messages.normalize(None) == "" and messages.normalize({"x": 1}) == ""
    assert messages.normalize([{"type": "text", "text": " a "}]) == "a"
