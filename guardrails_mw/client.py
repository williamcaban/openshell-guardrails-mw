"""HTTP client for the guardrails checks endpoint.

Keeps connections open between calls, never follows redirects (a 3xx is an error, so the bearer
token and the verdict never come from another location), and caps the answer size. Every error
raises; the caller turns that into a fail-closed denial.
"""
from __future__ import annotations

import http.client
import json
import ssl
import threading
import urllib.parse
from typing import Any

MAX_RESPONSE_BYTES = 1024 * 1024
# A kept-alive connection the server already closed fails like this on first use. The request
# is safe to repeat once on a new connection: a check has no side effects.
_STALE_CONNECTION = (ConnectionError, http.client.BadStatusLine)


class GuardrailsError(Exception):
    """The checks endpoint did not return a usable answer."""


class ChecksClient:
    def __init__(self, url: str, token: str = "", timeout_s: float = 5.0, ca_file: str = "",
                 max_idle: int = 8):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("checks URL must be http:// or https:// with a host")
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port
        self._target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._timeout_s = timeout_s
        self._tls = ssl.create_default_context(cafile=ca_file or None) if self._https else None
        self._headers = {"content-type": "application/json", "accept": "application/json"}
        if token:
            self._headers["authorization"] = f"Bearer {token}"
        self._idle: list[http.client.HTTPConnection] = []
        self._max_idle = max_idle
        self._lock = threading.Lock()

    def check(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST the payload and return the JSON object the server answered with."""
        data = json.dumps(payload).encode()
        conn, reused = self._take()
        try:
            try:
                status, body, reusable = self._exchange(conn, data)
            except _STALE_CONNECTION:
                if not reused:
                    raise
                conn.close()
                conn = self._connect()
                status, body, reusable = self._exchange(conn, data)
        except BaseException:
            conn.close()
            raise
        if reusable:
            self._give_back(conn)
        else:
            conn.close()
        if not 200 <= status < 300:
            raise GuardrailsError(f"checks endpoint answered HTTP {status}")
        try:
            answer = json.loads(body)
        except ValueError as e:
            raise GuardrailsError("checks endpoint answer is not JSON") from e
        if not isinstance(answer, dict):
            raise GuardrailsError("checks endpoint answer is not a JSON object")
        return answer

    def _exchange(self, conn: http.client.HTTPConnection, data: bytes) -> tuple[int, bytes, bool]:
        conn.request("POST", self._target, body=data, headers=self._headers)
        response = conn.getresponse()
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise GuardrailsError(f"checks endpoint answer exceeds {MAX_RESPONSE_BYTES} bytes")
        return response.status, body, not response.will_close

    def _connect(self) -> http.client.HTTPConnection:
        if self._https:
            return http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout_s, context=self._tls)
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout_s)

    def _take(self) -> tuple[http.client.HTTPConnection, bool]:
        with self._lock:
            if self._idle:
                return self._idle.pop(), True
        return self._connect(), False

    def _give_back(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            if len(self._idle) < self._max_idle:
                self._idle.append(conn)
                return
        conn.close()
