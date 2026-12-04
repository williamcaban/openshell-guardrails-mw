import pytest

from guardrails_mw.policy import (
    Mode,
    OnModified,
    Policy,
    PolicyError,
    Responses,
    ToolHistory,
    parse_policy,
    validate_config,
)


def test_defaults():
    p = parse_policy({})
    assert p == Policy()
    assert p.mode is Mode.ENFORCE and p.on_modified is OnModified.DENY and p.rail_types is None
    assert p.conversation_rail_types is None and p.checks_conversation


def test_values_are_typed():
    p = parse_policy({"mode": "observe", "on_modified": "rewrite", "tool_history": "per_exchange",
                      "rail_types": ["input", "tool_call"]})
    assert p.mode is Mode.OBSERVE and p.tool_history is ToolHistory.PER_EXCHANGE
    assert p.conversation_rail_types == ("input",) and p.tool_rail_types == ("tool_call",)


def test_tool_only_rail_types_skip_the_conversation():
    p = parse_policy({"rail_types": ["tool_call", "tool_result"]})
    assert p.conversation_rail_types == () and not p.checks_conversation


@pytest.mark.parametrize("config, message", [
    ({"mode": "nope"}, "mode must be one of"),
    ({"rail_types": []}, "rail_types"),
    ({"rail_types": ["bogus"]}, "rail_types"),
    ({"rail_types": "input"}, "rail_types"),
    ({"tool_history": "per_exchange", "rail_types": ["input"]}, "per_exchange needs"),
    ({"rail_type": ["input"]}, "unknown config keys ['rail_type']"),  # a typo must not weaken the policy
    ({"patterns": {"x": "("}}, "invalid pattern"),
    ({"patterns": ["x"]}, "patterns must map"),
])
def test_invalid_configs(config, message):
    with pytest.raises(PolicyError, match=message.replace("[", r"\[").replace("]", r"\]")):
        parse_policy(config)
    assert validate_config(config)


def test_patterns_are_compiled_once():
    p = parse_policy({"patterns": {"secret": "api[_ ]key"}})
    assert p.demo_patterns[0][0] == "secret" and p.demo_patterns[0][1].search("my API_KEY")


def test_responses_are_skipped_by_default():
    assert parse_policy({}).responses is Responses.SKIP
    assert parse_policy({"responses": "check"}).responses is Responses.CHECK
    with pytest.raises(PolicyError):
        parse_policy({"responses": True})
