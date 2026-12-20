"""Spec for the two non-blocking edge cases in the 2026-12-19 review of #6587.

1. ``_verify_pinned_peer`` unwrapped ``ipv4_mapped`` on the observed peer but not on the
   expected approved address. An address the policy *admits* (``::ffff:192.168.1.7``,
   from a literal IPv6 URL or a DNS answer) was therefore compared as
   ``IPv4Address('192.168.1.7') != IPv6Address('::ffff:192.168.1.7')`` and failed closed
   with 502 after a successful TLS connect. Both sides must be normalized.
2. ``_is_disallowed_oidc_ip`` admitted deprecated IPv6 site-local addresses
   (``fec0::/10``) on interpreters where ``is_global`` is True for them; the early reject
   block must also name ``is_site_local`` so the class is refused independent of the
   ``ipaddress`` patch level.

Controls included: a genuine peer mismatch must still raise, and the RFC 1918 / ULA
exemptions must keep being admitted.
"""

import socket

import pytest

import api.auth_oidc as auth_oidc
from api.auth_oidc import OIDCAuthError

ISSUER = "https://idp.internal:8443/realms/demo"
DISCOVERY = "https://idp.internal:8443/.well-known/openid-configuration"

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


# --- item 1: expected approved address must be normalized like the observed peer


@pytest.mark.parametrize("mapped", ["::ffff:192.168.1.7", "::ffff:10.0.0.5"])
def test_approved_mapped_answer_completes_the_pinned_request(monkeypatch, pinned, mapped):
    _exempt(monkeypatch)
    _resolves(monkeypatch, mapped)
    payload = auth_oidc._fetch_json(DISCOVERY)
    assert payload == {"ok": True}
    assert _FakeConnection.made[0].address == mapped


def test_literal_mapped_issuer_origin_completes_the_pinned_request(monkeypatch, pinned):
    mapped = "::ffff:192.168.1.7"
    issuer = f"https://[{mapped}]:8443/realms/demo"
    _exempt(monkeypatch, issuer=issuer)
    payload = auth_oidc._fetch_json(f"https://[{mapped}]:8443/.well-known/openid-configuration")
    assert payload == {"ok": True}
    assert _FakeConnection.made[0].address == mapped


def test_mapped_expectation_still_rejects_a_different_peer(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "::ffff:192.168.1.7")

    def factory(host, port, address, timeout=10.0):
        conn = _FakeConnection(host, port, address, timeout)
        conn.peer = "::ffff:10.9.9.9"
        return conn

    monkeypatch.setattr(auth_oidc, "_pinned_connection", factory, raising=False)
    with pytest.raises(OIDCAuthError, match=MSG_PEER):
        auth_oidc._fetch_json(DISCOVERY)


def test_plain_peer_still_matches_mapped_expectation(monkeypatch, pinned):
    _exempt(monkeypatch)
    _resolves(monkeypatch, "::ffff:192.168.1.7")

    def factory(host, port, address, timeout=10.0):
        conn = _FakeConnection(host, port, address, timeout)
        conn.peer = "192.168.1.7"
        return conn

    monkeypatch.setattr(auth_oidc, "_pinned_connection", factory, raising=False)
    payload = auth_oidc._fetch_json(DISCOVERY)
    assert payload == {"ok": True}


# --- item 2: deprecated IPv6 site-local (fec0::/10) must be refused explicitly


@pytest.mark.parametrize("address", ["fec0::1", "fec0:0:0:ffff::1"])
def test_exempt_origin_rejects_ipv6_site_local(monkeypatch, pinned, address):
    _exempt(monkeypatch)
    _resolves(monkeypatch, address)
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


@pytest.mark.parametrize("address", ["fec0::1", "fec0:0:0:ffff::1"])
def test_non_exempt_origin_rejects_ipv6_site_local(monkeypatch, pinned, address):
    _resolves(monkeypatch, address)
    with pytest.raises(OIDCAuthError, match=MSG_PRIVATE):
        auth_oidc._fetch_json(DISCOVERY)
    assert _FakeConnection.made == []


def test_site_local_literal_url_is_rejected(monkeypatch, pinned):
    literal = "fec0::1"
    issuer = f"https://[{literal}]:8443/realms/demo"
    _exempt(monkeypatch, issuer=issuer)
    with pytest.raises(OIDCAuthError, match=MSG_CLASS):
        auth_oidc._fetch_json(f"https://[{literal}]:8443/.well-known/openid-configuration")
    assert _FakeConnection.made == []


@pytest.mark.parametrize("address", ["10.0.0.1", "192.168.1.7", "fd00::1"])
def test_ula_and_rfc1918_are_still_admitted_for_the_exempt_origin(monkeypatch, pinned, address):
    _exempt(monkeypatch)
    _resolves(monkeypatch, address)
    payload = auth_oidc._fetch_json(DISCOVERY)
    assert payload == {"ok": True}
    assert _FakeConnection.made[0].address == address
