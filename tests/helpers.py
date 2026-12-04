"""Test helpers: an in-process middleware driven over gRPC, and a recording fake checks server."""
from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import grpc
from google.protobuf import struct_pb2

from guardrails_mw._proto import pb, pb_grpc
from guardrails_mw.server import build_server
from guardrails_mw.settings import Settings

WHOLE_BODY = (pb.HTTP_BODY_MODE_WHOLE_BODY,)


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def assistant(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def tool_call(call_id: str, arguments: str, name: str = "f") -> dict[str, Any]:
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]}


def tool_result(call_id: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": text, **extra}


class Middleware:
    """The middleware in-process, plaintext, against a checks URL (empty: demo mode)."""

    def __init__(self, url: str = "", model: str = "m", timeout_s: float = 5.0, **settings: Any):
        self.server, port = build_server(Settings(
            bind="127.0.0.1:0", allow_insecure=True, guardrails_url=url, guardrails_model=model,
            guardrails_timeout_s=timeout_s, **settings))
        self.server.start()
        self.channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        self.hooks = pb_grpc.HttpHooksStub(self.channel)
        self.control = pb_grpc.SupervisorMiddlewareStub(self.channel)

    def results(self, body: dict[str, Any] | bytes | None, method: str = "POST",
                body_modes: Iterable[int] = WHOLE_BODY, **config: Any) -> list[pb.HttpRequestHookResult]:
        """Drive one HTTP hook stream and return every result the middleware sent."""
        struct = struct_pb2.Struct()
        struct.update(config)
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()

        def events():
            yield pb.HttpRequestHookEvent(preflight=pb.HttpRequestHookPreflight(
                request=pb.HttpRequestPreflightHead(
                    target=pb.HttpRequestTarget(method=method, host="api.example.com", path="/v1/chat")),
                phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_CREDENTIALS, middleware_name="guardrails-check",
                config=struct, permitted_body_modes=list(body_modes),
                limits=pb.HttpBodyLimits(max_whole_body_bytes=262144)))
            yield pb.HttpRequestHookEvent(begin=pb.HttpBegin())
            if data is not None:
                yield pb.HttpRequestHookEvent(whole_body=pb.HttpWholeBody(data=data))

        return list(self.hooks.EvaluateHttpRequestHook(events(), timeout=30))

    def response_results(self, body: Any, method: str = "POST", status: int = 200,
                         body_modes: Iterable[int] = WHOLE_BODY, unavailable: int | None = None,
                         headers: Iterable[str] = (), **config: Any) -> list[pb.HttpResponseHookResult]:
        """Drive one response hook stream. `responses: check` is set unless `config` overrides it."""
        struct = struct_pb2.Struct()
        struct.update({"responses": "check", **config})
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        modes = list(body_modes)
        missing = [] if unavailable is None else [
            pb.HttpBodyModeUnavailable(mode=pb.HTTP_BODY_MODE_WHOLE_BODY, reason=unavailable)]

        def events():
            yield pb.HttpResponseHookEvent(preflight=pb.HttpResponseHookPreflight(
                response=pb.HttpResponsePreflightHead(
                    target=pb.HttpRequestTarget(method=method, host="api.example.com", path="/v1/chat"),
                    status_code=status, headers=[pb.HttpHeader(name=h, value="x") for h in headers]),
                phase=pb.SUPERVISOR_MIDDLEWARE_PHASE_PRE_RETURN, middleware_name="guardrails-check",
                config=struct, permitted_body_modes=modes, unavailable_body_modes=missing,
                limits=pb.HttpBodyLimits(max_whole_body_bytes=262144)))
            yield pb.HttpResponseHookEvent(begin=pb.HttpBegin())
            if data is not None:
                yield pb.HttpResponseHookEvent(whole_body=pb.HttpWholeBody(data=data))

        return list(self.hooks.EvaluateHttpResponseHook(events(), timeout=30))

    def respond(self, body: Any, **options: Any) -> tuple[str, Any]:
        """Like `run`, for a response. DENY means the response is blocked."""
        try:
            last = self.response_results(body, **options)[-1]
        except grpc.RpcError as e:
            return "RPC_ERROR", e.code().name
        if last.HasField("block_delivery"):
            diagnostics = last.block_delivery.diagnostics
            return "DENY", diagnostics.findings[0].label if diagnostics.findings else diagnostics.reason_code
        if last.HasField("preflight_result"):
            return "SKIP", None
        result = last.whole_body_result
        if result.WhichOneof("body") == "replacement":
            return "REWRITE", json.loads(result.replacement)
        return "PASS", None

    def run(self, body: dict[str, Any] | bytes, **config: Any) -> tuple[str, Any]:
        """Return ('DENY', label) | ('REWRITE', new body) | ('PASS', None) | ('RPC_ERROR', code name).
        An RPC error is what the supervisor turns into a fail-closed 403 middleware_failed."""
        try:
            last = self.results(body, **config)[-1]
        except grpc.RpcError as e:
            return "RPC_ERROR", e.code().name
        if last.HasField("deny"):
            return "DENY", last.deny.diagnostics.findings[0].label
        result = last.whole_body_result
        if result.WhichOneof("body") == "replacement":
            return "REWRITE", json.loads(result.replacement)
        return "PASS", None

    def stop(self) -> None:
        self.channel.close()
        self.server.stop(0)


class FakeChecks:
    """Recording stand-in for NeMo /v1/checks. Like NeMo, input rails read only the last user
    message and tool rails read all tool traffic that is sent. In the judged text, "bad" blocks,
    "mask" is masked to "[X]", "nostatus" answers without a status and "spurious" reports
    "modified" without changing anything."""

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.delay_s = 0.0
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                payload = json.loads(self.rfile.read(int(self.headers["content-length"])))
                with fake._lock:
                    fake.payloads.append(payload)
                    fake.auth_headers.append(self.headers.get("authorization"))
                time.sleep(fake.delay_s)
                data = json.dumps(fake.answer(payload)).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1/checks"

    @staticmethod
    def answer(payload: dict[str, Any]) -> dict[str, Any]:
        msgs = payload["messages"]
        rail_types = payload.get("guardrails", {}).get("rail_types")
        judged = [m for m in msgs if m["role"] == "user"][-1:] if not rail_types or "input" in rail_types else []
        if rail_types and "output" in rail_types:
            judged += msgs[-1:]
        if rail_types and {"tool_call", "tool_result"} & set(rail_types):
            judged += [m for m in msgs if m["role"] == "tool" or m.get("tool_calls")]
        text = json.dumps(judged)
        last = msgs[-1].get("content")
        if "bad" in text:
            return {"status": "blocked", "rail": "fake rail", "content": ""}
        if "nostatus" in text:
            return {"content": last}
        if "mask" in text:
            return {"status": "modified", "content": "[X]"}
        if "spurious" in text:
            return {"status": "modified", "content": last}
        return {"status": "passed", "content": last}

    def close(self) -> None:
        self.httpd.shutdown()
