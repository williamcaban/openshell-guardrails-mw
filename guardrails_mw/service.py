"""gRPC servicer: the OpenShell supervisor-middleware and HTTP-hooks contract."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import grpc
from google.protobuf.json_format import MessageToDict

from . import __version__, checker, messages
from ._proto import ext, pb, pb_grpc
from .checker import Decision, GuardrailChecker, Verdict
from .policy import Mode, Policy, PolicyError, Responses, parse_policy, validate_config
from .settings import REGISTRATION_NAME, Settings

CONTRACT = "openshell.supervisor-middleware.contract"
HTTP_HOOKS = "openshell.supervisor-middleware.http-hooks"
MAX_PAYLOAD = 256 * 1024  # must be <= registration max_payload_bytes (max 4 MiB)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# OpenShell does not update integrity headers when a body changes: a stage that rewrites the
# body removes them (supervisor_middleware.proto, HttpPreflightResult.header_mutations).
INTEGRITY_HEADERS = frozenset({"content-digest", "repr-digest", "content-md5", "digest"})
RESPONSE_INTEGRITY_HEADERS = INTEGRITY_HEADERS | {"etag", "signature", "signature-input"}

audit = logging.getLogger("guardrails_mw.audit")


@dataclass(frozen=True)
class MessageInfo:
    """What the preflight said about a request or response. Logged with each decision; never the body."""
    policy: Policy | None  # None when the policy config is invalid
    phase: str = "request"
    method: str = ""
    host: str = ""
    path: str = ""
    request_id: str = ""
    sandbox_id: str = ""
    integrity_headers: tuple[str, ...] = ()  # removed when the body is rewritten

    @classmethod
    def from_request(cls, preflight: pb.HttpRequestHookPreflight) -> MessageInfo:
        return cls._build("request", preflight, preflight.request, INTEGRITY_HEADERS)

    @classmethod
    def from_response(cls, preflight: pb.HttpResponseHookPreflight) -> MessageInfo:
        return cls._build("response", preflight, preflight.response, RESPONSE_INTEGRITY_HEADERS)

    @classmethod
    def _build(cls, phase: str, preflight, head, integrity: frozenset[str]) -> MessageInfo:
        try:
            # MessageToDict, not dict(): a Struct list stays a protobuf ListValue under dict().
            policy: Policy | None = parse_policy(MessageToDict(preflight.config))
        except PolicyError:
            policy = None
        target, context = head.target, preflight.context
        present = {h.name.lower() for h in head.headers} & integrity
        return cls(policy, phase, target.method, target.host, target.path, context.request_id,
                   context.sandbox_id, tuple(sorted(present)))


def _diagnostics(code: str, reason: str, findings: list[pb.Finding]) -> pb.MiddlewareDiagnostics:
    return pb.MiddlewareDiagnostics(reason=reason, reason_code=code, findings=findings)


def _denial(code: str, reason: str, findings: list[pb.Finding]) -> pb.HttpRequestHookResult:
    return pb.HttpRequestHookResult(deny=pb.HttpDenial(diagnostics=_diagnostics(code, reason, findings)))


def _block(code: str, reason: str, findings: list[pb.Finding]) -> pb.HttpResponseHookResult:
    return pb.HttpResponseHookResult(block_delivery=pb.HttpDenial(diagnostics=_diagnostics(code, reason, findings)))


def _finding(label: str, confidence: float | None = None) -> pb.Finding:
    return pb.Finding(type="guardrail", label=label, severity="high", count=1,
                      confidence=f"{confidence:.2f}" if confidence is not None else "")


def _unchanged(diagnostics: pb.MiddlewareDiagnostics | None = None) -> pb.HttpWholeBodyResult:
    return pb.HttpWholeBodyResult(unchanged=pb.HttpUnchanged(), diagnostics=diagnostics)


def _replaced(body: bytes, verdict: Verdict, info: MessageInfo) -> pb.HttpWholeBodyResult:
    removals = [pb.HeaderMutation(remove=pb.RemoveHeader(name=name)) for name in info.integrity_headers]
    diagnostics = pb.MiddlewareDiagnostics(reason_code="guardrail_rewritten", findings=[_finding(verdict.label)])
    return pb.HttpWholeBodyResult(replacement=body, header_mutations=removals, diagnostics=diagnostics)


def _skip_body() -> pb.HttpPreflightResult:
    return pb.HttpPreflightResult(continue_without_body=pb.HttpContinue())


def _inspect_whole_body(max_whole_body_bytes: int) -> pb.HttpPreflightResult:
    limit = min(MAX_PAYLOAD, max_whole_body_bytes)
    return pb.HttpPreflightResult(inspect=pb.HttpInspect(whole_body=pb.HttpWholeBodyMode(max_body_bytes=limit)))


class GuardrailsMiddleware(pb_grpc.SupervisorMiddlewareServicer, pb_grpc.HttpHooksServicer):
    def __init__(self, settings: Settings, checker: GuardrailChecker):
        self.settings = settings
        self.checker = checker

    # -- SupervisorMiddleware ----------------------------------------------
    def Describe(self, request, context):
        gateway = request.gateway
        if CONTRACT not in gateway.supported_capabilities and CONTRACT not in gateway.required_capabilities:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, "gateway lacks middleware contract")
        return pb.MiddlewareManifest(
            name=REGISTRATION_NAME,
            expected_audience=self.settings.jwt_audience if self.settings.auth_enabled else "",
            bindings=[
                pb.MiddlewareBinding(operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST,
                                     phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS,
                                     max_payload_bytes=MAX_PAYLOAD),
                pb.MiddlewareBinding(operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_RESPONSE,
                                     phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_RETURN,
                                     max_payload_bytes=MAX_PAYLOAD)],
            extension=ext.PeerMetadata(
                protocol_version=ext.ProtocolVersion(major=1, minor=0),
                implementation_name=REGISTRATION_NAME,
                implementation_version=__version__,
                supported_capabilities=[CONTRACT, HTTP_HOOKS],
                required_capabilities=[CONTRACT, HTTP_HOOKS]))  # selects HTTP hooks

    def ValidateConfig(self, request, context):
        # MessageToDict, not dict(): a Struct list stays a protobuf ListValue under dict() and fails validation.
        error = validate_config(MessageToDict(request.config))
        return pb.ValidateConfigResponse(valid=error is None, reason=error or "")

    def EvaluateHttpRequest(self, request, context):  # legacy, removed in 0.2.0
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "HTTP hooks only")

    def EvaluateWebSocketSession(self, request_iterator, context):
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "no websocket binding")

    # -- HttpHooks ---------------------------------------------------------
    def EvaluateHttpRequestHook(self, request_iterator, context) -> Iterator[pb.HttpRequestHookResult]:
        info = MessageInfo(Policy())  # replaced by the preflight, which the contract sends first
        for event in request_iterator:
            kind = event.WhichOneof("event")
            if kind == "preflight":
                info = MessageInfo.from_request(event.preflight)
                result, finished = self._request_preflight(event.preflight, info)
                yield result
                if finished:
                    return
            elif kind == "whole_body":
                yield self._request_body(event.whole_body.data, info)
                return
            elif kind == "session_end":
                return

    def EvaluateHttpResponseHook(self, request_iterator, context) -> Iterator[pb.HttpResponseHookResult]:
        info = MessageInfo(Policy(), phase="response")
        for event in request_iterator:
            kind = event.WhichOneof("event")
            if kind == "preflight":
                info = MessageInfo.from_response(event.preflight)
                result, finished = self._response_preflight(event.preflight, info)
                yield result
                if finished:
                    return
            elif kind == "whole_body":
                yield self._response_body(event.whole_body.data, info)
                return
            elif kind == "session_end":
                return

    # -- requests ----------------------------------------------------------
    def _request_preflight(self, preflight, info: MessageInfo) -> tuple[pb.HttpRequestHookResult, bool]:
        """Returns (result, finished). Not finished means: send the whole body next."""
        if info.policy is None:
            _log(info, "deny", "invalid_config")
            return _denial("invalid_config", "policy config is invalid", [_finding("invalid_config", 1.0)]), True
        if info.method in SAFE_METHODS:
            return pb.HttpRequestHookResult(preflight_result=_skip_body()), True
        if pb.HTTP_BODY_MODE_WHOLE_BODY not in preflight.permitted_body_modes:  # e.g. compressed or too large
            _log(info, "deny", "body_not_inspectable")
            return _denial("body_not_inspectable", "whole-body mode unavailable", []), True
        inspect = _inspect_whole_body(preflight.limits.max_whole_body_bytes)
        return pb.HttpRequestHookResult(preflight_result=inspect), False

    def _request_body(self, data: bytes, info: MessageInfo) -> pb.HttpRequestHookResult:
        body = messages.parse_body(data)
        verdict, result = self._decide(data, lambda policy: self.checker.check(body, policy), info,
                                       lambda text: messages.replace_last_user_content(body, text))
        if result is not None:
            return pb.HttpRequestHookResult(whole_body_result=result)
        return _denial("guardrail_blocked", f"guardrail label={verdict.label}",
                       [_finding(verdict.label, verdict.confidence)])

    # -- responses ---------------------------------------------------------
    def _response_preflight(self, preflight, info: MessageInfo) -> tuple[pb.HttpResponseHookResult, bool]:
        if info.policy is None:
            _log(info, "deny", "invalid_config")
            return _block("invalid_config", "policy config is invalid", [_finding("invalid_config", 1.0)]), True
        if info.policy.responses is Responses.SKIP:
            return pb.HttpResponseHookResult(preflight_result=_skip_body()), True
        if pb.HTTP_BODY_MODE_WHOLE_BODY not in preflight.permitted_body_modes:
            reasons = {m.reason for m in preflight.unavailable_body_modes if m.mode == pb.HTTP_BODY_MODE_WHOLE_BODY}
            if reasons == {pb.HTTP_BODY_UNAVAILABLE_REASON_BODYLESS}:  # HEAD, 204, 304: nothing to check
                return pb.HttpResponseHookResult(preflight_result=_skip_body()), True
            # Streamed (text/event-stream), encoded, partial, no-transform or too large.
            _log(info, "deny", "response_not_inspectable")
            return _block("response_not_inspectable", "whole-body mode unavailable", []), True
        inspect = _inspect_whole_body(preflight.limits.max_whole_body_bytes)
        return pb.HttpResponseHookResult(preflight_result=inspect), False

    def _response_body(self, data: bytes, info: MessageInfo) -> pb.HttpResponseHookResult:
        body = messages.parse_response(data)
        verdict, result = self._decide(data, lambda policy: self.checker.check_response(body, policy), info,
                                       lambda text: messages.replace_response_content(body, text))
        if result is not None:
            return pb.HttpResponseHookResult(whole_body_result=result)
        return _block("guardrail_blocked", f"guardrail label={verdict.label}",
                      [_finding(verdict.label, verdict.confidence)])

    # -- shared ------------------------------------------------------------
    @staticmethod
    def _decide(data: bytes, check: Callable[[Policy], Verdict], info: MessageInfo,
                rewrite: Callable[[str], bytes | None]) -> tuple[Verdict, pb.HttpWholeBodyResult | None]:
        """Check one body and log the decision. A None result means: deny with the verdict."""
        started = time.monotonic()
        policy = info.policy or Policy()
        if len(data) > MAX_PAYLOAD:  # the supervisor enforces the limit; do not rely on it alone
            _log(info, "deny", "body_over_limit", started)
            return checker.deny("body_over_limit"), None
        try:
            verdict = check(policy)
        except Exception as e:  # re-raised: the supervisor fails closed
            _log(info, "error", f"{type(e).__name__}: {e}", started)
            raise
        if policy.mode is Mode.OBSERVE and verdict.decision is not Decision.ALLOW:
            _log(info, f"observe_{verdict.decision.value}", verdict.label, started)
            return verdict, _unchanged(pb.MiddlewareDiagnostics(reason_code="guardrail_observed",
                                                                findings=[_finding(verdict.label)]))
        if verdict.decision is Decision.REWRITE:
            assert verdict.rewritten_text is not None
            new_body = rewrite(verdict.rewritten_text)
            if new_body is None:  # cannot map the masked text back into the message
                verdict = checker.deny("unmappable_rewrite")
            else:
                _log(info, "rewrite", verdict.label, started)
                return verdict, _replaced(new_body, verdict, info)
        _log(info, verdict.decision.value, verdict.label, started)
        return verdict, _unchanged() if verdict.decision is Decision.ALLOW else None


def _log(info: MessageInfo, decision: str, label: str, started: float | None = None) -> None:
    """One audit line per decision. Request and response bodies and tokens are never logged."""
    elapsed = f"{(time.monotonic() - started) * 1000:.0f}" if started is not None else "-"
    level = logging.WARNING if decision == "error" else logging.INFO
    audit.log(level, "decision=%s label=%r phase=%s method=%s host=%s path=%s request_id=%s sandbox_id=%s ms=%s",
              decision, label, info.phase, info.method, info.host, info.path, info.request_id or "-",
              info.sandbox_id or "-", elapsed)
