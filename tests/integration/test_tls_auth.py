"""TLS + JWT against an in-process server: token rules, key and certificate rotation, startup policy.
The checks URL is never called: only Describe and a hook stream without a body are sent."""
import base64
import datetime as dt
import json
import os
import time

import grpc
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import NameOID

from guardrails_mw._proto import ext, pb, pb_grpc
from guardrails_mw.server import build_server
from guardrails_mw.settings import Settings

ISS, AUD = "openshell-gateway:test-gw", "urn:openshell:extension:middleware:guardrails-check"
PEM = serialization.Encoding.PEM
GATEWAY = ext.PeerMetadata(protocol_version=ext.ProtocolVersion(major=1, minor=0),
                           supported_capabilities=["openshell.supervisor-middleware.contract"])
UNAUTHENTICATED = grpc.StatusCode.UNAUTHENTICATED


def write(path, data):
    """Replace a file atomically, the way a mounted volume update does."""
    with open(f"{path}.new", "wb") as f:
        f.write(data)
    os.replace(f"{path}.new", path)
    return str(path)


def certificate():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256()))
    return cert.public_bytes(PEM), key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def jwks(key):
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    x = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return json.dumps({"keys": [{"kty": "OKP", "crv": "Ed25519", "kid": "k", "x": x}]}).encode()


def token(key, alg="EdDSA", typ="openshell-ext+jwt", iss=ISS, aud=AUD, exp=300):
    claims = {"iss": iss, "aud": aud, "exp": int(time.time()) + exp, "caller_kind": "gateway", "jti": "same"}
    return jwt.encode(claims, key, algorithm=alg, headers={"typ": typ})


class Server:
    def __init__(self, tmp_path, key_file):
        self.cert, key = certificate()
        self.cert_path = write(tmp_path / "tls.crt", self.cert)
        self.key_path = write(tmp_path / "tls.key", key)
        settings = Settings(bind="127.0.0.1:0", tls_cert=self.cert_path, tls_key=self.key_path, jwt_key_file=key_file,
                            jwt_issuer=ISS, guardrails_url="https://checks.invalid/v1/checks", guardrails_model="m")
        assert settings.problems() == []
        self.server, self.port = build_server(settings)
        self.server.start()

    def channel(self, tls=True, root=None):
        if not tls:
            return grpc.insecure_channel(f"127.0.0.1:{self.port}")
        creds = grpc.ssl_channel_credentials(root_certificates=root or self.cert)
        return grpc.secure_channel(f"localhost:{self.port}", creds, options=[("grpc.use_local_subchannel_pool", 1)])

    def describe(self, tok, tls=True, root=None):
        metadata = (("authorization", f"Bearer {tok}"),) if tok else ()
        with self.channel(tls, root) as ch:
            try:
                return pb_grpc.SupervisorMiddlewareStub(ch).Describe(
                    pb.MiddlewareDescribeRequest(gateway=GATEWAY), metadata=metadata, timeout=5)
            except grpc.RpcError as e:
                return e.code()

    def hook(self, tok):
        metadata = (("authorization", f"Bearer {tok}"),) if tok else ()
        events = iter([pb.HttpRequestHookEvent(begin=pb.HttpBegin())])
        with self.channel() as ch:
            try:
                list(pb_grpc.HttpHooksStub(ch).EvaluateHttpRequestHook(events, metadata=metadata, timeout=5))
                return "OK"
            except grpc.RpcError as e:
                return e.code()


SIGNER = ed25519.Ed25519PrivateKey.generate()


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("tls")
    pub = SIGNER.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    s = Server(tmp, write(tmp / "gw.pub", pub))
    yield s
    s.server.stop(0)


def test_valid_token(server):
    manifest = server.describe(token(SIGNER))
    assert manifest.expected_audience == AUD
    assert server.describe(token(SIGNER)).expected_audience == AUD  # the same jti may be reused
    assert server.hook(token(SIGNER)) == "OK"


@pytest.mark.parametrize("label, make", [
    ("no token", lambda: None),
    ("wrong audience", lambda: token(SIGNER, aud="urn:other")),
    ("wrong issuer", lambda: token(SIGNER, iss="openshell-gateway:evil")),
    ("expired", lambda: token(SIGNER, exp=-10)),
    ("wrong typ", lambda: token(SIGNER, typ="JWT")),
    ("another key", lambda: token(ed25519.Ed25519PrivateKey.generate())),
    ("HS256 forged", lambda: token("x" * 32, alg="HS256")),
    ("alg none", lambda: jwt.encode({"iss": ISS, "aud": AUD, "exp": int(time.time()) + 300}, None, algorithm="none",
                                    headers={"typ": "openshell-ext+jwt"})),
])
def test_rejected_tokens(server, label, make):
    assert server.describe(make()) == UNAUTHENTICATED


def test_streaming_hook_needs_a_token(server):
    assert server.hook(None) == UNAUTHENTICATED


def test_plaintext_client_is_refused(server):
    assert server.describe(token(SIGNER), tls=False) == grpc.StatusCode.UNAVAILABLE


def test_key_and_certificate_rotation(tmp_path):
    old, new = ed25519.Ed25519PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate()
    key_file = write(tmp_path / "jwks.json", jwks(old))
    s = Server(tmp_path, key_file)
    try:
        assert s.describe(token(old)).expected_audience == AUD
        write(tmp_path / "jwks.json", jwks(new))
        time.sleep(1.1)  # key files are re-checked at most once a second
        assert s.describe(token(new)).expected_audience == AUD
        assert s.describe(token(old)) == UNAUTHENTICATED
        write(tmp_path / "jwks.json", b"{not json")
        time.sleep(1.1)
        assert s.describe(token(new)).expected_audience == AUD  # a broken file keeps the previous keys
        assert s.describe(token(old)) == UNAUTHENTICATED
        cert2, key2 = certificate()
        write(tmp_path / "tls.key", key2)
        write(tmp_path / "tls.crt", cert2)
        time.sleep(1.1)
        assert s.describe(token(new), root=cert2).expected_audience == AUD
    finally:
        s.server.stop(0)
