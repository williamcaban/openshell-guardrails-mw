"""Server assembly and CLI entry point."""
from __future__ import annotations

import argparse
import dataclasses
import logging
import signal
import sys
import threading
import time
from concurrent import futures

import grpc

from ._proto import pb_grpc
from .auth import JwtAuthInterceptor, JwtVerifier
from .checker import GuardrailChecker
from .files import Watch
from .service import GuardrailsMiddleware
from .settings import ConfigError, Settings

log = logging.getLogger("guardrails_mw")
# OpenShell docs: the middleware must accept messages of at least 4.5 MiB.
MAX_RECEIVE_BYTES = 5 * 1024 * 1024


def tls_credentials(cert_path: str, key_path: str) -> grpc.ServerCredentials:
    """Server credentials that pick up a rotated certificate on the next handshake."""
    def load() -> grpc.ServerCertificateConfiguration:
        with open(key_path, "rb") as key, open(cert_path, "rb") as cert:
            return grpc.ssl_server_certificate_configuration([(key.read(), cert.read())])

    watch = Watch(cert_path, key_path)

    def fetch() -> grpc.ServerCertificateConfiguration | None:
        if not watch.changed():
            return None
        try:
            config = load()
            log.info("reloaded TLS certificate")
            return config
        except Exception as e:  # keep the previous certificate
            log.error("TLS reload failed: %s", e)
            return None

    return grpc.dynamic_ssl_server_credentials(load(), fetch)


def build_server(settings: Settings) -> tuple[grpc.Server, int]:
    """Create a configured gRPC server. Returns (server, bound_port)."""
    interceptors = [JwtAuthInterceptor(JwtVerifier(settings))] if settings.auth_enabled else []
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=settings.max_workers),
        interceptors=interceptors,
        maximum_concurrent_rpcs=settings.max_concurrent_rpcs,
        options=[("grpc.max_receive_message_length", MAX_RECEIVE_BYTES)])
    middleware = GuardrailsMiddleware(settings, GuardrailChecker(settings))
    pb_grpc.add_SupervisorMiddlewareServicer_to_server(middleware, server)
    pb_grpc.add_HttpHooksServicer_to_server(middleware, server)
    if settings.tls_enabled:
        port = server.add_secure_port(settings.bind, tls_credentials(settings.tls_cert, settings.tls_key))
    else:
        port = server.add_insecure_port(settings.bind)  # development only
    return server, port


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="OpenShell guardrails middleware")
    parser.add_argument("--bind", default=Settings.bind)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = dataclasses.replace(Settings.from_env(), bind=args.bind)
        problems = settings.problems()
    except ConfigError as e:
        problems = e.problems
    if problems:
        sys.exit("configuration error:\n  " + "\n  ".join(problems))
    server, _ = build_server(settings)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):  # as PID 1 the default SIGTERM action is ignored
        signal.signal(sig, lambda *_: stop.set())
    server.start()
    transport = "TLS" if settings.tls_enabled else "PLAINTEXT"
    auth = " + JWT" if settings.auth_enabled else ", NO AUTH"
    checker = "" if settings.guardrails_url else ", DEMO CHECKER (not a security control)"
    log.info("guardrails-check listening on %s (%s%s%s)", settings.bind, transport, auth, checker)
    stop.wait()
    log.info("shutting down")
    time.sleep(settings.shutdown_delay_s)
    server.stop(settings.shutdown_grace_s).wait()
