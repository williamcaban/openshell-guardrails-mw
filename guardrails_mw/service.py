"""gRPC servicer: the OpenShell supervisor-middleware and HTTP-hooks contract."""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass

import grpc
from google.protobuf.json_format import MessageToDict

from . import __version__, messages
from ._proto import ext, pb, pb_grpc
from .checker import Decision, GuardrailChecker, Verdict
from .policy import Mode, Policy, PolicyError, parse_policy, validate_config
from .settings import REGISTRATION_NAME, Settings

CONTRACT = "openshell.supervisor-middleware.contract"
HTTP_HOOKS = "openshell.supervisor-middleware.http-hooks"
MAX_PAYLOAD = 256 * 1024  # must be <= registration max_payload_bytes (max 4 MiB)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# OpenShell does not update integrity headers when a body changes: a stage that rewrites the
# body removes them (supervisor_middleware.proto, HttpPreflightResult.header_mutations).
INTEGRITY_HEADERS = frozenset({"content-digest", "repr-digest", "content-md5", "digest"})

audit = logging.getLogger("guardrails_mw.audit")


@dataclass(frozen=True)
class RequestInfo:
    """What the preflight said about the request. Logged with each decision; never the body."""
    policy: Policy | None  # None when the policy config is invalid
    method: str = ""
    host: str = ""
    path: str = ""
    request_id: str = ""
    sandbox_id: str = ""
    integrity_headers: tuple[str, ...] = ()

    @classmethod
    def from_preflight(cls, preflight: pb.HttpRequestHookPreflight) -> RequestInfo:
        try:
            # MessageToDict, not dict(): a Struct list stays a protobuf ListValue under dict().
            policy: Policy | None = parse_policy(MessageToDict(preflight.config))
        except PolicyError:
            policy = None
        target, context = preflight.request.target, preflight.context
        present = {h.name for h in preflight.request.headers} & INTEGRITY_HEADERS
        return cls(policy, target.method, target.host, target.path, context.request_id,
                   context.sandbox_id, tuple(sorted(present)))


def _denial(code: str, reason: str, findings: list[pb.Finding]) -> pb.HttpRequestHookResult:
    return pb.HttpRequestHookResult(deny=pb.HttpDenial(diagnostics=pb.MiddlewareDiagnostics(
        reason=reason, reason_code=code, findings=findings)))


def _finding(label: str, confidence: float | None = None) -> pb.Finding:
    return pb.Finding(type="guardrail", label=label, severity="high", count=1,
                      confidence=f"{confidence:.2f}" if confidence is not None else "")


def _unchanged(diagnostics: pb.MiddlewareDiagnostics | None = None) -> pb.HttpRequestHookResult:
    return pb.HttpRequestHookResult(whole_body_result=pb.HttpWholeBodyResult(
        unchanged=pb.HttpUnchanged(), diagnostics=diagnostics))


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
            bindings=[pb.MiddlewareBinding(
                operation=pb.SUPERVISOR_MIDDLEWARE_OPERATION_HTTP_REQUEST,
                phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS,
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
        info = RequestInfo(Policy())  # replaced by the preflight, which the contract sends first
        for event in request_iterator:
            kind = event.WhichOneof("event")
            if kind == "preflight":
                info = RequestInfo.from_preflight(event.preflight)
                result, finished = self._preflight(event.preflight, info)
                yield result
                if finished:
                    return
            elif kind == "whole_body":
                yield self._whole_body(event.whole_body.data, info)
                return
            elif kind == "session_end":
                return

    def _preflight(self, preflight, info: RequestInfo) -> tuple[pb.HttpRequestHookResult, bool]:
        """Returns (result, finished). Not finished means: send the whole body next."""
        if info.policy is None:
            _log(info, "deny", "invalid_config")
            return _denial("invalid_config", "policy config is invalid", [_finding("invalid_config", 1.0)]), True
        if info.method in SAFE_METHODS:
            return pb.HttpRequestHookResult(preflight_result=pb.HttpPreflightResult(
                continue_without_body=pb.HttpContinue())), True
        if pb.HTTP_BODY_MODE_WHOLE_BODY not in preflight.permitted_body_modes:  # e.g. compressed or too large
            _log(info, "deny", "body_not_inspectable")
            return _denial("body_not_inspectable", "whole-body mode unavailable", []), True
        limit = min(MAX_PAYLOAD, preflight.limits.max_whole_body_bytes)
        return pb.HttpRequestHookResult(preflight_result=pb.HttpPreflightResult(
            inspect=pb.HttpInspect(whole_body=pb.HttpWholeBodyMode(max_body_bytes=limit)))), False

    def _whole_body(self, data: bytes, info: RequestInfo) -> pb.HttpRequestHookResult:
        started = time.monotonic()
        policy = info.policy or Policy()
        if len(data) > MAX_PAYLOAD:  # the supervisor enforces the limit; do not rely on it alone
            _log(info, "deny", "body_over_limit", started)
            return _denial("guardrail_blocked", "guardrail label=body_over_limit", [_finding("body_over_limit", 1.0)])
        body = messages.parse_body(data)
        try:
            verdict = self.checker.check(body, policy)
        except Exception as e:  # re-raised: the supervisor fails closed (403 middleware_failed)
            _log(info, "error", f"{type(e).__name__}: {e}", started)
            raise
        if policy.mode is Mode.OBSERVE and verdict.decision is not Decision.ALLOW:
            _log(info, f"observe_{verdict.decision.value}", verdict.label, started)
            return _unchanged(pb.MiddlewareDiagnostics(reason_code="guardrail_observed",
                                                       findings=[_finding(verdict.label)]))
        if verdict.decision is Decision.REWRITE:
            return self._rewrite(body, verdict, info, started)
        _log(info, verdict.decision.value, verdict.label, started)
        if verdict.decision is Decision.ALLOW:
            return _unchanged()
        return _denial("guardrail_blocked", f"guardrail label={verdict.label}",
                       [_finding(verdict.label, verdict.confidence)])

    @staticmethod
    def _rewrite(body: messages.RequestBody, verdict: Verdict, info: RequestInfo,
                 started: float) -> pb.HttpRequestHookResult:
        assert verdict.rewritten_text is not None
        new_body = messages.replace_last_user_content(body, verdict.rewritten_text)
        if new_body is None:  # cannot map the masked text back into the request
            _log(info, "deny", "unmappable_rewrite", started)
            return _denial("guardrail_blocked", "guardrail label=unmappable_rewrite",
                           [_finding("unmappable_rewrite", 1.0)])
        _log(info, "rewrite", verdict.label, started)
        removals = [pb.HeaderMutation(remove=pb.RemoveHeader(name=name)) for name in info.integrity_headers]
        diagnostics = pb.MiddlewareDiagnostics(reason_code="guardrail_rewritten", findings=[_finding(verdict.label)])
        return pb.HttpRequestHookResult(whole_body_result=pb.HttpWholeBodyResult(
            replacement=new_body, header_mutations=removals, diagnostics=diagnostics))


def _log(info: RequestInfo, decision: str, label: str, started: float | None = None) -> None:
    """One audit line per decision. Request bodies and tokens are never logged."""
    elapsed = f"{(time.monotonic() - started) * 1000:.0f}" if started is not None else "-"
    level = logging.WARNING if decision == "error" else logging.INFO
    audit.log(level, "decision=%s label=%r method=%s host=%s path=%s request_id=%s sandbox_id=%s ms=%s",
              decision, label, info.method, info.host, info.path, info.request_id or "-",
              info.sandbox_id or "-", elapsed)
