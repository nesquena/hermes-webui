from contextlib import contextmanager
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlparse

import json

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
    return SimpleNamespace(headers=headers, command="POST", path="/client/api/fixture?view=one",
                           request_version="HTTP/1.1", server=SimpleNamespace(client_admission=admit))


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
    assert handler.path == path.geturl()
    assert not routes._check_csrf(handler)
    assert not client_admission.serve_client_request(handler, urlparse("/api/fixture"), serve)
    assert not client_admission.serve_client_request(request(admit=None), path, serve)


@pytest.mark.parametrize("case", ["cookie", "foreign_origin", "missing_bearer", "duplicate_bearer", "method", "other_path"])
def test_native_mount_never_dispatches_an_ambiguous_request(monkeypatch, case):
    never_called = Mock(side_effect=AssertionError("invalid input reached the provider"))
    handler = request(admit=never_called)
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
    assert error.call_args.kwargs["status"] == {
        "method": 404, "other_path": 404, "missing_bearer": 401, "duplicate_bearer": 401,
        "foreign_origin": 403, "cookie": 403,
    }[case]
    never_called.assert_not_called()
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


def test_provider_exit_sees_original_request_on_success_and_failure():
    exits = []
    @contextmanager
    def grant(handler, parsed):
        try:
            yield parsed.query
        finally:
            exits.append((handler.path, client_admission.has_client_grant(handler)))

    handler = request(admit=grant)
    for fail in (False, True):
        handler.path = "/client/api/fixture?view=two"
        route = urlparse(handler.path)
        try:
            client_admission.serve_client_request(
                handler, route, Mock(side_effect=RuntimeError("failed") if fail else None))
        except RuntimeError:
            assert fail
        assert not client_admission.has_client_grant(handler)
    assert exits == [("/client/api/fixture?view=two", False)] * 2
    assert handler.path == "/client/api/fixture"  # the outer error logger needs only the path


def test_extra_get_is_exact_and_still_needs_a_grant(monkeypatch):
    handler = request()
    handler.server.client_get_paths = frozenset({"/stream/listen"})
    serve, error = Mock(), Mock()
    monkeypatch.setattr(client_admission, "j", error)
    for method, path in (("POST", "/client/stream/listen"), ("GET", "/client/stream/listen/other")):
        handler.command, handler.path = method, path
        assert client_admission.serve_client_request(handler, urlparse(path), serve)
        assert error.call_args.kwargs["status"] == 404
    serve.assert_not_called()
    handler.command, handler.path = "GET", "/client/stream/listen"
    assert client_admission.serve_client_request(handler, urlparse(handler.path), serve)
    assert serve.call_args.args[1].path == "/stream/listen"
    del handler.headers["Authorization"]
    assert client_admission.serve_client_request(handler, urlparse(handler.path), serve)
    assert error.call_args.kwargs["status"] == 401
    assert serve.call_count == 1


def test_mounted_access_log_omits_query_without_changing_route_arguments():
    from server import Handler
    handler = request()
    logged = []
    handler._safe_webui_print = logged.append
    handler.path = "/client/api/fixture?private=fixture"
    def serve(handler, parsed):
        assert parsed.query == "private=fixture"
        Handler.log_request(handler, 200)
    assert client_admission.serve_client_request(handler, urlparse(handler.path), serve)
    assert json.loads(logged[0].split(" ", 1)[1])["path"] == "/client/api/fixture"
    assert not hasattr(handler, "_client_log_path")


def test_direct_methods_log_the_mount_without_query_on_the_wire():
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from server import Handler

    records = []
    class RecordingHandler(Handler):
        def _safe_webui_print(self, message):
            records.append(json.loads(message.split(" ", 1)[1]))

    with ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler) as server:
        server.client_admission = Mock(side_effect=AssertionError("direct method entered admission"))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            for method, expected in (("OPTIONS", 200), ("HEAD", 501)):
                connection = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    connection.request(method, "/client/api/fixture?view=one")
                    response = connection.getresponse()
                    assert response.status == expected
                    response.read()
                finally:
                    connection.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()
    assert [(record["method"], record["path"]) for record in records] == [
        ("OPTIONS", "/client/api/fixture"), ("HEAD", "/client/api/fixture")]
    server.client_admission.assert_not_called()
