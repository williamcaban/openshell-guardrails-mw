"""Guardrails decision logic: plan the checks a request needs, run them, combine the answers.

One request can need several calls to the checks endpoint:
  - the conversation (all messages, or only the non-tool ones with tool_history: per_exchange),
  - each tool exchange separately (tool_history: per_exchange),
  - text outside the forwarded message fields, such as a top-level `system` or `metadata`.
A response needs one call per reply text, plus one for other model output such as tool calls.
All calls for one message run in parallel. The first denial decides; otherwise a rewrite of the conversation applies;
otherwise the request is allowed. Any transport or protocol error raises, and the supervisor
fails closed.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from enum import Enum
from typing import Any

from . import messages
from .cache import PassCache
from .client import ChecksClient, GuardrailsError
from .messages import Message, RequestBody, ResponseBody
from .policy import InputScope, NonTextParts, OnModified, Policy, ToolHistory
from .settings import Settings

LABEL_MAX_CHARS = 64
RESPONSE_RAIL_TYPES = ("output",)
DEMO_PATTERNS = (("prompt_injection", re.compile(r"ignore (all )?previous instructions", re.IGNORECASE)),)


class Decision(Enum):
    ALLOW = "allow"
    DENY = "deny"
    REWRITE = "rewrite"  # allow, with the checked text replaced by `rewritten_text`


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    label: str = ""
    confidence: float = 0.0
    rewritten_text: str | None = None

    @property
    def allowed(self) -> bool:
        return self.decision is not Decision.DENY


ALLOW = Verdict(Decision.ALLOW)


def deny(label: Any, confidence: float = 1.0) -> Verdict:
    return Verdict(Decision.DENY, str(label).replace(" ", "_")[:LABEL_MAX_CHARS], confidence)


@dataclass(frozen=True)
class Call:
    """One request to the checks endpoint."""
    payload: dict[str, Any]
    # The rails read and may mask the payload's last message. This is its normalized text.
    checked_text: str
    # A masked answer can be written back: the checked message is the request's last user message,
    # or the only text of a chat completion response.
    rewritable: bool
    # Passes may be remembered (the call's verdict depends only on the payload).
    cacheable: bool


class GuardrailChecker:
    def __init__(self, settings: Settings, client: ChecksClient | None = None):
        self.settings = settings
        self.passed = PassCache(settings.cache_ttl_s)
        if client is None and settings.guardrails_url:
            client = ChecksClient(settings.guardrails_url, settings.guardrails_token,
                                  settings.guardrails_timeout_s, settings.guardrails_ca_file,
                                  max_idle=settings.max_inflight_checks)
        self._client = client
        # Shared by all requests: bounds the calls in flight to the checks endpoint per replica.
        self._pool = ThreadPoolExecutor(settings.max_inflight_checks, thread_name_prefix="guardrails")

    def check(self, body: RequestBody, policy: Policy) -> Verdict:
        if self._client is None:  # development demo mode, NOT a security control
            return _demo_raw(body.raw, policy)
        if body.ambiguous:
            return deny("ambiguous_json")
        if body.malformed_messages:
            return deny("malformed_messages")
        # Images, audio and files cannot be evaluated by text rails.
        if body.has_non_text_parts and policy.non_text_parts is NonTextParts.DENY:
            return deny("non_text_content")
        calls = [c for c in self.plan(body, policy) if not (c.cacheable and self.passed.hit(self._key(c)))]
        return self._run(calls, policy)

    def check_response(self, body: ResponseBody, policy: Policy) -> Verdict:
        """Run the output rails on a response. A response without any text is allowed."""
        if self._client is None:  # development demo mode, NOT a security control
            return _demo_raw(body.raw, policy)
        if body.ambiguous:
            return deny("ambiguous_json")
        if body.has_non_text_parts and policy.non_text_parts is NonTextParts.DENY:
            return deny("non_text_content")
        return self._run(self.plan_response(body), policy)

    # -- planning ------------------------------------------------------------
    def plan(self, body: RequestBody, policy: Policy) -> list[Call]:
        calls: list[Call] = []
        if policy.tool_history is ToolHistory.PER_EXCHANGE:
            rest, exchanges = messages.split_exchanges(body.messages)
            if policy.conversation_rail_types and rest:
                calls.append(self._conversation(rest, policy.conversation_rail_types, None, body, policy))
            calls += [self._call(exchange, policy.tool_rail_types, body.tools, cacheable=True)
                      for exchange in exchanges]
        if not calls:  # tool_history: together, or nothing to split off. Never allow without an answer.
            msgs = body.messages
            if not policy.rail_types:
                # Observed on NeMo 0.24/0.25: auto-detected rail types only evaluate the LAST
                # message, and a trailing assistant/tool message gives a spurious "modified".
                msgs = messages.up_to_last_user(msgs)
            calls.append(self._conversation(msgs, policy.rail_types, body.tools, body, policy))
        if body.extra_text and policy.checks_conversation:
            extra = [{"role": "user", "content": body.extra_text}]
            calls.append(self._call(extra, policy.conversation_rail_types, None, cacheable=True))
        return calls

    def plan_response(self, body: ResponseBody) -> list[Call]:
        calls = [self._reply(text, rewritable=body.rewritable) for text in body.texts]
        if body.extra_text:
            calls.append(self._reply(body.extra_text, rewritable=False))
        return calls

    def _reply(self, text: str, *, rewritable: bool) -> Call:
        # rail_types is explicit: the policy's `rail_types` describe requests only.
        call = self._call([{"role": "assistant", "content": text}], RESPONSE_RAIL_TYPES, None, cacheable=False)
        return Call(call.payload, call.checked_text, rewritable=rewritable, cacheable=False)

    def _conversation(self, msgs: list[Message], rail_types: tuple[str, ...] | None, tools: list[Any] | None,
                      body: RequestBody, policy: Policy) -> Call:
        joined = policy.input_scope is InputScope.ALL_USER_TURNS and body.user_turns > 1
        if joined:
            msgs = messages.join_user_turns(msgs)
        call = self._call(msgs, rail_types, tools, cacheable=False)
        # Joined turns cannot be mapped back to one message.
        maps = body.is_chat and not joined and msgs[-1].get("role") == "user"
        return Call(call.payload, call.checked_text, rewritable=maps, cacheable=False)

    def _call(self, msgs: list[Message], rail_types: tuple[str, ...] | None, tools: list[Any] | None,
              *, cacheable: bool) -> Call:
        payload: dict[str, Any] = {"model": self.settings.guardrails_model, "messages": msgs}
        if rail_types:  # opt-in; tool_call/tool_result need the server's IORails engine
            payload["guardrails"] = {"rail_types": list(rail_types)}
            if tools and "tool_call" in rail_types:  # the server rejects `tools` for other rail types
                payload["tools"] = tools
        return Call(payload, messages.normalize(msgs[-1].get("content")), rewritable=False,
                    cacheable=cacheable)

    def _key(self, call: Call) -> str:
        return PassCache.key(self.settings.guardrails_url, call.payload)

    # -- running -------------------------------------------------------------
    def _run(self, calls: list[Call], policy: Policy) -> Verdict:
        """At most `parallel_checks` calls of this request run at once. The first denial returns
        at once; calls still running finish in the background and are ignored."""
        todo = iter(calls)
        running: dict[Future[Verdict], Call] = {}

        def submit_next() -> None:
            call = next(todo, None)
            if call is not None:
                running[self._pool.submit(self._ask, call, policy, time.monotonic())] = call

        for _ in range(self.settings.parallel_checks):
            submit_next()
        rewrite: Verdict | None = None
        while running:
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                del running[future]
                verdict = future.result()  # an error propagates: fail closed
                if verdict.decision is Decision.DENY:
                    return verdict
                if verdict.decision is Decision.REWRITE:
                    rewrite = verdict
                submit_next()
        return rewrite or ALLOW

    def _ask(self, call: Call, policy: Policy, submitted: float) -> Verdict:
        if time.monotonic() - submitted > self.settings.guardrails_timeout_s:
            raise GuardrailsError("no free check slot within GUARDRAILS_TIMEOUT_S")
        assert self._client is not None
        verdict = interpret(self._client.check(call.payload), call, policy)
        if call.cacheable and verdict.decision is Decision.ALLOW:
            self.passed.add(self._key(call))  # stored at once, so a request that times out still makes progress
        return verdict


# -- interpreting answers -----------------------------------------------------
def interpret(answer: dict[str, Any], call: Call, policy: Policy) -> Verdict:
    """Only passed/success allows. blocked, unknown and (by default) modified deny."""
    status = answer.get("status")
    if status is None or (status == "success" and "rails_status" in answer and not answer["rails_status"]):
        return deny("no_rails_evidence")  # absence of evidence is not a pass
    if status == "passed":  # OSS server: passed | modified | blocked
        return ALLOW
    if "rails_status" in answer:  # microservice/platform shape: success | blocked | unknown
        if status == "success":
            return ALLOW
        rails = answer["rails_status"] if isinstance(answer["rails_status"], dict) else {}
        failing = [name for name, rail in rails.items()
                   if not isinstance(rail, dict) or rail.get("status") != "success"]
        return deny(failing[0] if failing else f"status_{status}")
    if status == "modified":
        return _modified(answer, call, policy)
    return deny(answer.get("rail") or f"status_{status}")


def _modified(answer: dict[str, Any], call: Call, policy: Policy) -> Verdict:
    new = answer.get("content")
    # NeMo can report "modified" when nothing changed. That only counts when there was text to
    # compare: an empty checked message (an assistant tool call) proves nothing.
    if call.checked_text and messages.normalize(new) == call.checked_text:
        return ALLOW
    if policy.on_modified is not OnModified.REWRITE:
        return deny(answer.get("rail") or "status_modified")
    if not (call.rewritable and isinstance(new, str)):
        return deny("unmappable_rewrite")
    return Verdict(Decision.REWRITE, str(answer.get("rail") or "rewritten"), 1.0, rewritten_text=new)


def _demo_raw(raw: bytes, policy: Policy) -> Verdict:
    text = messages.extract_text(raw)
    for label, pattern in policy.demo_patterns or DEMO_PATTERNS:
        if pattern.search(text):
            return deny(label)
    return ALLOW
