"""Sandbox policy options (`network_middlewares.<id>.config`), parsed once into a typed object.

The gateway calls ValidateConfig when a policy is applied, and every request carries the
config again in its preflight. Both paths use `parse_policy`, so a config that fails
validation also fails closed at request time.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Mode(StrEnum):
    ENFORCE = "enforce"
    OBSERVE = "observe"  # record a finding and allow; never rewrite


class OnModified(StrEnum):
    DENY = "deny"
    REWRITE = "rewrite"  # forward the masked text instead of denying


class NonTextParts(StrEnum):
    DENY = "deny"
    ALLOW_TEXT_ONLY = "allow_text_only"


class InputScope(StrEnum):
    LATEST_USER = "latest_user"
    ALL_USER_TURNS = "all_user_turns"


class Responses(StrEnum):
    SKIP = "skip"
    CHECK = "check"  # run output rails on the upstream's response before the sandbox gets it


class ToolHistory(StrEnum):
    TOGETHER = "together"
    PER_EXCHANGE = "per_exchange"


RAIL_TYPES = ("input", "output", "dialog", "retrieval", "tool_call", "tool_result")
TOOL_RAIL_TYPES = frozenset({"tool_call", "tool_result"})


class PolicyError(ValueError):
    """The policy config is invalid. The message is safe to return to the gateway."""


@dataclass(frozen=True)
class Policy:
    mode: Mode = Mode.ENFORCE
    on_modified: OnModified = OnModified.DENY
    non_text_parts: NonTextParts = NonTextParts.DENY
    input_scope: InputScope = InputScope.LATEST_USER
    tool_history: ToolHistory = ToolHistory.TOGETHER
    responses: Responses = Responses.SKIP
    # None: send no `guardrails` object, so the server applies the rails it has configured.
    rail_types: tuple[str, ...] | None = None
    # Demo mode only (no GUARDRAILS_URL): label -> regex. Not a security control.
    demo_patterns: tuple[tuple[str, re.Pattern[str]], ...] = ()

    @property
    def conversation_rail_types(self) -> tuple[str, ...] | None:
        """Rail types for non-tool messages. None means the server's own rails; an empty
        tuple means the policy asked for tool rails only."""
        if self.rail_types is None:
            return None
        return tuple(r for r in self.rail_types if r not in TOOL_RAIL_TYPES)

    @property
    def tool_rail_types(self) -> tuple[str, ...]:
        return tuple(r for r in self.rail_types or () if r in TOOL_RAIL_TYPES)

    @property
    def checks_conversation(self) -> bool:
        return self.conversation_rail_types is None or bool(self.conversation_rail_types)


_ENUM_KEYS: dict[str, type[StrEnum]] = {
    "mode": Mode,
    "on_modified": OnModified,
    "non_text_parts": NonTextParts,
    "input_scope": InputScope,
    "tool_history": ToolHistory,
    "responses": Responses,
}
KNOWN_KEYS = frozenset(_ENUM_KEYS) | {"rail_types", "patterns"}


def parse_policy(config: Mapping[str, Any]) -> Policy:
    """Build a Policy from a config dict (already converted from protobuf with MessageToDict)."""
    unknown = sorted(set(config) - KNOWN_KEYS)
    if unknown:  # a typo must not silently fall back to a weaker default
        raise PolicyError(f"unknown config keys {unknown}; known keys are {sorted(KNOWN_KEYS)}")
    options: dict[str, Any] = {}
    for key, enum in _ENUM_KEYS.items():
        if key in config:
            value = config[key]
            allowed = [member.value for member in enum]
            if value not in allowed:
                raise PolicyError(f"{key} must be one of {allowed}")
            options[key] = enum(value)
    rail_types = config.get("rail_types")
    if rail_types is not None:
        if not (isinstance(rail_types, list) and rail_types and all(r in RAIL_TYPES for r in rail_types)):
            raise PolicyError(f"rail_types must be a non-empty list of {sorted(RAIL_TYPES)}")
        options["rail_types"] = tuple(rail_types)
    options["demo_patterns"] = _parse_patterns(config.get("patterns"))
    policy = Policy(**options)
    if policy.tool_history is ToolHistory.PER_EXCHANGE and not policy.tool_rail_types:
        raise PolicyError("tool_history: per_exchange needs tool_call or tool_result in rail_types")
    return policy


def _parse_patterns(patterns: Any) -> tuple[tuple[str, re.Pattern[str]], ...]:
    if patterns is None:
        return ()
    if not (isinstance(patterns, dict) and all(isinstance(v, str) for v in patterns.values())):
        raise PolicyError("patterns must map labels to regular expressions")
    try:
        return tuple((label, re.compile(regex, re.IGNORECASE)) for label, regex in patterns.items())
    except re.error as e:
        raise PolicyError(f"invalid pattern: {e}") from e


def validate_config(config: Mapping[str, Any]) -> str | None:
    """Return an error message for an invalid policy config, else None."""
    try:
        parse_policy(config)
    except PolicyError as e:
        return str(e)
    return None
