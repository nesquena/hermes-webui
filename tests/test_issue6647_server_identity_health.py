"""Behavioral contract tests for #6647 server identity and `/health` boundaries.

The first version of this PR exposed a `server` identity block (url, name,
version, gateway_running) on the unauthenticated `/health` payload. Review of
PR #6684 (2026-12-19) required:

  * unauthenticated `/health` stays free of version and gateway process-state;
  * no unvalidated `Host` header is echoed as canonical identity;
  * gateway status, where exposed, comes from `build_agent_health_payload()`
    rather than the local-only PID probe;
  * the contract is verified by driving the real HTTP handlers instead of
    grepping source substrings.

The retained identity field lives on the authenticated `/api/settings`
response: `server.name` is the server-side hostname and `server.url` is only
present when the request origin matches an operator-allowlisted public origin
(`HERMES_WEBUI_ALLOWED_ORIGINS`).
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest


class _FakeHandler:
    def __init__(self, headers=None):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.wfile = self
        self.rfile = io.BytesIO(b"")
        self.headers = dict(headers or {})
        self.client_address = ("127.0.0.1", 12345)
        self.command = "GET"
        self.server = None
        self.request = None
        self.path = "/"

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def body_text(self):
        return bytes(self.body).decode("utf-8")

    def json_body(self):
        return json.loads(self.body_text())


@pytest.fixture
def isolated_state(tmp_path, monkeypatch):
    """Isolate the settings store and drop ambient auth/proxy env vars."""
    import api.config as cfg
    from api.auth import _invalidate_password_hash_cache

    monkeypatch.setattr(cfg, "SETTINGS_FILE", tmp_path / "settings.json")
    for var in (
        "HERMES_WEBUI_PASSWORD",
        "HERMES_WEBUI_ALLOWED_ORIGINS",
        "HERMES_WEBUI_TRUST_FORWARDED_PROTO",
        "HERMES_WEBUI_TRUST_FORWARDED_HOST",
        "HERMES_WEBUI_GATEWAY_BASE_URL",
        "GATEWAY_HEALTH_URL",
        "HERMES_GATEWAY_HEALTH_URL",
        "HERMES_API_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    _invalidate_password_hash_cache()
    yield
    _invalidate_password_hash_cache()


def test_health_handler_omits_version_and_gateway_state(monkeypatch):
    """Unauthenticated /health must not leak version or gateway process-state.

    Also proves the handler never consults the local-only gateway PID probe.
    """
    from api import agent_health, routes, updates

    pid_calls = []

    def _spy_pid(*args, **kwargs):
        pid_calls.append(1)
        return 4242

    monkeypatch.setattr(agent_health, "get_active_profile_gateway_running_pid", _spy_pid)
    monkeypatch.setattr(updates, "WEBUI_VERSION", "sentinel-version-6f3a")

    handler = _FakeHandler(headers={"Host": "127.0.0.1:8787"})
    routes._handle_health(handler, SimpleNamespace(path="/health", query=""))

    payload = handler.json_body()
    assert handler.status == 200
    assert payload["status"] == "ok"
    assert "server" not in payload
    assert "gateway_running" not in payload
    assert "sentinel-version-6f3a" not in handler.body_text()
    assert pid_calls == [], (
        "unauthenticated /health must not consult the local gateway PID probe"
    )


def test_health_handler_never_reflects_host_header(monkeypatch):
    """A caller-supplied Host / forwarding header must not become identity."""
    from api import routes

    handler = _FakeHandler(headers={
        "Host": "attacker.invalid:9999",
        "X-Forwarded-Host": "evil.example",
        "X-Forwarded-Proto": "https",
    })
    routes._handle_health(handler, SimpleNamespace(path="/health", query=""))

    body = handler.body_text()
    assert handler.status == 200
    assert "attacker.invalid" not in body
    assert "evil.example" not in body
    assert "server" not in handler.json_body()


def test_health_is_public_but_settings_requires_auth(isolated_state, monkeypatch):
    """Auth boundary: /health stays reachable, the identity field is behind auth."""
    from api import auth

    monkeypatch.setenv("HERMES_WEBUI_PASSWORD", "behavior-test-password")
    auth._invalidate_password_hash_cache()

    health_handler = _FakeHandler(headers={"Host": "127.0.0.1:8787"})
    assert auth.check_auth(
        health_handler, SimpleNamespace(path="/health", query="")
    ) is True
    assert health_handler.status is None

    settings_handler = _FakeHandler(headers={"Host": "127.0.0.1:8787"})
    assert auth.check_auth(
        settings_handler, SimpleNamespace(path="/api/settings", query="")
    ) is False
    assert settings_handler.status == 401


def test_authenticated_settings_expose_server_name_not_host(isolated_state, monkeypatch):
    """Authenticated settings carry the server-side name, never the Host header."""
    from api import routes

    monkeypatch.setattr(routes._socket, "gethostname", lambda: "hermes-box-01")

    handler = _FakeHandler(headers={
        "Host": "attacker.invalid:9999",
        "X-Forwarded-Host": "evil.example",
    })
    routes.handle_get(handler, SimpleNamespace(path="/api/settings", query=""))

    payload = handler.json_body()
    assert handler.status == 200
    assert payload.get("server") == {"name": "hermes-box-01"}
    assert "attacker.invalid" not in handler.body_text()
    assert "evil.example" not in handler.body_text()


def test_authenticated_settings_url_only_for_allowlisted_origin(isolated_state, monkeypatch):
    """`server.url` appears only when the request origin matches the allowlist."""
    from api import routes

    monkeypatch.setattr(routes._socket, "gethostname", lambda: "hermes-box-01")
    monkeypatch.setenv("HERMES_WEBUI_ALLOWED_ORIGINS", "https://public.example:8443")
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")

    ok_handler = _FakeHandler(headers={
        "Host": "public.example:8443",
        "X-Forwarded-Proto": "https",
    })
    routes.handle_get(ok_handler, SimpleNamespace(path="/api/settings", query=""))
    assert ok_handler.json_body().get("server", {}).get("url") == "https://public.example:8443"

    bad_handler = _FakeHandler(headers={
        "Host": "attacker.invalid:9999",
        "X-Forwarded-Proto": "https",
    })
    routes.handle_get(bad_handler, SimpleNamespace(path="/api/settings", query=""))
    assert "url" not in bad_handler.json_body().get("server", {})
    assert "attacker.invalid" not in bad_handler.body_text()


def test_agent_health_gateway_status_comes_from_builder_not_local_pid(isolated_state, monkeypatch):
    """Remote-gateway setup: gateway state comes from build_agent_health_payload()."""
    from api import agent_health, routes

    pid_calls = []
    monkeypatch.setattr(
        agent_health,
        "get_active_profile_gateway_running_pid",
        lambda *args, **kwargs: pid_calls.append(1) or 4242,
    )
    monkeypatch.setattr(
        agent_health,
        "_remote_gateway_base_url",
        lambda: "http://remote-gateway.example:8642",
    )
    monkeypatch.setattr(
        agent_health,
        "_probe_remote_gateway",
        lambda base_url, **kwargs: {
            "alive": True,
            "checked_at": 1.0,
            "details": {
                "state": "alive",
                "reason": "remote_gateway",
                "endpoint": base_url,
            },
        },
    )

    handler = _FakeHandler(headers={"Host": "127.0.0.1:8787"})
    routes.handle_get(handler, SimpleNamespace(path="/api/health/agent", query=""))

    payload = handler.json_body()
    assert handler.status == 200
    assert payload["alive"] is True
    assert payload["details"]["reason"] == "remote_gateway"
    assert pid_calls == [], (
        "remote gateway status must come from build_agent_health_payload(), "
        "not the local PID probe"
    )
