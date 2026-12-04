import os
import tomllib

import pytest

from guardrails_mw import __version__
from guardrails_mw.auth import JWKS_MIN_REFRESH_S, AuthError, JwksKeys
from guardrails_mw.files import Watch
from guardrails_mw.settings import ConfigError, Settings

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SECURE = dict(tls_cert="c", tls_key="k", jwt_key_file="j", jwt_issuer="openshell-gateway:x")


def test_version_matches_pyproject():
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
        assert tomllib.load(f)["project"]["version"] == __version__


def test_from_env_reports_every_bad_number():
    with pytest.raises(ConfigError) as e:
        Settings.from_env({"GUARDRAILS_TIMEOUT_S": "fast", "MAX_WORKERS": "1.5"})
    assert len(e.value.problems) == 2


def test_from_env_reads_values():
    s = Settings.from_env({"GUARDRAILS_URL": "https://n/v1/checks", "GUARDRAILS_MAX_INFLIGHT": "3",
                           "GUARDRAILS_ALLOW_HTTP": "1"})
    assert (s.guardrails_url, s.max_inflight_checks, s.guardrails_allow_http) == ("https://n/v1/checks", 3, True)


@pytest.mark.parametrize("overrides, fragment", [
    ({}, "GUARDRAILS_URL is required"),
    ({"guardrails_url": "file:///x", "guardrails_model": "m"}, "http:// or https://"),
    ({"guardrails_url": "http://n/c", "guardrails_model": "m"}, "must be https"),
    ({"guardrails_url": "https://n/c"}, "GUARDRAILS_MODEL is required"),
    ({"guardrails_url": "http://n/c", "guardrails_model": "m", "guardrails_ca_file": "ca.pem",
      "guardrails_allow_http": True}, "GUARDRAILS_CA_FILE needs"),
    ({"guardrails_url": "https://n/c", "guardrails_model": "m", "guardrails_timeout_s": 0}, "GUARDRAILS_TIMEOUT_S"),
    ({"guardrails_url": "https://n/c", "guardrails_model": "m", "cache_ttl_s": -1}, "GUARDRAILS_CACHE_TTL_S"),
])
def test_secure_mode_problems(overrides, fragment):
    assert any(fragment in p for p in Settings(**SECURE, **overrides).problems())


def test_secure_https_settings_are_accepted():
    assert Settings(**SECURE, guardrails_url="https://n/v1/checks", guardrails_model="m", guardrails_token="t").problems() == []


def test_development_mode_allows_demo_and_http():
    assert Settings(allow_insecure=True).problems() == []
    assert Settings(allow_insecure=True, guardrails_url="http://n/c", guardrails_model="m", guardrails_token="t").problems() == []


# -- JWKS refresh -------------------------------------------------------------------
class Key:
    def __init__(self, kid):
        self.key_id, self.key = kid, f"key-{kid}"


class FakeJwksClient:
    """Like PyJWKClient: serves a cached key set until asked to refresh."""

    def __init__(self):
        self.published, self.cached, self.fetches = ["a"], ["a"], 0

    def get_signing_keys(self, refresh=False):
        if refresh:
            self.fetches += 1
            self.cached = list(self.published)
        return [Key(k) for k in self.cached]


def test_unknown_kid_refetches_at_most_once_per_interval():
    now = [0.0]
    fake = FakeJwksClient()
    keys = JwksKeys("https://x", clock=lambda: now[0], client=fake)
    assert keys.keys_for("a") == ["key-a"]
    for _ in range(50):  # random kids from unauthenticated callers
        with pytest.raises(AuthError):
            keys.keys_for("random")
    assert fake.fetches == 1
    fake.published.append("b")  # the gateway rotated its key
    now[0] = JWKS_MIN_REFRESH_S + 1
    assert keys.keys_for("b") == ["key-b"] and fake.fetches == 2


# -- file watch ---------------------------------------------------------------------
def test_watch_checks_at_most_once_per_interval(tmp_path):
    path = tmp_path / "key.pem"
    path.write_text("one")
    now = [0.0]
    watch = Watch(str(path), min_interval_s=1.0, clock=lambda: now[0])
    path.write_text("two, longer")
    assert not watch.changed()  # within the interval: not looked at
    now[0] = 1.5
    assert watch.changed() and not watch.changed()
    os.remove(path)
    now[0] = 3.0
    assert not watch.changed()  # a missing file is not a change
