"""Gateway authentication: validate the EdDSA bearer JWT on every inbound call.

Contract (docs.nvidia.com/openshell/latest/extensibility, "Authenticating Extensions"):
alg EdDSA (pinned here, never read from the token), typ openshell-ext+jwt,
iss openshell-gateway:<gateway_id>, aud = registration audience, exp checked.
A repeated jti is NOT rejected (tokens are reused until rotation).
The header name is not stated in the docs; "authorization: Bearer" is assumed.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import grpc
import jwt
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from jwt import PyJWKClient

from .files import Watch
from .settings import Settings

log = logging.getLogger("guardrails_mw.auth")
TOKEN_TYPE = "openshell-ext+jwt"
ALGORITHMS = ["EdDSA"]
JWKS_TIMEOUT_S = 5.0
JWKS_CACHE_S = 300.0
# Callers are not authenticated yet when they pick a `kid`. An unknown kid refetches the JWKS
# at most this often, so random kids cannot turn into a stream of outbound requests.
JWKS_MIN_REFRESH_S = 60.0


class AuthError(Exception):
    pass


class JwksKeys:
    """Signing keys from an https JWKS endpoint, looked up by the token's `kid`."""

    def __init__(self, url: str, clock: Callable[[], float] = time.monotonic,
                 client: PyJWKClient | None = None):
        self._client = client or PyJWKClient(url, lifespan=JWKS_CACHE_S, timeout=JWKS_TIMEOUT_S)
        self._clock = clock
        self._lock = threading.Lock()
        self._last_refresh = float("-inf")

    def keys_for(self, kid: str | None) -> list[Any]:
        keys = self._matching(kid, refresh=False)  # served from cache, fetched when it expires
        if keys:
            return keys
        with self._lock:
            if self._clock() - self._last_refresh < JWKS_MIN_REFRESH_S:
                raise AuthError("unknown key id")
            self._last_refresh = self._clock()
        keys = self._matching(kid, refresh=True)
        if not keys:
            raise AuthError("unknown key id")
        return keys

    def _matching(self, kid: str | None, refresh: bool) -> list[Any]:
        return [k.key for k in self._client.get_signing_keys(refresh=refresh) if kid is None or k.key_id == kid]


class JwtVerifier:
    def __init__(self, settings: Settings):
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience
        self._path = settings.jwt_key_file
        self._static_keys: list[Any] = []
        self._jwks: JwksKeys | None = None
        self._watch: Watch | None = None
        if settings.jwks_url:
            self._jwks = JwksKeys(settings.jwks_url)
        elif settings.jwt_key_file:
            self._watch = Watch(self._path)
            self._static_keys = load_keys(self._path)

    def _reload_if_changed(self) -> None:
        if self._watch and self._watch.changed():
            try:
                self._static_keys = load_keys(self._path)
                log.info("reloaded gateway keys")
            except Exception as e:  # keep verifying against the previous keys; never skip verification
                log.error("gateway key reload failed, keeping previous keys: %s", e)

    def verify(self, token: str) -> dict[str, Any]:
        self._reload_if_changed()
        try:
            header = jwt.get_unverified_header(token)
            if header.get("typ") != TOKEN_TYPE:
                raise AuthError("unexpected token type")
            keys = self._jwks.keys_for(header.get("kid")) if self._jwks else self._static_keys
            last: Exception | None = None
            for key in keys:  # a static set has no kid to match: try each key
                try:
                    claims: dict[str, Any] = jwt.decode(
                        token, key, algorithms=ALGORITHMS, issuer=self._issuer, audience=self._audience,
                        options={"require": ["exp", "iss", "aud"]})
                    return claims
                except jwt.InvalidSignatureError as e:
                    last = e
            raise AuthError(str(last) if last else "no verification key")
        except (jwt.PyJWTError, ValueError) as e:
            raise AuthError(str(e)) from e


def load_keys(path: str) -> list[Any]:
    """Public keys from a PEM file or a JWKS JSON document."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.lstrip().startswith(b"{"):
        return [k.key for k in jwt.PyJWKSet.from_dict(json.loads(raw)).keys]
    return [load_pem_public_key(raw)]


class JwtAuthInterceptor(grpc.ServerInterceptor):
    """Rejects any RPC without a valid bearer token, before the handler runs."""

    def __init__(self, verifier: JwtVerifier):
        self._verifier = verifier

    def intercept_service(self, continuation, details):
        handler = continuation(details)
        if handler is None:
            return None
        metadata = dict(details.invocation_metadata or ())
        value = metadata.get("authorization", "")
        try:
            if not value.lower().startswith("bearer "):
                raise AuthError("missing bearer token")
            self._verifier.verify(value[len("bearer "):].strip())
            return handler
        except AuthError as e:
            log.warning("rejected %s: %s", details.method, e)
            return _reject(handler)


def _reject(handler):
    def abort(_request, context):
        context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid or missing gateway token")

    if handler.request_streaming and handler.response_streaming:
        return grpc.stream_stream_rpc_method_handler(abort)
    if handler.request_streaming:
        return grpc.stream_unary_rpc_method_handler(abort)
    if handler.response_streaming:
        return grpc.unary_stream_rpc_method_handler(abort)
    return grpc.unary_unary_rpc_method_handler(abort)
