"""GET /login: send an authenticated client to the app, but honour Sign Out.

An installed web app (iOS Home Screen) relaunches at its last URL, so a
device that once landed on ``/login`` stayed on the form even when every
request it makes is authenticated (session cookie or trusted proxy header).
``/login`` now answers ``302 ./`` (the mount root) for an authenticated GET.

Right after an explicit Sign Out, though, a trusted-header install still
carries the proxy identity header, so reconciling it at ``/login`` would sign
the user straight back in. ``POST /api/auth/logout`` sets a short-lived signed
marker; while it is valid ``/login`` renders the form only, with no trusted
session bootstrap and no redirect.
"""

from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace
from urllib.parse import quote, urljoin

import pytest

import api.auth as auth
import api.profiles as profiles
import api.routes as routes


class _Handler:
    def __init__(self, *, headers=None, client_address=("127.0.0.1", 12345)):
        self.headers = dict(headers or {})
        self.client_address = client_address
        self.command = "GET"
        self.path = "/login"
        self.request = SimpleNamespace()
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        # Same codec as BaseHTTPRequestHandler.send_header(): a non-Latin-1
        # header value raises there, so it must raise here too.
        ("%s: %s\r\n" % (name, value)).encode("latin-1", "strict")
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def body_text(self):
        return self.wfile.getvalue().decode("utf-8")

    def header_values(self, name):
        return [value for key, value in self.sent_headers if key == name]


@pytest.fixture(autouse=True)
def isolated_auth_state(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "STATE_DIR", tmp_path)
    monkeypatch.setattr(auth, "_SESSIONS_FILE", tmp_path / ".sessions.json")
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: False)
    monkeypatch.setattr(auth, "are_passkeys_enabled", lambda: False)
    monkeypatch.setattr(auth, "is_oidc_auth_enabled", lambda: False)
    monkeypatch.setattr(routes, "load_settings", lambda: {"bot_name": "Hermes"})
    monkeypatch.setattr(routes, "_check_csrf", lambda _handler: True)
    monkeypatch.setattr(routes, "read_body", lambda _handler: {})
    for key in (
        "HERMES_WEBUI_TRUSTED_AUTH_HEADER",
        "HERMES_WEBUI_TRUSTED_GROUPS_HEADER",
        "HERMES_WEBUI_GROUP_PROFILE_MAP",
        "HERMES_WEBUI_TRUSTED_PROXY_CIDRS",
        "HERMES_WEBUI_TRUSTED_AUTH_LOGOUT_URL",
        "HERMES_WEBUI_COOKIE_NAME",
        "HERMES_WEBUI_SECURE",
    ):
        monkeypatch.delenv(key, raising=False)
    auth._sessions.clear()
    auth._TRUSTED_AUTH_WARNINGS_EMITTED.clear()
    profiles.clear_request_profile()
    yield
    auth._sessions.clear()
    auth._TRUSTED_AUTH_WARNINGS_EMITTED.clear()
    profiles.clear_request_profile()


def _trusted(monkeypatch, logout_url=None):
    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_AUTH_HEADER", "Remote-User")
    if logout_url:
        monkeypatch.setenv("HERMES_WEBUI_TRUSTED_AUTH_LOGOUT_URL", logout_url)


def _password(monkeypatch):
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: True)


def _get_login(handler, query=""):
    return routes.handle_get(handler, SimpleNamespace(path="/login", query=query))


def _logout(headers):
    handler = _Handler(headers=headers)
    handler.command = "POST"
    handler.path = "/api/auth/logout"
    assert auth.check_auth(handler, SimpleNamespace(path="/api/auth/logout", query="")) is True
    routes.handle_post(handler, SimpleNamespace(path="/api/auth/logout", query=""))
    assert handler.status == 200
    return handler


def _set_cookie(handler, name):
    for header in handler.header_values("Set-Cookie"):
        if header.startswith(name + "="):
            return header
    return None


