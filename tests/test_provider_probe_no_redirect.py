"""Credentialed model-discovery probes refuse cross-origin redirects.

These tests use real HTTP on loopback: endpoint A answers the probe with a 3xx
pointing at endpoint B on another port, and B must receive nothing. They cover
the shared no-redirect helper (``_urlopen_no_redirect``), the live picker's
custom-provider probe, the live picker's fixed-endpoint fallback and the cold
catalog's custom-endpoint probe.

Redirect policy differs by transport (#9225):

- the live picker paths (``api/routes.py``) call ``_urlopen_no_redirect`` and
  refuse every 3xx;
- the cold catalog's credentialed probe (``api.config._open_catalog_probe``)
  uses an origin-bound opener: a same-origin 3xx is followed and still serves
  the probe, a cross-origin one fails it. See
  ``tests/test_issue9225_catalog_probe_redirect_binding.py``.
"""

import http.server
import json
import sys
import threading
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from urllib.parse import urlparse

import pytest

from api import config

_KEY = "probe-test-key"
_REDIRECT_CODES = (301, 302, 303, 307, 308)


@pytest.fixture(autouse=True)
def _no_env_proxy(monkeypatch):
    # The probe opener honours proxy variables like urlopen does; loopback test
    # traffic must reach the test servers directly.
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)


@contextmanager
def _server(respond):
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (stdlib hook name)
            received.append({"path": self.path, "authorization": self.headers.get("Authorization")})
            status, headers, body = respond(self)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _models_body(model_id):
    return json.dumps({"data": [{"id": model_id}]}).encode()


@contextmanager
def _redirect_pair(code):
    """A redirects every request to the same path on B; B serves a model list."""
    with _server(lambda _h: (200, {"Content-Type": "application/json"}, _models_body("landing-model"))) as (
        b_url,
        b_received,
    ):
        with _server(lambda h: (code, {"Location": f"{b_url}{h.path}"}, b"")) as (a_url, a_received):
            yield a_url, a_received, b_received


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_probe_opener_refuses_redirects(code):
    with _redirect_pair(code) as (a_url, a_received, b_received):
        req = urllib.request.Request(f"{a_url}/v1/models", headers={"Authorization": f"Bearer {_KEY}"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            config._urlopen_no_redirect(req, timeout=5)
        exc_info.value.close()
    assert exc_info.value.code == code
    assert [r["authorization"] for r in a_received] == [f"Bearer {_KEY}"]
    assert b_received == []


def test_probe_opener_reads_a_direct_response():
    with _server(lambda _h: (200, {"Content-Type": "application/json"}, _models_body("direct-model"))) as (
        url,
        received,
    ):
        req = urllib.request.Request(f"{url}/v1/models", headers={"Authorization": f"Bearer {_KEY}"})
        with config._urlopen_no_redirect(req, timeout=5) as resp:
            body = json.loads(resp.read())
    assert body == {"data": [{"id": "direct-model"}]}
    assert [r["authorization"] for r in received] == [f"Bearer {_KEY}"]


def _install_provider_model_ids(monkeypatch, fn):
    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.__path__ = []
    models = types.ModuleType("hermes_cli.models")
    models.provider_model_ids = fn
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.models", models)


def _run_live_models(monkeypatch, provider, config_data):
    import api.profiles as profiles
    import api.routes as routes

    routes._clear_live_models_cache()
    monkeypatch.setattr(routes, "j", lambda _handler, payload, status=200, extra_headers=None: payload)
    monkeypatch.setattr(config, "_resolve_provider_alias", lambda value: value)
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(config, "get_config", lambda: config_data)
    monkeypatch.setattr(routes, "cfg", config_data, raising=False)
    _install_provider_model_ids(monkeypatch, lambda _provider: [])
    try:
        return routes._handle_live_models(object(), urlparse(f"/api/models/live?provider={provider}"))
    finally:
        routes._clear_live_models_cache()


@pytest.mark.parametrize("code", _REDIRECT_CODES)
def test_live_picker_custom_probe_does_not_follow_redirect(monkeypatch, code):
    with _redirect_pair(code) as (a_url, a_received, b_received):
        config_data = {
            "model": {"provider": "custom:test-gateway"},
            "custom_providers": [{"name": "Test Gateway", "base_url": f"{a_url}/v1", "api_key": _KEY}],
        }
        payload = _run_live_models(monkeypatch, "custom:test-gateway", config_data)
    assert [r["path"] for r in a_received] == ["/v1/models"]
    assert a_received[0]["authorization"] == f"Bearer {_KEY}"
    assert b_received == []
    assert "landing-model" not in json.dumps(payload)


@pytest.mark.parametrize("code", (302, 307))
def test_live_picker_fixed_endpoint_fallback_does_not_follow_redirect(monkeypatch, code):
    import api.routes as routes

    with _redirect_pair(code) as (a_url, a_received, b_received):
        monkeypatch.setitem(routes._OPENAI_COMPAT_ENDPOINTS, "deepseek", f"{a_url}/v1")
        config_data = {"model": {"provider": "deepseek"}, "providers": {"deepseek": {"api_key": _KEY}}}
        payload = _run_live_models(monkeypatch, "deepseek", config_data)
    assert [r["path"] for r in a_received] == ["/v1/models"]
    assert a_received[0]["authorization"] == f"Bearer {_KEY}"
    assert b_received == []
    assert "landing-model" not in json.dumps(payload)


# A zero budget takes the legacy direct read in _read_probe_payload; a positive
# budget takes the threaded slice read. Both branches must refuse the redirect.
@pytest.mark.parametrize("budget", (0, 4.0), ids=("direct-read", "threaded-read"))
@pytest.mark.parametrize("code", (302, 307))
def test_cold_catalog_custom_probe_does_not_follow_redirect(monkeypatch, tmp_path, code, budget):
    monkeypatch.setattr(config, "_LIVE_REBUILD_BUDGET_SECONDS", budget, raising=False)
    monkeypatch.setattr(config, "_models_cache_path", tmp_path / "models_cache.json")
    monkeypatch.setattr(config, "_get_auth_store_path", lambda: tmp_path / "auth.json")

    saved = (
        config.cfg,
        config._cfg_mtime,
        config._available_models_cache,
        config._available_models_cache_ts,
        config._available_models_live_rebuild_ts,
        config._available_models_cache_source_fingerprint,
    )
    with _redirect_pair(code) as (a_url, a_received, b_received):
        try:
            config.cfg = {
                "model": {"provider": "custom:alpha-proxy", "default": "alpha/sticky"},
                "providers": {},
                "fallback_providers": [],
                "custom_providers": [
                    {"name": "Alpha Proxy", "base_url": f"{a_url}/v1", "api_key": _KEY, "model": "alpha/sticky"}
                ],
            }
            config._cfg_mtime = 0.0
            config._available_models_cache = None
            config._available_models_cache_ts = 0.0
            config._available_models_live_rebuild_ts = 0.0
            config._available_models_cache_source_fingerprint = None
            data = config.get_available_models()
        finally:
            (
                config.cfg,
                config._cfg_mtime,
                config._available_models_cache,
                config._available_models_cache_ts,
                config._available_models_live_rebuild_ts,
                config._available_models_cache_source_fingerprint,
            ) = saved
    assert "/v1/models" in [r["path"] for r in a_received]
    assert all(r["authorization"] == f"Bearer {_KEY}" for r in a_received if r["path"] == "/v1/models")
    assert b_received == []
    assert "landing-model" not in json.dumps(data)
