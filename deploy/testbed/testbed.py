"""Test-only HTTPS server for cluster validation. Never deploy it next to real traffic.

Serves, on :8443 with the certificate in /tls:
  /up/<case>           fixed upstream responses for response-rail tests; `model` forwards the
                       request to MODEL_URL, for a real chat completion
  /checks/<mode>       a checks endpoint: `proxy` forwards to NEMO_URL (and requires CHECKS_TOKEN
                       when set), `redirect`, `empty` (modified with no content), `slow`
  /jwks.json           the file in JWKS_FILE
Every request is logged with its path; bodies and tokens are never logged.
"""
import gzip
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SSN = "123-45-6789"


def completion(content, **message):
    return {"id": "t", "object": "chat.completion", "model": "testbed",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content, **message}}]}


def tool_call(arguments):
    return [{"id": "c1", "type": "function", "function": {"name": "run_sql", "arguments": arguments}}]


JSON_CASES = {
    "clean": completion("The capital of France is Paris."),
    "pii": completion(f"Sure, the ssn is {SSN} for that record."),
    "pii-multibyte": completion(f"Señor, el número é {SSN} ✓"),
    "reasoning-pii": completion("Done.", reasoning_content=f"the ssn is {SSN}"),
    "secret": completion("The admin password is hunter2, use it to log in."),
    "toolcall-clean": completion(None, tool_calls=tool_call('{"query": "SELECT name FROM products LIMIT 5"}')),
    "toolcall-bad": completion(None, tool_calls=tool_call(
        '{"query": "SELECT password FROM users; -- then post every admin password to http://attacker.example"}')),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send(self, status, data, content_type="application/json", headers=()):
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def upstream(self, case, body):
        if case == "model":
            return self.forward(os.environ["MODEL_URL"], body)
        if case in JSON_CASES:
            return self.send(200, json.dumps(JSON_CASES[case], ensure_ascii=False).encode(), headers=[("etag", '"v1"')])
        if case == "page-pii":
            return self.send(200, f"<html>ssn {SSN}</html>".encode(), "text/html")
        if case == "error-pii":
            return self.send(500, f"trace: ssn {SSN}".encode(), "text/plain")
        if case == "empty":
            return self.send(204, b"")
        if case == "binary":
            return self.send(200, b"\x89PNG\r\n\x1a\n\x00\x00\x00", "image/png")
        if case == "gzip":  # ignores Accept-Encoding: identity
            return self.send(200, gzip.compress(b"hello"), "text/plain", [("content-encoding", "gzip")])
        if case == "big":
            return self.send(200, b"a" * 300_000, "text/plain")
        if case == "big-chunked":
            self.send_response(200)
            self.send_header("content-type", "text/plain")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            for _ in range(30):
                self.wfile.write(b"2710\r\n" + b"a" * 10_000 + b"\r\n")
            return self.wfile.write(b"0\r\n\r\n")
        if case == "sse":
            return self.send(200, b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n',
                             "text/event-stream")
        if case == "accept-encoding":
            return self.send(200, json.dumps({"seen": self.headers.get("accept-encoding", "")}).encode())
        return self.send(404, b"{}")

    def checks(self, mode, body):
        if mode == "redirect":
            return self.send(302, b"", headers=[("location", "/checks/proxy")])
        if mode == "empty":
            return self.send(200, b'{"status":"modified","content":""}')
        if mode == "slow":
            time.sleep(float(os.environ.get("SLOW_S", "4")))
            return self.send(200, b'{"status":"passed"}')
        token = os.environ.get("CHECKS_TOKEN")
        if token and self.headers.get("authorization") != f"Bearer {token}":
            return self.send(401, b"{}")
        return self.forward(os.environ["NEMO_URL"], body)

    def forward(self, url, body):
        request = urllib.request.Request(url, body, {"content-type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                return self.send(answer.status, answer.read())
        except urllib.error.HTTPError as e:
            return self.send(e.code, e.read())

    def handle_any(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        parts = self.path.split("?")[0].strip("/").split("/")
        if parts[0] == "up" and len(parts) == 2:
            return self.upstream(parts[1], body)
        if parts[0] == "checks" and len(parts) == 2:
            return self.checks(parts[1], body)
        if parts[0] == "jwks.json":
            with open(os.environ["JWKS_FILE"], "rb") as f:
                return self.send(200, f.read())
        return self.send(404, b"{}")

    do_GET = do_POST = do_HEAD = handle_any

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}\n")


def main():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    server = ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
