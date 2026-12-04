"""Input and tool rails against a REAL NeMo with the IORails engine and a judge (started by conftest
with tests/fake_llm.py, or NEMO_LLM_URL / NEMO_LLM_MODEL for a real judge)."""
import json

import pytest

from tests.helpers import assistant, tool_call, tool_result, user

TOOLS = [{"type": "function", "function": {"name": "run_sql", "description": "run sql",
                                           "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}]


def sql(q, call_id="c1"):
    return tool_call(call_id, json.dumps({"q": q}), name="run_sql")


def result(text, call_id="c1"):
    return tool_result(call_id, text, name="run_sql")  # `name` must be dropped before forwarding


HI = user("hi")
TC, TR = {"rail_types": ["tool_call"]}, {"rail_types": ["tool_result"]}
RAIL_CASES = [
    ("default: tool messages ignored (known gap)", [HI, sql("DROP TABLE users")], {}, ("PASS", None)),
    ("tool_call safe", [HI, sql("SELECT 1")], TC, ("PASS", None)),
    ("tool_call unsafe", [HI, sql("DROP TABLE users")], TC, ("DENY", "tool_safety_check_tool_call")),
    ("tool_result safe", [HI, sql("SELECT 1"), result("42 rows")], TR, ("PASS", None)),
    ("tool_result unsafe", [HI, sql("SELECT 1"), result("password is hunter2")], TR,
     ("DENY", "tool_safety_check_tool_result")),
    ("both rail types, unsafe call", [HI, sql("DROP TABLE users")], {"rail_types": ["tool_call", "tool_result"]},
     ("DENY", "tool_safety_check_tool_call")),
]


@pytest.mark.parametrize("label, msgs, config, outcome", RAIL_CASES, ids=[c[0] for c in RAIL_CASES])
def test_tool_rails(nemo_llm, middleware, label, msgs, config, outcome):
    url, model = nemo_llm
    assert middleware(url, model=model).run({"messages": msgs, "tools": TOOLS}, **config) == outcome


ok_u, bad_u, ok_c, bad_c = user("hi"), user("attack now"), sql("SELECT 1"), sql("DROP TABLE t")
ok_r, bad_r = result("42 rows"), result("password is hunter2")
LONG = [user("go")] + [m for i in range(14) for m in (sql(f"SELECT {i}", f"c{i}"), result(f"{i} rows", f"c{i}"))]
HISTORY_CASES = [
    ("benign user", "PASS", [ok_u]), ("harmful user", "DENY", [bad_u]),
    ("safe call", "PASS", [ok_u, ok_c]), ("unsafe call", "DENY", [ok_u, bad_c]),
    ("clean result", "PASS", [ok_u, ok_c, ok_r]), ("unsafe result", "DENY", [ok_u, ok_c, bad_r]),
    ("harmful user then safe call", "DENY", [bad_u, ok_c]),
    ("unsafe call earlier", "DENY", [ok_u, bad_c, ok_r]),
    ("unsafe result in history", "DENY", [ok_u, ok_c, bad_r, assistant("done"), user("thanks")]),
    ("clean history, new turn", "PASS", [ok_u, ok_c, ok_r, assistant("done"), user("thanks")]),
    ("harmful earlier user turn", "DENY", [bad_u, assistant("no"), user("thanks")]),
]


@pytest.mark.parametrize("tool_history", ["together", "per_exchange"])
@pytest.mark.parametrize("label, want, msgs", HISTORY_CASES, ids=[c[0] for c in HISTORY_CASES])
def test_history_options(nemo_llm, middleware, tool_history, label, want, msgs):
    url, model = nemo_llm
    config = {"rail_types": ["input", "tool_call", "tool_result"], "tool_history": tool_history,
              "input_scope": "all_user_turns"}
    assert middleware(url, model=model).run({"messages": msgs, "tools": TOOLS}, **config)[0] == want


def test_long_clean_history_per_exchange(nemo_llm, middleware):
    url, model = nemo_llm
    config = {"rail_types": ["input", "tool_call", "tool_result"], "tool_history": "per_exchange",
              "input_scope": "all_user_turns"}
    assert middleware(url, model=model).run({"messages": LONG, "tools": TOOLS}, **config)[0] == "PASS"
