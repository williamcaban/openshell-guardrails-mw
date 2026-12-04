import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from guardrails_mw.client import MAX_RESPONSE_BYTES, ChecksClient, GuardrailsError


class Server:
    """A local HTTP/1.1 server. `routes` maps a path to (status, headers, body bytes)."""

    def __init__(self):
        self.routes = {}
        self.requests = []  # (path, method, authorization header, client port)
        self.close_after_next = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def handle_any(self):
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                outer.requests.append((self.path, self.command, self.headers.get("authorization"), self.client_address[1]))
                status, headers, body = outer.routes[self.path]
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if outer.close_after_next:  # drop a kept-alive connection without saying so
                    outer.close_after_next = False
                    self.close_connection = True

            do_POST = do_GET = handle_any

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def ok(self, path, answer):
        self.routes[path] = (200, {}, json.dumps(answer).encode())


@pytest.fixture
def server():
    s = Server()
    yield s
    s.httpd.shutdown()


def test_answer_and_token(server):
    server.ok("/v1/checks", {"status": "passed"})
    client = ChecksClient(server.base + "/v1/checks", token="t")
    assert client.check({"messages": []}) == {"status": "passed"}
    assert server.requests[0][:3] == ("/v1/checks", "POST", "Bearer t")


def test_connections_are_reused(server):
    server.ok("/v1/checks", {"status": "passed"})
    client = ChecksClient(server.base + "/v1/checks")
    for _ in range(3):
        client.check({})
    assert len({port for *_, port in server.requests}) == 1


def test_stale_connection_is_retried_once(server):
    server.ok("/v1/checks", {"status": "passed"})
    client = ChecksClient(server.base + "/v1/checks")
    server.close_after_next = True
    client.check({})
    assert client.check({}) == {"status": "passed"}


def test_redirects_are_not_followed(server):
    server.routes["/redir"] = (302, {"location": "/other"}, b"")
    server.ok("/other", {"status": "passed"})
    with pytest.raises(GuardrailsError, match="HTTP 302"):
        ChecksClient(server.base + "/redir", token="secret").check({})
    assert [r[0] for r in server.requests] == ["/redir"]  # the token never went to /other


@pytest.mark.parametrize("status, body, message", [
    (500, b"{}", "HTTP 500"),
    (200, b"not json", "not JSON"),
    (200, b"[1]", "not a JSON object"),
    (200, b" " * (MAX_RESPONSE_BYTES + 1), "exceeds"),
])
def test_bad_answers_raise(server, status, body, message):
    server.routes["/v1/checks"] = (status, {}, body)
    with pytest.raises(GuardrailsError, match=message):
        ChecksClient(server.base + "/v1/checks").check({})


def test_only_http_urls():
    for url in ("file:///etc/passwd", "ftp://x/y", "https:///nohost"):
        with pytest.raises(ValueError):
            ChecksClient(url)


def test_unreachable_server_raises():
    with pytest.raises(ConnectionError):
        ChecksClient("http://127.0.0.1:9/v1/checks", timeout_s=1).check({})
