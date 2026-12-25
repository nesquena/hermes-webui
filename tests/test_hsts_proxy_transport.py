"""Ambiguous proxy transport must not enable HSTS or shared secure context."""
import http.client
import http.cookies
import io
from types import SimpleNamespace

import pytest

from api.auth import hsts_header_value


def _handler(values, *, tls=False):
    raw = "Host: example.test\r\n" + "".join(f"X-Forwarded-Proto: {v}\r\n" for v in values) + "\r\n"
    headers = http.client.parse_headers(io.BytesIO(raw.encode("ascii")))
    request = SimpleNamespace(getpeercert=lambda: {}) if tls else object()
    return SimpleNamespace(headers=headers, request=request)


@pytest.mark.parametrize("values", [("https", "http"), ("http", "https"), ("https", "https"), ("http", "http")])
def test_hsts_rejects_duplicate_forwarded_proto(monkeypatch, values):
    monkeypatch.setenv("HERMES_WEBUI_HSTS_MAX_AGE", "600")
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    assert hsts_header_value(_handler(values)) is None


@pytest.mark.parametrize("values, expected", [((), None), (("",), None), (("http",), None), (("https,http",), None), (("https,https",), None), (("https",), "max-age=600"), ((" HTTPS ",), "max-age=600")])
def test_single_forwarded_proto_contract(monkeypatch, values, expected):
    monkeypatch.setenv("HERMES_WEBUI_HSTS_MAX_AGE", "600")
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    assert hsts_header_value(_handler(values)) == expected


@pytest.mark.parametrize("values", [("https", "http"), ("https", "https"), ("http",), ()])
def test_direct_tls_precedes_forwarded_metadata(monkeypatch, values):
    monkeypatch.setenv("HERMES_WEBUI_HSTS_MAX_AGE", "0")
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    assert hsts_header_value(_handler(values, tls=True)) == "max-age=0"


@pytest.mark.parametrize("values, secure", [(("https",), True), (("https", "http"), False), (("http", "https"), False), (("https", "https"), False)])
def test_cookie_and_oidc_actual_transport_consumers(monkeypatch, values, secure):
    from api.auth import _auth_cookie_header
    from api.auth_oidc import _resolve_redirect_uri
    from api.routes import _request_base_url

    monkeypatch.delenv("HERMES_WEBUI_SECURE", raising=False)
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    handler = _handler(values)
    cookie = http.cookies.SimpleCookie()
    cookie.load(_auth_cookie_header("fixture-token", handler))
    assert bool(next(iter(cookie.values()))["secure"]) == secure
    expected_scheme = "https" if secure else "http"
    assert _resolve_redirect_uri({}, _request_base_url(handler)) == f"{expected_scheme}://example.test/api/auth/oidc/callback"


@pytest.mark.parametrize("override, secure", [("1", True), ("0", False)])
def test_explicit_cookie_override_unchanged(monkeypatch, override, secure):
    from api.auth import _is_secure_context

    monkeypatch.setenv("HERMES_WEBUI_SECURE", override)
    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    monkeypatch.setenv("HERMES_WEBUI_HSTS_MAX_AGE", "600")
    handler = _handler(("https", "http"))
    assert _is_secure_context(handler) is secure
    assert hsts_header_value(handler) is None


def test_passkey_shared_secure_context_fallback(monkeypatch):
    from api.passkeys import rp_context

    monkeypatch.delenv("HERMES_WEBUI_SECURE", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_PASSKEY_ORIGIN", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_PASSKEY_RP_ID", raising=False)
    assert rp_context(_handler((), tls=True))[1] == "https://example.test"
    assert rp_context(_handler(()))[1] == "http://example.test"
