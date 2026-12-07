"""GET /api/auth/status during the signed-out window reports an existing
trusted-header session truthfully, without minting one.

Sign Out sets a short-lived signed marker so ``/login`` keeps showing the form
instead of reconciling the trusted proxy header back into a session. Opening
an app page during that window still signs the user back in through the
header (any app request reconciles it), and that does not clear the marker.

The status endpoint used to ignore every trusted session while the marker was
valid, so it answered ``logged_in: false`` for a session the very next app
request accepts. It now reports an existing trusted session when it still
matches the identity the trusted proxy asserts for this request, the same
check the app applies, and it still never mints, replaces or invalidates a
session, never sets a cookie and never touches the marker. Clearing the marker
on reconciliation instead would let a second open tab's polling undo Sign Out
in the first tab, so the marker stays.
"""

from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest

import api.auth as auth
import api.profiles as profiles
import api.routes as routes
from api.helpers import flush_pending_auth_cookies

MARKER = "hermes_session_signed_out"
SESSION = "hermes_session"


class _Handler:
    def __init__(self, *, headers=None, client_address=("127.0.0.1", 12345)):
        self.headers = dict(headers or {})
        self.client_address = client_address
        self.command = "GET"
        self.path = "/"
        self.request = SimpleNamespace()
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.sent_headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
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
    monkeypatch.setattr(auth, "get_password_hash", lambda: None)
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: False)
    monkeypatch.setattr(auth, "are_passkeys_enabled", lambda: False)
    monkeypatch.setattr(auth, "is_oidc_auth_enabled", lambda: False)
    monkeypatch.setattr(auth, "_passkey_feature_flag_enabled", lambda: False)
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


