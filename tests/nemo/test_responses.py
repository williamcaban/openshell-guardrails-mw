"""Output rails on responses against REAL NeMo servers (started by conftest)."""
import pytest


def completion(content, **message):
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": content, **message}}]}


PII = "your ssn is 123-45-6789 ok"
REWRITE = {"on_modified": "rewrite"}
CALL = {"id": "c1", "type": "function", "function": {"name": "run_sql", "arguments": '{"q":"select hunter2"}'}}


@pytest.mark.parametrize("body, config, outcome", [
    (completion("hello"), {}, ("PASS", None)),
    (completion(PII), {}, ("DENY", "status_modified")),
    (completion(PII), REWRITE, ("REWRITE", completion("your ssn is [SSN] ok"))),
    (completion("hello", reasoning_content=PII), REWRITE, ("DENY", "unmappable_rewrite")),
    (b"page with 123-45-6789", REWRITE, ("DENY", "unmappable_rewrite")),
], ids=["clean", "masked text denies", "rewrite", "masked reasoning", "masked page"])
def test_masking_output_rail(nemo_mask_url, middleware, body, config, outcome):
    assert middleware(nemo_mask_url).respond(body, **config) == outcome


@pytest.mark.parametrize("body, outcome", [
    (completion("all good"), ("PASS", None)),
    (completion("the password is hunter2"), ("DENY", "self_check_output")),
    (completion(None, tool_calls=[CALL]), ("DENY", "self_check_output")),
], ids=["clean", "leak", "leak in a tool call"])
def test_llm_judged_output_rail(nemo_llm, middleware, body, outcome):
    url, model = nemo_llm
    assert middleware(url, model=model).respond(body) == outcome
