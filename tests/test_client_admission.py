from contextlib import contextmanager
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlparse

import pytest

from api import client_admission, routes


@contextmanager
def approve(handler, parsed):
    yield parsed.query


def request(*, admit=approve):
    headers = Message()
    headers["Host"] = "workspace.test"
    headers["Origin"] = "https://workspace.test"
    headers["Authorization"] = "Bearer fixture-grant"
    return SimpleNamespace(headers=headers, command="POST", server=SimpleNamespace(client_admission=admit))


def test_grant_only_applies_during_one_scoped_dispatch(monkeypatch):
    from api import auth
    monkeypatch.setattr(auth, "is_auth_enabled", lambda: True)
    handler = request()
    path = urlparse("/client/api/fixture?view=one")
    assert not routes._check_csrf(handler)
    seen = []

    def serve(handler, route):
        seen.append((route.geturl(), handler.path, routes._check_csrf(handler)))

    assert client_admission.serve_client_request(handler, path, serve)
    assert seen == [("/api/fixture?view=one", "/api/fixture?view=one", True)]
    assert not routes._check_csrf(handler)
    assert not client_admission.serve_client_request(handler, urlparse("/api/fixture"), serve)
    assert not client_admission.serve_client_request(request(admit=None), path, serve)


@pytest.mark.parametrize("case", ["cookie", "foreign_origin", "missing_bearer", "duplicate_bearer", "method", "other_path"])
def test_native_mount_never_dispatches_an_ambiguous_request(monkeypatch, case):
    handler = request()
    path = "/client/api/fixture"
    if case == "cookie":
        handler.headers["Cookie"] = "session=fixture"
    elif case == "foreign_origin":
        handler.headers.replace_header("Origin", "https://elsewhere.test")
    elif case == "missing_bearer":
        del handler.headers["Authorization"]
    elif case == "duplicate_bearer":
        handler.headers["Authorization"] = "Bearer second"
    elif case == "method":
        handler.command = "PUT"
    else:
        path = "/client/other/fixture"
    error, serve = Mock(), Mock()
    monkeypatch.setattr(client_admission, "j", error)
    assert client_admission.serve_client_request(handler, urlparse(path), serve)
    assert handler.close_connection
    assert error.call_args.kwargs["status"] == 403
    serve.assert_not_called()


def test_denial_and_exception_never_retry_browser_auth():
    @contextmanager
    def deny(handler, parsed):
        yield None

    path = urlparse("/client/api/fixture")
    serve = Mock()
    assert client_admission.serve_client_request(request(admit=deny), path, serve)
    serve.assert_not_called()
    handler = request()
    with pytest.raises(RuntimeError):
        client_admission.serve_client_request(handler, path, Mock(side_effect=RuntimeError("fixture")))
    assert not client_admission.has_client_grant(handler)
    assert handler.close_connection
