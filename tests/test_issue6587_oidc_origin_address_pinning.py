"""Spec for #6587 gate round: exact-origin exemption must still validate addresses.

The maintainer's 2026-09-29 re-gate accepted the host/port origin tightening but
required the exemption to stop short-circuiting DNS and address policy, to bind the
outbound connection to an approved address (no re-resolution, no ambient proxy), and
to prove all of it at the real ``_fetch_json`` / ``_post_form_json`` boundary.

Seam contract used by these cases (production names are pinned by the mission):

* ``_pinned_connection(host, port, address, timeout)`` builds an HTTPS connection that
  dials ``address`` while keeping ``host`` for TLS/SNI/Host.
* ``_validate_outbound_oidc_url`` resolves and classifies; the fetchers use the
  approved addresses for the pinned connection.
"""

import socket

import pytest
import urllib.request

import api.auth_oidc as auth_oidc
from api.auth_oidc import OIDCAuthError

ISSUER = "https://idp.internal:8443/realms/demo"
DISCOVERY = "https://idp.internal:8443/.well-known/openid-configuration"
TOKEN = "https://idp.internal:8443/protocol/openid-connect/token"

MSG_RESOLVE = "could not be resolved to an approved address"
MSG_MIXED = "resolved to a non-authorized address"
MSG_CLASS = "not an authorized address for the configured issuer origin"
MSG_PRIVATE = "private or local addresses"
MSG_PEER = "peer address"


def _exempt(monkeypatch, issuer=ISSUER):
    monkeypatch.setattr(auth_oidc, "_resolve_oidc_config", lambda: {"issuer": issuer})


def _resolves(monkeypatch, *ips, port=8443):
    monkeypatch.setattr(
        auth_oidc.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips
        ],
    )


class _FakeResponse:
    status = 200

    def __init__(self, payload=b'{"ok": true}'):
        self._payload = payload

    def read(self, *_args):
        return self._payload

    def getheader(self, _name, default=None):
        return default


class _FakeConnection:
    made = []

    def __init__(self, host, port, address, timeout):
        self.host = host
        self.port = port
        self.address = address
        self.timeout = timeout
        self.peer = address
        self.connect_error = None
        self.requests = []
        self.closed = False
        _FakeConnection.made.append(self)

    def connect(self):
        if self.connect_error is not None:
            raise self.connect_error

    @property
    def sock(self):
        parent = self

        class _Sock:
            def getpeername(self_inner):
                return (parent.peer, parent.port)

        return _Sock()

    def request(self, method, path, body=None, headers=None):
        self.requests.append(
            {"method": method, "path": path, "body": body, "headers": dict(headers or {})}
        )

    def getresponse(self):
        return _FakeResponse()

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_made():
    _FakeConnection.made = []
    yield
    _FakeConnection.made = []


@pytest.fixture
def pinned(monkeypatch):
    def factory(host, port, address, timeout=10.0):
        return _FakeConnection(host, port, address, timeout)

    monkeypatch.setattr(auth_oidc, "_pinned_connection", factory, raising=False)
    return factory


def test_exempt_origin_loopback_is_rejected_before_any_request(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "127.0.0.1")
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_exempt_origin_metadata_link_local_is_rejected(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "169.254.169.254")
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_exempt_origin_reserved_class_is_rejected(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "240.0.0.1")
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_exempt_origin_dns_failure_fails_closed(monkeypatch, pinned):
    _exempt(monkeypatch)

    def _boom(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "simulated resolver failure")

    monkeypatch.setattr(auth_oidc.socket, "getaddrinfo", _boom)
    with pytest.raises(OIDCAuthError, match=MSG_RESOLVE):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