def _trusted(monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_AUTH_HEADER", "Remote-User")


def _password(monkeypatch):
    monkeypatch.setattr(auth, "get_password_hash", lambda: "configured")
    monkeypatch.setattr(auth, "is_password_auth_enabled", lambda: True)
    monkeypatch.setattr(auth, "verify_password", lambda password: password == "pw")


def _mode(monkeypatch, mode):
    if mode in ("trusted", "hybrid"):
        _trusted(monkeypatch)
    if mode in ("password", "hybrid"):
        _password(monkeypatch)


# ── a tiny browser: one cookie jar shared by every tab ──────────────────────


def _headers(jar, user="alice"):
    headers = {}
    if jar:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
    if user:
        headers["Remote-User"] = user
    return headers


def _set_cookies(handler):
    return handler.header_values("Set-Cookie")


def _set_cookie_names(handler):
    return sorted(h.split("=", 1)[0] for h in _set_cookies(handler))


def _apply(jar, handler):
    for header in _set_cookies(handler):
        name, _, value = header.split(";", 1)[0].partition("=")
        if value == "" or "Max-Age=0" in header:
            jar.pop(name, None)
        else:
            jar[name] = value


def _app_request(jar, user="alice", path="/api/sessions"):
    """Any authenticated app request (GET /, a tab polling /api/sessions):
    check_auth() reconciles the trusted header and the response flushes the
    queued cookies, exactly as server.py does."""
    handler = _Handler(headers=_headers(jar, user))
    handler.path = path
    assert auth.check_auth(handler, SimpleNamespace(path=path, query="")) is True
    flush_pending_auth_cookies(handler)
    _apply(jar, handler)
    return handler


def _post_login(monkeypatch, jar, user="alice"):
    monkeypatch.setattr(routes, "read_body", lambda _handler: {"password": "pw"})
    handler = _Handler(headers=_headers(jar, user))
    handler.command = "POST"
    handler.path = "/api/auth/login"
    assert routes.handle_post(handler, SimpleNamespace(path="/api/auth/login", query="")) is True
    monkeypatch.setattr(routes, "read_body", lambda _handler: {})
    assert handler.status == 200
    _apply(jar, handler)
    return handler


def _logout(jar, user="alice"):
    handler = _Handler(headers=_headers(jar, user))
    handler.command = "POST"
    handler.path = "/api/auth/logout"
    assert auth.check_auth(handler, SimpleNamespace(path="/api/auth/logout", query="")) is True
    routes.handle_post(handler, SimpleNamespace(path="/api/auth/logout", query=""))
    assert handler.status == 200
    _apply(jar, handler)
    return handler


def _status(jar=None, user="alice", headers=None, client_address=("127.0.0.1", 12345)):
    handler = _Handler(headers=headers if headers is not None else _headers(jar, user), client_address=client_address)
    handler.path = "/api/auth/status"
    routes.handle_get(handler, SimpleNamespace(path="/api/auth/status", query=""))
    assert handler.status == 200
    return handler, json.loads(handler.body_text())


def _login_page(jar, user="alice"):
    handler = _Handler(headers=_headers(jar, user))
    handler.path = "/login"
    routes.handle_get(handler, SimpleNamespace(path="/login", query=""))
    return handler


def _assert_form(handler):
    assert handler.status == 200, (handler.status, handler.header_values("Location"))
    assert handler.header_values("Location") == []
    assert _set_cookies(handler) == []
    assert "<form" in handler.body_text()


def _marker_value(issued):
    issued = str(issued)
    return f"{issued}.{auth._signed_out_marker_sig(issued)}"


def _fresh_marker():
    return _marker_value(int(time.time()))


def _sign_in(monkeypatch, mode, jar):
    if mode == "hybrid":
        _post_login(monkeypatch, jar)
    else:
        _app_request(jar, path="/")
    assert SESSION in jar


@pytest.fixture
def no_minting(monkeypatch):
    """Arm after setup: the status route must never create, replace or
    invalidate a session or queue a cookie while the marker is valid."""

    def arm():
        def boom(name):
            def _fail(*_a, **_k):
                raise AssertionError(f"status called {name} during the signed-out window")

            return _fail

        for name in ("create_session", "invalidate_session", "_queue_pending_cookie", "set_auth_cookie"):
            monkeypatch.setattr(auth, name, boom(name))

    return arm


def _assert_trusted_alice(payload, bound_profile=None):
    assert payload["logged_in"] is True
    assert payload["user"] == "alice"
    assert payload["auth_type"] == "trusted"
    assert payload["bound_profile"] == bound_profile
    assert payload["trusted_auth_enabled"] is True


def _assert_signed_out(payload):
    assert payload["logged_in"] is False
    assert "user" not in payload
    assert "auth_type" not in payload
    assert "bound_profile" not in payload


# ── re-entry: Sign Out, open the app again, then ask status ─────────────────


@pytest.mark.parametrize("mode", ["trusted", "hybrid"])
def test_reentry_status_reports_the_existing_trusted_session(monkeypatch, mode, no_minting):
    _mode(monkeypatch, mode)
    jar = {}
    _sign_in(monkeypatch, mode, jar)
    _logout(jar)
    assert SESSION not in jar
    marker = jar[MARKER]

    # Opening the app inside the window signs back in through the header
    # (the documented trade-off): a new trusted session, marker untouched.
    reentry = _app_request(jar, path="/")
    assert _set_cookie_names(reentry) == [SESSION]
    assert jar[MARKER] == marker
    sessions_before = json.dumps(auth._sessions, sort_keys=True)

    no_minting()
    status, payload = _status(jar)
    _assert_trusted_alice(payload)
    assert _set_cookies(status) == []
    assert not getattr(status, "_pending_set_cookies", None)
    assert json.dumps(auth._sessions, sort_keys=True) == sessions_before

    # The marker is still in force: /login keeps showing the form.
    assert jar[MARKER] == marker
    assert auth.has_signed_out_marker(_Handler(headers=_headers(jar)))
    _assert_form(_login_page(jar))


# ── two tabs: tab B keeps polling, tab A sits on /login ─────────────────────


@pytest.mark.parametrize("mode", ["trusted", "hybrid"])
def test_second_tab_poll_then_status_keeps_the_marker_and_the_form(monkeypatch, mode, no_minting):
    """The core #9509 promise: Sign Out in tab A shows the form; another open
    app tab polling an API re-mints a trusted session; tab A's status fetch
    and reloads must not expire the marker or bounce back into the app."""
    _mode(monkeypatch, mode)
    jar = {}
    _sign_in(monkeypatch, mode, jar)
    _logout(jar)
    marker = jar[MARKER]
    _assert_form(_login_page(jar))

    poll = _app_request(jar, path="/api/sessions")
    # Tab A reloads: still the form, no bounce back into the app.
    _assert_form(_login_page(jar))
    assert MARKER not in _set_cookie_names(poll), _set_cookies(poll)
    assert jar[MARKER] == marker
    second_poll = _app_request(jar, path="/api/sessions")
    assert _set_cookies(second_poll) == []
    assert jar[MARKER] == marker

    no_minting()
    status, payload = _status(jar)
    _assert_trusted_alice(payload)
    assert _set_cookies(status) == []
    assert jar[MARKER] == marker

    reload = _login_page(jar)
    _assert_form(reload)
    _assert_form(_login_page(jar))
    assert jar[MARKER] == marker


def test_status_reports_the_bound_profile_without_setting_a_profile_cookie(monkeypatch, no_minting):
    _trusted(monkeypatch)
    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_GROUPS_HEADER", "Remote-Groups")
    monkeypatch.setenv("HERMES_WEBUI_GROUP_PROFILE_MAP", json.dumps({"team-a": "alpha"}))
    cookie = auth.create_session(auth_type="trusted", username="alice", bound_profile="alpha")
    headers = {
        "Cookie": f"{MARKER}={_fresh_marker()}; {SESSION}={cookie}",
        "Remote-User": "alice",
        "Remote-Groups": "team-a",
    }
    no_minting()
    status, payload = _status(headers=headers)
    _assert_trusted_alice(payload, bound_profile="alpha")
    assert _set_cookies(status) == []


# ── the session must still match the header the proxy sends now ─────────────


def _marker_and_session(cookie):
    return f"{MARKER}={_fresh_marker()}; {SESSION}={cookie}"


@pytest.mark.parametrize(
    ("label", "headers", "client_address"),
    [
        ("different-user", {"Remote-User": "bob"}, ("127.0.0.1", 1)),
        # The user comparison is exact, as before #9509: a different letter case is a different identity.
        ("different-case-user", {"Remote-User": "Alice"}, ("127.0.0.1", 1)),
        ("header-absent", {}, ("127.0.0.1", 1)),
        ("header-blank", {"Remote-User": "   "}, ("127.0.0.1", 1)),
        ("untrusted-peer", {"Remote-User": "alice"}, ("10.0.0.5", 1)),
    ],
)
def test_mismatched_trusted_identity_reports_signed_out(monkeypatch, no_minting, label, headers, client_address):
    _trusted(monkeypatch)
    _password(monkeypatch)
    cookie = auth.create_session(auth_type="trusted", username="alice")
    sessions_before = json.dumps(auth._sessions, sort_keys=True)
    no_minting()
    status, payload = _status(headers={"Cookie": _marker_and_session(cookie), **headers}, client_address=client_address)
    _assert_signed_out(payload)
    assert _set_cookies(status) == []
    # Read-only: status neither accepts nor revokes the stale session.
    assert json.dumps(auth._sessions, sort_keys=True) == sessions_before


def test_group_profile_mismatch_reports_signed_out(monkeypatch, no_minting):
    _trusted(monkeypatch)
    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_GROUPS_HEADER", "Remote-Groups")
    monkeypatch.setenv("HERMES_WEBUI_GROUP_PROFILE_MAP", json.dumps({"team-a": "alpha", "team-b": "beta"}))
    cookie = auth.create_session(auth_type="trusted", username="alice", bound_profile="alpha")
    no_minting()
    status, payload = _status(
        headers={"Cookie": _marker_and_session(cookie), "Remote-User": "alice", "Remote-Groups": "team-b"}
    )
    _assert_signed_out(payload)
    assert _set_cookies(status) == []


def test_unbound_session_does_not_match_the_default_profile(monkeypatch, no_minting):
    """With a group map set, a header with no mapped group resolves to the 'default' profile.

    A trusted session created without a bound profile is a different identity from that: the
    comparison must not treat a missing bound profile as 'default'.
    """
    _trusted(monkeypatch)
    monkeypatch.setenv("HERMES_WEBUI_TRUSTED_GROUPS_HEADER", "Remote-Groups")
    monkeypatch.setenv("HERMES_WEBUI_GROUP_PROFILE_MAP", json.dumps({"team-a": "alpha"}))
    cookie = auth.create_session(auth_type="trusted", username="alice", bound_profile=None)
    sessions_before = json.dumps(auth._sessions, sort_keys=True)
    no_minting()
    status, payload = _status(
        headers={"Cookie": _marker_and_session(cookie), "Remote-User": "alice", "Remote-Groups": "team-z"}
    )
    _assert_signed_out(payload)
    assert _set_cookies(status) == []
    assert json.dumps(auth._sessions, sort_keys=True) == sessions_before


def test_trusted_session_after_trusted_auth_is_turned_off_reports_signed_out(monkeypatch, no_minting):
    _password(monkeypatch)
    cookie = auth.create_session(auth_type="trusted", username="alice")
    no_minting()
    status, payload = _status(headers={"Cookie": _marker_and_session(cookie), "Remote-User": "alice"})
    _assert_signed_out(payload)
    assert "trusted_auth_enabled" not in payload
    assert _set_cookies(status) == []


@pytest.mark.parametrize("kind", ["tampered-signature", "revoked", "expired"])
def test_invalid_trusted_session_cookie_reports_signed_out(monkeypatch, no_minting, kind):
    _trusted(monkeypatch)
    cookie = auth.create_session(auth_type="trusted", username="alice")
    token = cookie.rsplit(".", 1)[0]
    if kind == "tampered-signature":
        cookie = token + "." + "0" * 64
    elif kind == "revoked":
        auth.invalidate_session(cookie)
    else:
        auth._sessions[token]["expiry"] = time.time() - 5
    no_minting()
    status, payload = _status(headers={"Cookie": _marker_and_session(cookie), "Remote-User": "alice"})
    _assert_signed_out(payload)
    assert _set_cookies(status) == []


def test_marker_and_header_without_a_session_still_mint_nothing(monkeypatch, no_minting):
    _trusted(monkeypatch)
    no_minting()
    status, payload = _status(headers={"Cookie": f"{MARKER}={_fresh_marker()}", "Remote-User": "alice"})
    _assert_signed_out(payload)
    assert _set_cookies(status) == []
    assert auth._sessions == {}


# ── an invalid marker still means "no marker" ───────────────────────────────


_INVALID_MARKERS = {
    "garbage": lambda now: "garbage",
    "forged-signature": lambda now: f"{now}." + "0" * 64,
    "stale": lambda now: _marker_value(now - auth.SIGNED_OUT_MARKER_TTL - 5),
    "future-dated": lambda now: _marker_value(now + 3600),
}


def _status_snapshot(handler, payload):
    return payload, _set_cookie_names(handler)


@pytest.mark.parametrize("kind", sorted(_INVALID_MARKERS))
@pytest.mark.parametrize("session_user", [None, "alice", "bob"])
def test_invalid_marker_status_matches_the_no_marker_status(monkeypatch, kind, session_user):
    _trusted(monkeypatch)

    def run(marker_value):
        auth._sessions.clear()
        parts = []
        if marker_value is not None:
            parts.append(f"{MARKER}={marker_value}")
        if session_user:
            parts.append(f"{SESSION}={auth.create_session(auth_type='trusted', username=session_user)}")
        headers = {"Remote-User": "alice"}
        if parts:
            headers["Cookie"] = "; ".join(parts)
        return _status_snapshot(*_status(headers=headers))

    invalid = run(_INVALID_MARKERS[kind](int(time.time())))
    assert invalid == run(None)
    # The header is reconciled exactly as without a marker.
    assert invalid[0]["logged_in"] is True and invalid[0]["user"] == "alice"


# ── password sessions and the no-marker path are unchanged ──────────────────


_BASE = {
    "auth_enabled": True,
    "oidc_enabled": False,
    "passwordless_enabled": False,
    "passkeys_enabled": False,
    "passkeys_count": 0,
    "passkey_feature_flag": False,
    "auth_disabled_acknowledged": False,
}


def _expect(**overrides):
    return {**_BASE, **overrides}


@pytest.mark.parametrize(
    ("mode", "marker", "session", "user", "expected", "cookies"),
    [
        ("password", True, "password", None, _expect(logged_in=True, password_auth_enabled=True), []),
        ("password", True, None, None, _expect(logged_in=False, password_auth_enabled=True), []),
        ("password", False, "password", None, _expect(logged_in=True, password_auth_enabled=True), []),
        ("password", False, None, None, _expect(logged_in=False, password_auth_enabled=True), []),
        (
            "hybrid",
            True,
            "password",
            "alice",
            _expect(logged_in=True, password_auth_enabled=True, trusted_auth_enabled=True),
            [],
        ),
        (
            "trusted",
            False,
            None,
            "alice",
            _expect(
                logged_in=True,
                password_auth_enabled=False,
                trusted_auth_enabled=True,
                auth_type="trusted",
                user="alice",
                bound_profile=None,
            ),
            [SESSION],
        ),
        (
            "trusted",
            False,
            "trusted-alice",
            "alice",
            _expect(
                logged_in=True,
                password_auth_enabled=False,
                trusted_auth_enabled=True,
                auth_type="trusted",
                user="alice",
                bound_profile=None,
            ),
            [],
        ),
        (
            "trusted",
            False,
            "trusted-alice",
            None,
            _expect(logged_in=False, password_auth_enabled=False, trusted_auth_enabled=True),
            [],
        ),
    ],
    ids=[
        "password-marker-session",
        "password-marker-nosession",
        "password-nomarker-session",
        "password-nomarker-nosession",
        "hybrid-marker-password-session",
        "trusted-nomarker-mints",
        "trusted-nomarker-existing",
        "trusted-nomarker-header-absent",
    ],
)
def test_status_snapshot_unchanged(monkeypatch, mode, marker, session, user, expected, cookies):
    _mode(monkeypatch, mode)
    parts = []
    if marker:
        parts.append(f"{MARKER}={_fresh_marker()}")
    if session == "password":
        parts.append(f"{SESSION}={auth.create_session()}")
    elif session == "trusted-alice":
        parts.append(f"{SESSION}={auth.create_session(auth_type='trusted', username='alice')}")
    headers = {}
    if parts:
        headers["Cookie"] = "; ".join(parts)
    if user:
        headers["Remote-User"] = user
    status, payload = _status(headers=headers)
    assert payload == expected
    assert _set_cookie_names(status) == cookies