def _marker_pair(logout_handler):
    header = _set_cookie(logout_handler, "hermes_session_signed_out")
    assert header, logout_handler.header_values("Set-Cookie")
    return header.split(";", 1)[0]


def _assert_form(handler):
    assert handler.status == 200
    assert handler.header_values("Location") == []
    assert handler.header_values("Cache-Control") == ["no-store"]
    assert "<form" in handler.body_text()


def _assert_redirect_to_mount_root(handler):
    assert handler.status == 302
    assert handler.header_values("Location") == ["./"]
    assert handler.header_values("Cache-Control") == ["no-store"]
    assert handler.header_values("Content-Length") == ["0"]
    assert handler.body_text() == ""


# ── unauthenticated / disabled: unchanged from before ──────────────────────


def test_unauthenticated_get_renders_the_form(monkeypatch):
    _password(monkeypatch)
    handler = _Handler()
    _get_login(handler, query="next=%2Fsession%2Fabc")
    _assert_form(handler)


def test_auth_disabled_renders_the_form():
    handler = _Handler()
    _get_login(handler)
    assert auth.is_auth_enabled() is False
    _assert_form(handler)


def test_untrusted_peer_header_renders_the_form(monkeypatch):
    _trusted(monkeypatch)
    handler = _Handler(headers={"Remote-User": "alice"}, client_address=("10.0.0.5", 1))
    _get_login(handler)
    _assert_form(handler)
    assert auth._sessions == {}


# ── authenticated GET /login → 302 ./ (mount root) ─────────────────────────


@pytest.mark.parametrize(
    ("page_url", "expected"),
    [
        ("https://host/login", "https://host/"),
        ("https://host/login?next=%2Fsession%2Fabc", "https://host/"),
        ("https://host/hermes/login", "https://host/hermes/"),
        # Behind a prefix-stripping proxy a server-generated `next` lacks the
        # mount; echoing it would leave the mount. `./` never does.
        ("https://host/hermes/login?next=%2Fsession%2Fabc", "https://host/hermes/"),
    ],
)
def test_cookie_authenticated_get_redirects_to_mount_root(monkeypatch, page_url, expected):
    _password(monkeypatch)
    cookie = auth.create_session()
    handler = _Handler(headers={"Cookie": f"hermes_session={cookie}"})
    query = page_url.partition("?")[2]

    assert _get_login(handler, query=query) is True
    _assert_redirect_to_mount_root(handler)
    assert urljoin(page_url, handler.header_values("Location")[0]) == expected


def test_trusted_header_get_redirects_and_carries_the_minted_session(monkeypatch):
    _trusted(monkeypatch)
    handler = _Handler(headers={"Remote-User": "alice"})

    assert _get_login(handler) is True
    _assert_redirect_to_mount_root(handler)
    # The session minted while reconciling the header must ride along, or the
    # redirect target would reconcile again from scratch.
    assert _set_cookie(handler, "hermes_session")
    assert handler.header_values("X-Content-Type-Options") == ["nosniff"]


@pytest.mark.parametrize(
    "raw_next",
    [
        "https://evil.example/",
        "//evil.example/",
        "/\\evil.example",
        "\\\\evil.example",
        "javascript:alert(1)",
        "/\r\nSet-Cookie: x=1",
        "/\x00/evil.example",
        "/.//evil.example",
        "/%2e//evil.example",
        "/你好",
        "/session/abc",
    ],
    ids=[
        "absolute-url",
        "protocol-relative",
        "slash-backslash",
        "double-backslash",
        "javascript-scheme",
        "crlf-header-injection",
        "nul-byte",
        "dot-segment-double-slash",
        "encoded-dot-segment",
        "non-latin1",
        "benign-path",
    ],
)
def test_next_never_reaches_the_location_header(monkeypatch, raw_next):
    _password(monkeypatch)
    cookie = auth.create_session()
    handler = _Handler(headers={"Cookie": f"hermes_session={cookie}"})

    assert _get_login(handler, query="next=" + quote(raw_next, safe="")) is True
    _assert_redirect_to_mount_root(handler)


