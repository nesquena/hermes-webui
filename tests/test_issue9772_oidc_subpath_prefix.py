"""#9772: OIDC login must keep the reverse-proxy subpath prefix.

Behind a subpath mount (e.g. ``https://host/hermes/``) the proxy strips the
prefix before forwarding, so the WebUI only sees the bare path. The OIDC flow
used to emit root-relative URLs (``redirect_uri``, the login-page SSO link and
the post-login ``Location``), which dropped the mount. The prefix now comes
from ``X-Forwarded-Prefix`` when the socket peer is a trusted proxy (loopback
or ``HERMES_WEBUI_TRUSTED_PROXY_CIDRS``).
"""

import io
from types import SimpleNamespace

import pytest


class FakeHeaders(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class RouteFakeHandler:
    def __init__(self, headers=None, client_address=("127.0.0.1", 12345)):
        self.headers = FakeHeaders(headers or {"Host": "localhost:8787"})
        self.client_address = client_address
        self.request = SimpleNamespace()
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent_headers.append((key, value))

    def end_headers(self):
        pass

    def header_values(self, name):
        needle = name.lower()
        return [value for key, value in self.sent_headers if key.lower() == needle]


@pytest.fixture(autouse=True)
def _clean_proxy_env(monkeypatch):
    for name in (
        "HERMES_WEBUI_TRUSTED_PROXY_CIDRS",
        "HERMES_WEBUI_TRUST_FORWARDED_PROTO",
        "HERMES_WEBUI_TRUST_FORWARDED_FOR",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/hermes", "/hermes"),
        ("/hermes/", "/hermes"),
        ("hermes", "/hermes"),
        ("/a/b", "/a/b"),
        ("/", ""),
        ("", ""),
        ("/has space", ""),
        ('/quo"te', ""),
        ("//evil.example", ""),
        ("/a//b", ""),
        ("/a/../b", ""),
        ("/a/.", ""),
        ("/a%2f..%2fb", ""),
    ],
)
def test_request_path_prefix_normalizes_trusted_header(raw, expected):
    import api.routes as routes

    handler = RouteFakeHandler({"Host": "hermes.example", "X-Forwarded-Prefix": raw})
    assert routes._request_path_prefix(handler) == expected


def test_request_path_prefix_ignored_from_untrusted_peer():
    import api.routes as routes

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"},
        client_address=("203.0.113.10", 12345),
    )
    assert routes._request_path_prefix(handler) == ""


def test_request_path_prefix_honored_from_allowlisted_proxy(monkeypatch):
    import api.routes as routes

    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_PROXY_CIDRS", "203.0.113.10")
    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"},
        client_address=("203.0.113.10", 12345),
    )
    assert routes._request_path_prefix(handler) == "/hermes"


def test_request_base_url_includes_prefix_and_honors_forwarded_proto(monkeypatch):
    import api.routes as routes

    monkeypatch.setenv("HERMES_WEBUI_TRUST_FORWARDED_PROTO", "1")
    handler = RouteFakeHandler(
        {
            "Host": "hermes.example",
            "X-Forwarded-Prefix": "/hermes",
            "X-Forwarded-Proto": "https",
        }
    )
    assert routes._request_base_url(handler) == "https://hermes.example/hermes"


def test_oidc_start_uses_prefixed_request_base_url(monkeypatch):
    import api.routes as routes

    captured = {}

    def fake_build_authorization_redirect(request_base_url, next_path):
        captured["request_base_url"] = request_base_url
        captured["next_path"] = next_path
        return "https://idp.example/authorize?redirect_uri=x&state=s&nonce=n"

    monkeypatch.setattr(
        "api.auth_oidc.build_authorization_redirect",
        fake_build_authorization_redirect,
    )

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"}
    )
    routes.handle_get(
        handler,
        SimpleNamespace(path="/api/auth/oidc/start", query="next=%2Fsession%2Fabc"),
    )

    assert handler.status == 302
    assert captured["request_base_url"] == "http://hermes.example/hermes"
    assert captured["next_path"] == "/session/abc"


def test_oidc_login_html_uses_relative_start_href(monkeypatch):
    import api.routes as routes

    monkeypatch.setattr("api.auth_oidc.is_oidc_enabled", lambda: True)

    html = routes._oidc_login_html(SimpleNamespace(query="next=%2Fworkspace%2Fdemo"))
    assert 'href="api/auth/oidc/start?next=/workspace/demo"' in html


def test_prefixed_login_redirect_keeps_mount_root():
    import api.routes as routes

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"}
    )
    assert routes._prefixed_login_redirect(handler, "/") == "/hermes/"


def test_prefixed_login_redirect_rejects_hostile_prefix():
    import api.routes as routes

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "//evil.example"}
    )
    assert routes._prefixed_login_redirect(handler, "/chat/abc") == "/chat/abc"


def test_oidc_callback_redirect_keeps_subpath_prefix(monkeypatch):
    import api.auth as auth
    import api.routes as routes

    monkeypatch.setattr(
        "api.auth_oidc.complete_authorization_code_flow",
        lambda _base, _state, _code: {"next_path": "/chat/123"},
    )
    monkeypatch.setattr(auth, "create_session", lambda: "session-token.signature")

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"}
    )
    routes.handle_get(
        handler,
        SimpleNamespace(path="/api/auth/oidc/callback", query="state=s&code=c"),
    )

    assert handler.status == 302
    assert handler.header_values("Location") == ["/hermes/chat/123"]


def test_oidc_callback_redirect_does_not_double_prefix(monkeypatch):
    import api.auth as auth
    import api.routes as routes

    monkeypatch.setattr(
        "api.auth_oidc.complete_authorization_code_flow",
        lambda _base, _state, _code: {"next_path": "/hermes/chat/123"},
    )
    monkeypatch.setattr(auth, "create_session", lambda: "session-token.signature")

    handler = RouteFakeHandler(
        {"Host": "hermes.example", "X-Forwarded-Prefix": "/hermes"}
    )
    routes.handle_get(
        handler,
        SimpleNamespace(path="/api/auth/oidc/callback", query="state=s&code=c"),
    )

    assert handler.status == 302
    assert handler.header_values("Location") == ["/hermes/chat/123"]


def test_oidc_callback_redirect_unchanged_without_prefix(monkeypatch):
    import api.auth as auth
    import api.routes as routes

    monkeypatch.setattr(
        "api.auth_oidc.complete_authorization_code_flow",
        lambda _base, _state, _code: {"next_path": "/chat/123"},
    )
    monkeypatch.setattr(auth, "create_session", lambda: "session-token.signature")

    handler = RouteFakeHandler()
    routes.handle_get(
        handler,
        SimpleNamespace(path="/api/auth/oidc/callback", query="state=s&code=c"),
    )

    assert handler.status == 302
    assert handler.header_values("Location") == ["/chat/123"]