@pytest.mark.parametrize("answers", [[], [("not-an-ip", 8443)]])
def test_exempt_origin_empty_or_unparseable_answers_fail_closed(monkeypatch, pinned, answers):
    _exempt(monkeypatch)
    monkeypatch.setattr(
        auth_oidc.socket,
        "getaddrinfo",
        lambda *_a, **_k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip, port in answers
        ],
    )
    with pytest.raises(OIDCAuthError, match=MSG_RESOLVE):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_exempt_origin_mixed_answers_are_rejected(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7", "169.254.169.254")
    with pytest.raises(OIDCAuthError, match=MSG_MIXED):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_exempt_origin_private_address_is_pinned_for_discovery(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")

    payload = auth_oidc._fetch_json(DISCOVERY)

    assert payload == {"ok": True}
    assert len(_FakeConnection.made) == 1
    conn = _FakeConnection.made[0]
    assert conn.host == "idp.internal"
    assert conn.port == 8443
    assert conn.address == "192.168.1.7"
    assert conn.requests[0]["method"] == "GET"
    assert conn.requests[0]["path"] == "/.well-known/openid-configuration"


def test_token_exchange_posts_form_data_to_the_pinned_peer(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")

    payload = auth_oidc._post_form_json(TOKEN, {"code": "abc", "client_id": "webui"})

    assert payload == {"ok": True}
    conn = _FakeConnection.made[0]
    assert conn.address == "192.168.1.7"
    assert conn.host == "idp.internal"
    request = conn.requests[0]
    assert request["method"] == "POST"
    assert request["path"] == "/protocol/openid-connect/token"
    assert b"code=abc" in request["body"]
    assert request["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


def test_peer_mismatch_after_connect_is_rejected_before_sending(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")

    def factory(host, port, address, timeout=10.0):
        conn = _FakeConnection(host, port, address, timeout)
        conn.peer = "10.9.9.9"
        return conn

    monkeypatch.setattr(auth_oidc, "_pinned_connection", factory, raising=False)
    with pytest.raises(OIDCAuthError, match=MSG_PEER):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made[0].requests == []


def test_multi_address_retry_uses_the_next_approved_address(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7", "192.168.1.8")

    def factory(host, port, address, timeout=10.0):
        conn = _FakeConnection(host, port, address, timeout)
        if address == "192.168.1.7":
            conn.connect_error = OSError("connection refused")
        return conn

    monkeypatch.setattr(auth_oidc, "_pinned_connection", factory, raising=False)
    payload = auth_oidc._fetch_json(DISCOVERY)

    assert payload == {"ok": True}
    assert [c.address for c in _FakeConnection.made] == ["192.168.1.7", "192.168.1.8"]


def test_ambient_proxy_environment_is_ignored_on_the_pinned_path(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://198.51.100.9:3128")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    def _no_urllib(*_args, **_kwargs):
        raise AssertionError("the pinned path must not use the urllib opener")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _no_urllib)
    payload = auth_oidc._fetch_json(DISCOVERY)

    assert payload == {"ok": True}
    assert _FakeConnection.made[0].address == "192.168.1.7"


def test_token_form_data_never_reaches_a_rejected_peer(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "127.0.0.1")
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._post_form_json(TOKEN, {"code": "secret-code"})
    assert _FakeConnection.made == []


def test_public_address_is_allowed_for_the_exempt_origin(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "93.184.216.34")
    payload = auth_oidc._fetch_json(DISCOVERY)
    assert payload == {"ok": True}
    assert _FakeConnection.made[0].address == "93.184.216.34"


def test_private_host_outside_the_configured_origin_is_still_rejected(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")
    with pytest.raises(OIDCAuthError, match=MSG_PRIVATE):
        auth_oidc._fetch_json("https://other.internal:8443/token")
    assert _FakeConnection.made == []


def test_off_origin_port_is_still_rejected(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7", port=9443)
    with pytest.raises(OIDCAuthError, match=MSG_PRIVATE):
        auth_oidc._fetch_json("https://idp.internal:9443/token")
    assert _FakeConnection.made == []


def test_authenticated_connection_keeps_the_hostname_for_tls(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "192.168.1.7")
    auth_oidc._fetch_json(DISCOVERY)
    conn = _FakeConnection.made[0]
    assert conn.host == "idp.internal"
    assert conn.address == "192.168.1.7"