def test_invalid_session_cookie_renders_the_form(monkeypatch):
    _password(monkeypatch)
    cookie = auth.create_session()
    auth.invalidate_session(cookie)
    handler = _Handler(headers={"Cookie": f"hermes_session={cookie}"})
    _get_login(handler)
    _assert_form(handler)


# ── explicit Sign Out → form only, no trusted bootstrap ────────────────────


def test_trusted_sign_out_then_login_renders_form_without_bootstrap(monkeypatch):
    """The fallback Sign Out path (no upstream logout URL) navigates to
    `login` while the proxy keeps sending the identity header. That GET must
    show the form, must not reconcile the header into a new session, and must
    not redirect, or Sign Out is undone at once."""
    _trusted(monkeypatch)
    cookie = auth.create_session(auth_type="trusted", username="alice")
    logout = _logout({"Cookie": f"hermes_session={cookie}", "Remote-User": "alice"})
    assert "trusted_logout_url" not in json.loads(logout.body_text())
    assert auth.verify_session(cookie) is False
    marker = _marker_pair(logout)

    calls = []
    real_ensure = auth.ensure_trusted_auth_session
    monkeypatch.setattr(
        auth,
        "ensure_trusted_auth_session",
        lambda h: calls.append(h) or real_ensure(h),
    )
    sessions_before = dict(auth._sessions)

    # Browser state after logout: session cookie cleared, marker present.
    handler = _Handler(headers={"Cookie": marker, "Remote-User": "alice"})
    _get_login(handler)

    _assert_form(handler)
    assert calls == []
    assert auth._sessions == sessions_before
    assert _set_cookie(handler, "hermes_session") is None
    # Reloading the page inside the marker window behaves the same.
    again = _Handler(headers={"Cookie": marker, "Remote-User": "alice"})
    _get_login(again)
    _assert_form(again)
    assert calls == []

    # Control: without the marker the same header IS reconciled and
    # redirected, so the marker is what keeps Sign Out in force.
    control = _Handler(headers={"Remote-User": "alice"})
    _get_login(control)
    _assert_redirect_to_mount_root(control)
    assert len(calls) == 1


def test_password_sign_out_then_login_renders_form(monkeypatch):
    _password(monkeypatch)
    cookie = auth.create_session()
    logout = _logout({"Cookie": f"hermes_session={cookie}"})
    marker = _marker_pair(logout)

    handler = _Handler(headers={"Cookie": marker})
    _get_login(handler)
    _assert_form(handler)


def test_sign_out_marker_cookie_attributes(monkeypatch):
    _password(monkeypatch)
    monkeypatch.setenv("HERMES_WEBUI_SECURE", "1")
    cookie = auth.create_session()
    header = _set_cookie(_logout({"Cookie": f"hermes_session={cookie}"}), "hermes_session_signed_out")
    assert header
    attrs = {part.strip().split("=", 1)[0].lower() for part in header.split(";")[1:]}
    assert {"httponly", "samesite", "path", "max-age", "secure"} <= attrs
    assert f"Max-Age={auth.SIGNED_OUT_MARKER_TTL}" in header
    assert "Path=/" in header and "SameSite=Lax" in header


def test_sign_out_marker_follows_the_configured_cookie_name(monkeypatch):
    _password(monkeypatch)
    monkeypatch.setenv("HERMES_WEBUI_COOKIE_NAME", "hermes_session_9000")
    cookie = auth.create_session()
    logout = _logout({"Cookie": f"hermes_session_9000={cookie}"})
    header = _set_cookie(logout, "hermes_session_9000_signed_out")
    assert header
    handler = _Handler(headers={"Cookie": header.split(";", 1)[0]})
    assert auth.has_signed_out_marker(handler) is True


