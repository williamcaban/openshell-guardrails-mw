"""Process configuration, read once from the environment."""
from __future__ import annotations

import os
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypeVar

REGISTRATION_NAME = "guardrails-check"
N = TypeVar("N", int, float)


class ConfigError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Settings:
    # Guardrails backend
    guardrails_url: str = ""  # full checks URL; empty = demo mode, development only (not a security control)
    guardrails_model: str = ""
    guardrails_token: str = ""
    guardrails_ca_file: str = ""  # PEM CA bundle for an https checks URL signed by a private CA
    guardrails_allow_http: bool = False  # plaintext checks URL outside development: explicit opt-in
    guardrails_timeout_s: float = 5.0  # per call; keep below the registration timeout
    parallel_checks: int = 8  # concurrent calls for one request
    max_inflight_checks: int = 64  # concurrent calls for the whole replica
    cache_ttl_s: float = 300.0  # how long a passed tool exchange or extra text is remembered; 0 disables
    # Listener
    bind: str = "0.0.0.0:50051"
    max_workers: int = 64  # concurrent requests; each holds a thread while the checks run
    max_concurrent_rpcs: int = 128  # beyond this, calls are refused at once (RESOURCE_EXHAUSTED)
    shutdown_delay_s: float = 5.0  # keep serving after SIGTERM while endpoints update
    shutdown_grace_s: float = 15.0  # then let in-flight calls finish
    tls_cert: str = ""  # PEM server certificate chain
    tls_key: str = ""  # PEM private key
    allow_insecure: bool = False  # plaintext, no token, demo mode allowed: development only
    # Gateway authentication (JWT, EdDSA)
    jwt_key_file: str = ""  # PEM public key or JWKS JSON file from the gateway operator
    jwks_url: str = ""  # alternative: JWKS endpoint served over TLS
    jwt_issuer: str = ""  # openshell-gateway:<gateway_id>
    jwt_audience: str = f"urn:openshell:extension:middleware:{REGISTRATION_NAME}"

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        """Read the environment. Raises ConfigError listing every value that is not a number."""
        errors: list[str] = []

        def number(name: str, default: N, kind: Callable[[str], N]) -> N:
            raw = env.get(name, "")
            if not raw:
                return default
            try:
                return kind(raw)
            except ValueError:
                errors.append(f"{name} must be {'an integer' if kind is int else 'a number'}, got {raw!r}")
                return default

        settings = cls(
            guardrails_url=env.get("GUARDRAILS_URL", ""),
            guardrails_model=env.get("GUARDRAILS_MODEL", ""),
            guardrails_token=env.get("GUARDRAILS_TOKEN", ""),
            guardrails_ca_file=env.get("GUARDRAILS_CA_FILE", ""),
            guardrails_allow_http=env.get("GUARDRAILS_ALLOW_HTTP", "") == "1",
            guardrails_timeout_s=number("GUARDRAILS_TIMEOUT_S", cls.guardrails_timeout_s, float),
            parallel_checks=number("GUARDRAILS_PARALLEL_CHECKS", cls.parallel_checks, int),
            max_inflight_checks=number("GUARDRAILS_MAX_INFLIGHT", cls.max_inflight_checks, int),
            cache_ttl_s=number("GUARDRAILS_CACHE_TTL_S", cls.cache_ttl_s, float),
            max_workers=number("MAX_WORKERS", cls.max_workers, int),
            max_concurrent_rpcs=number("MAX_CONCURRENT_RPCS", cls.max_concurrent_rpcs, int),
            shutdown_delay_s=number("SHUTDOWN_DELAY_S", cls.shutdown_delay_s, float),
            shutdown_grace_s=number("SHUTDOWN_GRACE_S", cls.shutdown_grace_s, float),
            tls_cert=env.get("TLS_CERT_FILE", ""),
            tls_key=env.get("TLS_KEY_FILE", ""),
            allow_insecure=env.get("ALLOW_INSECURE_TRANSPORT", "") == "1",
            jwt_key_file=env.get("JWT_KEY_FILE", ""),
            jwks_url=env.get("JWKS_URL", ""),
            jwt_issuer=env.get("JWT_ISSUER", ""),
            jwt_audience=env.get("JWT_AUDIENCE", cls.jwt_audience),
        )
        if errors:
            raise ConfigError(errors)
        return settings

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    @property
    def auth_enabled(self) -> bool:
        return bool(self.jwt_key_file or self.jwks_url)

    def problems(self) -> list[str]:
        """Return startup configuration errors. Secure by default: insecure
        transport and the demo checker must be requested explicitly."""
        errs = []
        positive = {
            "MAX_WORKERS": self.max_workers,
            "GUARDRAILS_PARALLEL_CHECKS": self.parallel_checks,
            "GUARDRAILS_MAX_INFLIGHT": self.max_inflight_checks,
            "MAX_CONCURRENT_RPCS": self.max_concurrent_rpcs,
            "GUARDRAILS_TIMEOUT_S": self.guardrails_timeout_s,
        }
        errs += [f"{name} must be greater than 0" for name, value in positive.items() if value <= 0]
        not_negative = {"GUARDRAILS_CACHE_TTL_S": self.cache_ttl_s, "SHUTDOWN_DELAY_S": self.shutdown_delay_s,
                        "SHUTDOWN_GRACE_S": self.shutdown_grace_s}
        errs += [f"{name} must not be negative" for name, value in not_negative.items() if value < 0]
        errs += self._guardrails_problems()
        if bool(self.tls_cert) != bool(self.tls_key):
            errs.append("TLS_CERT_FILE and TLS_KEY_FILE must be set together")
        if self.jwt_key_file and self.jwks_url:
            errs.append("set only one of JWT_KEY_FILE and JWKS_URL")
        if self.auth_enabled and not self.jwt_issuer:
            errs.append("JWT_ISSUER (openshell-gateway:<gateway_id>) is required with JWT validation")
        if self.jwks_url and not self.jwks_url.startswith("https://"):
            errs.append("JWKS_URL must be https")
        if not self.allow_insecure:
            if not self.tls_enabled:
                errs.append("TLS_CERT_FILE/TLS_KEY_FILE required (or ALLOW_INSECURE_TRANSPORT=1 for development)")
            if not self.auth_enabled:
                errs.append("JWT_KEY_FILE or JWKS_URL required (or ALLOW_INSECURE_TRANSPORT=1 for development)")
        return errs

    def _guardrails_problems(self) -> list[str]:
        if not self.guardrails_url:
            if self.allow_insecure:
                return []  # demo mode, development only
            return ["GUARDRAILS_URL is required: without it only a demo regex runs "
                    "(or ALLOW_INSECURE_TRANSPORT=1 for development)"]
        errs = []
        if not self.guardrails_model:
            errs.append("GUARDRAILS_MODEL is required: the checks API marks model as required")
        url = urllib.parse.urlsplit(self.guardrails_url)
        if url.scheme not in ("http", "https") or not url.hostname:
            errs.append("GUARDRAILS_URL must be an http:// or https:// URL with a host")
        elif url.scheme == "http" and not self.allow_insecure:
            if not self.guardrails_allow_http:
                errs.append("GUARDRAILS_URL must be https: request bodies and verdicts cross the network "
                            "(or GUARDRAILS_ALLOW_HTTP=1 to accept plaintext)")
            if self.guardrails_token:
                errs.append("GUARDRAILS_TOKEN needs an https GUARDRAILS_URL: it would be sent in plaintext")
        if self.guardrails_ca_file and url.scheme != "https":
            errs.append("GUARDRAILS_CA_FILE needs an https GUARDRAILS_URL")
        return errs
