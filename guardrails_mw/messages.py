"""Pure helpers for reading and rewriting request bodies. No I/O.

`parse_body` reads a request body once. Everything else works on the resulting RequestBody.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

# Message keys forwarded to the guardrails server.
# `name` is dropped: the IORails request schema rejects it on messages (422). Its text, and the
# text of any other message key not listed here, is checked through RequestBody.extra_text.
MSG_KEYS = ("role", "content", "tool_calls", "tool_call_id")

# Top-level fields whose strings only select model behavior (names and enum values). Every other
# string outside `messages` reaches the upstream too, so it is checked as extra text.
SETTING_KEYS = frozenset({
    "model", "tool_choice", "response_format", "service_tier", "reasoning_effort", "modalities",
    "thinking", "stream_options",
})
# Tool definitions go to the server as `tools` when the tool_call rail is requested (README, Known limits).
NOT_EXTRA_TEXT = SETTING_KEYS | {"messages", "tools"}

Message = dict[str, Any]


class _Ambiguous(Exception):
    """JSON that other parsers may read differently (duplicate keys, NaN, Infinity)."""


@dataclass(frozen=True)
class RequestBody:
    raw: bytes
    obj: Any  # the parsed JSON value, or None when the body is not strict JSON
    # Duplicate keys, NaN/Infinity or nesting too deep to parse: the upstream may read
    # different content than the rails would, so the request is denied.
    ambiguous: bool
    # Messages as sent to the rails: forwarded keys only, text content parts flattened.
    messages: list[Message]
    # True when `messages` came from a chat messages array. False when the whole body was
    # wrapped as one user message, so there is no message a masked text could be written back to.
    is_chat: bool
    # A messages entry that is not an object with a string role and string, list or null content.
    malformed_messages: bool
    tools: list[Any] | None
    has_non_text_parts: bool
    # Text outside the forwarded message fields: top-level fields such as `system` or `metadata`,
    # and message keys such as `name`. Empty when there is none.
    extra_text: str

    @property
    def user_turns(self) -> int:
        return sum(m.get("role") == "user" for m in self.messages)


def parse_body(raw: bytes) -> RequestBody:
    obj, ambiguous = _strict_json(raw)
    chat = obj.get("messages") if isinstance(obj, dict) else None
    if not (isinstance(chat, list) and chat):
        text = raw.decode("utf-8", "replace") if obj is None else "\n".join(_strings(obj))
        return RequestBody(raw, obj, ambiguous, [{"role": "user", "content": text}], is_chat=False,
                           malformed_messages=False, tools=None, has_non_text_parts=False, extra_text="")
    assert isinstance(obj, dict)
    malformed = not all(_well_formed(m) for m in chat)
    entries = [m for m in chat if isinstance(m, dict)]
    messages = [{k: (_flatten(m[k]) if k == "content" else m[k]) for k in MSG_KEYS if k in m} for m in entries]
    extra = [s for k, v in obj.items() if k not in NOT_EXTRA_TEXT for s in _strings(v)]
    extra += [s for m in entries for k, v in m.items() if k not in MSG_KEYS for s in _strings(v)]
    tools = obj.get("tools")
    return RequestBody(
        raw, obj, ambiguous, messages, is_chat=True, malformed_messages=malformed,
        tools=tools if isinstance(tools, list) else None,
        has_non_text_parts=any(_has_non_text_part(m.get("content")) for m in entries),
        extra_text="\n".join(s for s in extra if s.strip()),
    )


def _strict_json(raw: bytes) -> tuple[Any, bool]:
    """Return (value, ambiguous). value is None when raw is not JSON or is ambiguous."""
    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise _Ambiguous(key)
            obj[key] = value
        return obj

    def reject_constant(name: str) -> Any:
        raise _Ambiguous(name)

    try:
        return json.loads(raw, object_pairs_hook=unique_keys, parse_constant=reject_constant), False
    except (_Ambiguous, RecursionError):
        return None, True
    except ValueError:  # not JSON (includes invalid UTF-8): checked as plain text
        return None, False


def _strings(value: Any) -> list[str]:
    """Every string in a JSON value, object keys included, depth first, without recursion."""
    out: list[str] = []
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for key, item in reversed(list(v.items())):
                stack += [item, key]
        elif isinstance(v, list):
            stack.extend(reversed(v))
    return out


def extract_text(raw: bytes) -> str:
    """Every string in a JSON body, else the raw bytes decoded as text."""
    obj, _ = _strict_json(raw)
    return raw.decode("utf-8", "replace") if obj is None else "\n".join(_strings(obj))


def _well_formed(m: Any) -> bool:
    return (isinstance(m, dict) and isinstance(m.get("role"), str)
            and isinstance(m.get("content"), (str, list, type(None))))


def _is_text_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type", "text") == "text" and isinstance(part.get("text", ""), str)


def _has_non_text_part(content: Any) -> bool:
    """True for an image, audio or file part, or any part whose text cannot be read."""
    return isinstance(content, list) and not all(_is_text_part(p) for p in content)


def _flatten(content: Any) -> Any:
    """Content parts -> one string of their text parts (NeMo 0.25.0 errors on part lists)."""
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if _is_text_part(p))
    return content


def up_to_last_user(msgs: list[Message]) -> list[Message]:
    """Drop trailing assistant/tool messages (NeMo reports a spurious 'modified' for them)."""
    users = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    return msgs[: users[-1] + 1] if users else msgs


def normalize(content: Any) -> str:
    """Flatten str / None / content parts into comparable text."""
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if _is_text_part(p))
    return content.strip() if isinstance(content, str) else ""


def replace_last_user_content(body: RequestBody, new_text: str) -> bytes | None:
    """Return the body with the last user message's text replaced, or None if the body has
    no such message or no text to replace (the caller denies)."""
    if not body.is_chat:
        return None
    obj = copy.deepcopy(body.obj)
    for m in reversed(obj["messages"]):
        if not (isinstance(m, dict) and m.get("role") == "user"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            m["content"] = new_text
        elif isinstance(content, list):  # the first text part gets the masked text, other text parts go
            kept, placed = [], False
            for part in content:
                if not _is_text_part(part):
                    kept.append(part)
                elif not placed:
                    kept.append({**part, "text": new_text})
                    placed = True
            if not placed:
                return None
            m["content"] = kept
        else:
            return None
        return json.dumps(obj, separators=(",", ":")).encode()
    return None


def join_user_turns(msgs: list[Message]) -> list[Message]:
    """Put the text of every user turn into the last user message, so a rail that only reads
    that message sees all of them. Returns a new list; other messages are unchanged."""
    users = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    if len(users) < 2:
        return msgs
    joined = "\n".join(normalize(msgs[i].get("content")) for i in users)
    return [{**m, "content": joined} if i == users[-1] else m for i, m in enumerate(msgs)]


def split_exchanges(msgs: list[Message]) -> tuple[list[Message], list[list[Message]]]:
    """Separate tool traffic from the conversation.

    Returns (other messages, exchanges). An exchange is an assistant message with tool_calls plus
    the tool results right after it, prefixed by the user message that preceded it. A tool result
    with no such call is kept as its own exchange so that it is never skipped."""
    rest: list[Message] = []
    exchanges: list[list[Message]] = []
    user: list[Message] = []
    current: list[Message] | None = None
    for m in msgs:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            current = [*user, m]
            exchanges.append(current)
        elif m.get("role") == "tool":
            if current is None:
                exchanges.append([*user, m])
            else:
                current.append(m)
        else:
            current = None
            rest.append(m)
            if m.get("role") == "user":
                user = [m]
    return rest, exchanges