# ── the marker can only suppress; it never authenticates or redirects ──────


def _marker_value(issued):
    issued = str(issued)
    return f"{issued}.{auth._signed_out_marker_sig(issued)}"


_INVALID_MARKERS = {
    "bare-flag": lambda now: "1",
    "garbage": lambda now: "garbage",
    "forged-signature": lambda now: f"{now}." + "0" * 64,
    "expired": lambda now: _marker_value(now - auth.SIGNED_OUT_MARKER_TTL - 5),
    "future-dated": lambda now: _marker_value(now + 3600),
    "non-ascii-digit": lambda now: "\u00b2." + "0" * 64,
}


@pytest.mark.parametrize("kind", sorted(_INVALID_MARKERS))
def test_invalid_marker_is_ignored(monkeypatch, kind):
    _trusted(monkeypatch)
    value = _INVALID_MARKERS[kind](int(time.time()))
    handler = _Handler(headers={"Cookie": f"hermes_session_signed_out={value}", "Remote-User": "alice"})
    assert auth.has_signed_out_marker(handler) is False
    _get_login(handler)
    _assert_redirect_to_mount_root(handler)


def test_marker_alone_never_authenticates(monkeypatch):
    _password(monkeypatch)
    marker = f"hermes_session_signed_out={_marker_value(int(time.time()))}"
    handler = _Handler(headers={"Cookie": marker})
    assert auth.has_signed_out_marker(handler) is True
    assert auth.check_auth(handler, SimpleNamespace(path="/", query="")) is False
    assert handler.status == 302
    assert handler.header_values("Location")[0].startswith("login?next=")


def test_marker_does_not_hide_the_form_for_unauthenticated_clients(monkeypatch):
    _password(monkeypatch)
    handler = _Handler(headers={"Cookie": f"hermes_session_signed_out={_marker_value(int(time.time()))}"})
    _get_login(handler)
    _assert_form(handler)


# ── configured upstream logout stays exactly as before ─────────────────────


def test_trusted_logout_url_is_still_returned(monkeypatch):
    _trusted(monkeypatch, logout_url="https://auth.example.com/logout")
    cookie = auth.create_session(auth_type="trusted", username="alice")
    logout = _logout({"Cookie": f"hermes_session={cookie}", "Remote-User": "alice"})

    assert json.loads(logout.body_text()) == {
        "ok": True,
        "trusted_logout_url": "https://auth.example.com/logout",
    }
    assert logout.header_values("Cache-Control") == ["no-store"]
    cleared = _set_cookie(logout, "hermes_session")
    assert cleared and "Max-Age=0" in cleared
    assert auth.verify_session(cookie) is False


# ── the login page's own status fetch must not undo Sign Out ───────────────


def _get_status(monkeypatch, headers):
    # login.js fetches api/auth/status (credentials included) whenever it
    # renders the passkey button, i.e. on every password or passkey install.
    monkeypatch.setattr(auth, "get_password_hash", lambda: "configured")
    monkeypatch.setattr(auth, "_passkey_feature_flag_enabled", lambda: False)
    handler = _Handler(headers=headers)
    handler.path = "/api/auth/status"
    routes.handle_get(handler, SimpleNamespace(path="/api/auth/status", query=""))
    assert handler.status == 200
    return handler, json.loads(handler.body_text())


