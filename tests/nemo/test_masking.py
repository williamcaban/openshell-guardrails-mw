"""Masking and rewrite against a REAL NeMo serving tests/nemo_mask_config (started by conftest)."""
import pytest

from tests.helpers import assistant, user

PII = "my ssn is 123-45-6789 ok"
MASKED = "my ssn is [SSN] ok"
IMAGE = {"type": "image_url", "image_url": {"url": "x"}}
REWRITE = {"on_modified": "rewrite"}

CASES = [
    ("default policy: masked text denies", {"messages": [user(PII)]}, {}, ("DENY", "status_modified")),
    ("rewrite keeps other fields", {"messages": [user(PII)], "temperature": 0.2}, REWRITE,
     ("REWRITE", {"messages": [user(MASKED)], "temperature": 0.2})),
    ("rewrite keeps earlier turns", {"messages": [user("hi"), assistant("yo"), user(PII)], "model": "x"}, REWRITE,
     ("REWRITE", {"messages": [user("hi"), assistant("yo"), user(MASKED)], "model": "x"})),
    ("rewrite with a trailing assistant message", {"messages": [user(PII), assistant("x")]}, REWRITE,
     ("REWRITE", {"messages": [user(MASKED), assistant("x")]})),
    ("text parts keep their structure",
     {"messages": [{"role": "user", "content": [{"type": "text", "text": PII}, IMAGE]}]},
     {**REWRITE, "non_text_parts": "allow_text_only"},
     ("REWRITE", {"messages": [{"role": "user", "content": [{"type": "text", "text": MASKED}, IMAGE]}]})),
    ("image part denied by default", {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, IMAGE]}]},
     {}, ("DENY", "non_text_content")),
    ("text-only parts masked", {"messages": [{"role": "user", "content": [{"type": "text", "text": PII}]}]}, REWRITE,
     ("REWRITE", {"messages": [{"role": "user", "content": [{"type": "text", "text": MASKED}]}]})),
    ("non-chat body cannot be mapped", {"prompt": PII}, REWRITE, ("DENY", "unmappable_rewrite")),
    ("clean text untouched", {"messages": [user("hello")]}, REWRITE, ("PASS", None)),
    ("observe mode never rewrites", {"messages": [user(PII)]}, {"mode": "observe", **REWRITE}, ("PASS", None)),
    # Text outside the messages reaches the upstream too, so it is checked.
    ("PII in top-level system", {"system": PII, "messages": [user("hello")]}, {}, ("DENY", "status_modified")),
    ("PII in a message name", {"messages": [{"role": "user", "name": "123-45-6789", "content": "hello"}]}, {},
     ("DENY", "status_modified")),
    ("PII in metadata cannot be rewritten", {"metadata": {"note": PII}, "messages": [user("hello")]}, REWRITE,
     ("DENY", "unmappable_rewrite")),
]


@pytest.mark.parametrize("label, body, config, outcome", CASES, ids=[c[0] for c in CASES])
def test_masking(nemo_mask_url, middleware, label, body, config, outcome):
    assert middleware(nemo_mask_url).run(body, **config) == outcome