def test_hybrid_sign_out_then_status_fetch_does_not_mint_a_session(monkeypatch):
    """Password plus trusted header: after Sign Out the login page fetches
    api/auth/status with the proxy header still present. That fetch must not
    reconcile the header into a new session."""
    _trusted(monkeypatch)
    _password(monkeypatch)
    cookie = auth.create_session(auth_type="trusted", username="alice")
    marker = _marker_pair(_logout({"Cookie": f"hermes_session={cookie}", "Remote-User": "alice"}))

    calls = []
    real_ensure = auth.ensure_trusted_auth_session
    monkeypatch.setattr(
        auth,
        "ensure_trusted_auth_session",
        lambda h: calls.append(h) or real_ensure(h),
    )
    sessions_before = dict(auth._sessions)

    handler, payload = _get_status(monkeypatch, {"Cookie": marker, "Remote-User": "alice"})
    assert payload["logged_in"] is False
    assert "user" not in payload
    assert _set_cookie(handler, "hermes_session") is None
    assert calls == []
    assert auth._sessions == sessions_before

    # Control: without the marker the same fetch IS reconciled into a session.
    control, control_payload = _get_status(monkeypatch, {"Remote-User": "alice"})
    assert control_payload["logged_in"] is True
    assert _set_cookie(control, "hermes_session")
    assert len(calls) == 1


def test_status_with_marker_still_reports_an_existing_password_session(monkeypatch):
    _password(monkeypatch)
    marker = f"hermes_session_signed_out={_marker_value(int(time.time()))}"
    cookie = auth.create_session()
    headers = {"Cookie": f"{marker}; hermes_session={cookie}"}

    handler, payload = _get_status(monkeypatch, headers)
    assert payload["logged_in"] is True
    assert _set_cookie(handler, "hermes_session") is None

    # /login itself keeps showing the form while the marker is valid.
    login = _Handler(headers=headers)
    _get_login(login)
    _assert_form(login)


def test_status_with_marker_ignores_another_users_trusted_session_without_touching_it(monkeypatch):
    # The header names a different user, so the session doesn't match. A matching trusted session is
    # reported even with the marker; that case lives in tests/test_9509_status_existing_trusted_session.py.
    _trusted(monkeypatch)
    _password(monkeypatch)
    marker = f"hermes_session_signed_out={_marker_value(int(time.time()))}"
    cookie = auth.create_session(auth_type="trusted", username="alice")
    sessions_before = dict(auth._sessions)

    handler, payload = _get_status(
        monkeypatch, {"Cookie": f"{marker}; hermes_session={cookie}", "Remote-User": "bob"}
    )
    assert payload["logged_in"] is False
    assert _set_cookie(handler, "hermes_session") is None
    assert auth._sessions == sessions_before
    assert auth.verify_session(cookie) is True


# ── signing in ends the signed-out window ──────────────────────────────────


def _post_login(monkeypatch, headers):
    monkeypatch.setattr(routes, "read_body", lambda _handler: {"password": "pw"})
    monkeypatch.setattr(auth, "verify_password", lambda password: password == "pw")
    handler = _Handler(headers=headers)
    handler.command = "POST"
    handler.path = "/api/auth/login"
    assert routes.handle_post(handler, SimpleNamespace(path="/api/auth/login", query="")) is True
    assert handler.status == 200
    return handler


def test_password_sign_in_clears_the_marker(monkeypatch):
    _password(monkeypatch)
    marker = _marker_pair(_logout({"Cookie": f"hermes_session={auth.create_session()}"}))

    login = _post_login(monkeypatch, {"Cookie": marker})
    session_header = _set_cookie(login, "hermes_session")
    cleared = _set_cookie(login, "hermes_session_signed_out")
    assert session_header and "Max-Age=0" not in session_header
    assert cleared and "Max-Age=0" in cleared and "Path=/" in cleared

    # The browser now holds the new session and no marker: /login redirects.
    new_cookie = session_header.split(";", 1)[0]
    after = _Handler(headers={"Cookie": new_cookie})
    _get_login(after)
    _assert_redirect_to_mount_root(after)


def test_sign_in_without_a_marker_sends_no_marker_cookie(monkeypatch):
    _password(monkeypatch)
    login = _post_login(monkeypatch, {})
    assert _set_cookie(login, "hermes_session")
    assert _set_cookie(login, "hermes_session_signed_out") is None
