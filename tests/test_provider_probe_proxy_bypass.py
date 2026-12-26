"""Proxy routing of the WebUI's own model-discovery probes (#9727).

``api.config._urlopen_no_redirect`` uses the proxies the server started with, so
one profile's proxy never carries another profile's probe. ``NO_PROXY`` follows
the Agent's rules, ranges included, so a host the chat reaches directly is
probed directly too.
"""

import http.server
import threading
import urllib.error
import urllib.request

import pytest

from api import config


def _serve(name, seen, location=None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(name)
            if location:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _set(monkeypatch, value, *names):
    for name in names:
        monkeypatch.setenv(name, value)


def _start_server(monkeypatch):
    """The probe opener of a server that started with the current environment."""
    monkeypatch.setattr(config, "_PROBE_OPENER", urllib.request.build_opener(config._NoRedirectHandler))


def _url(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def _route_probe(monkeypatch, no_proxy):
    seen = []
    endpoint, proxy = _serve("endpoint", seen), _serve("proxy", seen)
    try:
        _set(monkeypatch, _url(proxy), "http_proxy", "HTTP_PROXY")
        _set(monkeypatch, no_proxy.format(port=endpoint.server_address[1]), "no_proxy", "NO_PROXY")
        _start_server(monkeypatch)
        req = urllib.request.Request(_url(endpoint) + "/v1/models")
        with config._urlopen_no_redirect(req, timeout=5) as response:
            assert response.status == 200
        return seen
    finally:
        for server in (endpoint, proxy):
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize(
    "no_proxy, expected",
    [
        ("127.0.0.0/8", "endpoint"),
        ("127.0.0.1", "endpoint"),
        ("127.0.0.0/8:{port}", "endpoint"),
        ("127.0.0.0/8:1", "proxy"),
        ("10.0.0.0/8", "proxy"),
        ("", "proxy"),
    ],
)
def test_probe_uses_the_agents_no_proxy_rules(monkeypatch, no_proxy, expected):
    pytest.importorskip("agent.proxy_bypass")
    assert _route_probe(monkeypatch, no_proxy) == [expected]


def test_probe_falls_back_to_stdlib_rules_without_the_agent_matcher(monkeypatch):
    """An Agent without ``agent.proxy_bypass`` (older than 2026-09) keeps urllib's own
    handling: an exact NO_PROXY host still bypasses, a range doesn't."""
    import builtins

    real_import = builtins.__import__

    def no_agent_matcher(name, *args, **kwargs):
        if name == "agent.proxy_bypass":
            raise ImportError("simulated older Agent")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_agent_matcher)
    assert _route_probe(monkeypatch, "127.0.0.1") == ["endpoint"]
    assert _route_probe(monkeypatch, "127.0.0.0/8") == ["proxy"]


def test_probe_falls_back_when_the_agent_matcher_raises(monkeypatch):
    """A failure inside the Agent's matcher must not break the probe; urllib's own
    environment handling applies instead."""
    proxy_bypass = pytest.importorskip("agent.proxy_bypass")

    def boom(*args, **kwargs):
        raise ValueError("simulated matcher failure")

    monkeypatch.setattr(proxy_bypass, "should_bypass_proxy", boom)
    assert _route_probe(monkeypatch, "127.0.0.1") == ["endpoint"]


def test_probe_ignores_a_proxy_set_after_startup(monkeypatch):
    """A chat puts its profile's ``.env`` into ``os.environ`` while it runs; another
    profile's probe must not follow that proxy."""
    seen = []
    endpoint, proxy = _serve("endpoint", seen), _serve("proxy", seen)
    try:
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)
        _set(monkeypatch, "", "no_proxy", "NO_PROXY")
        _start_server(monkeypatch)
        _set(monkeypatch, _url(proxy), "http_proxy", "HTTP_PROXY")
        req = urllib.request.Request(_url(endpoint) + "/v1/models")
        with config._urlopen_no_redirect(req, timeout=5) as response:
            assert response.status == 200
        assert seen == ["endpoint"]
    finally:
        for server in (endpoint, proxy):
            server.shutdown()
            server.server_close()


def test_probe_refuses_a_redirect_when_it_bypasses_the_proxy(monkeypatch):
    pytest.importorskip("agent.proxy_bypass")
    seen = []
    target, proxy = _serve("target", seen), _serve("proxy", seen)
    endpoint = _serve("endpoint", seen, location=_url(target) + "/v1/models")
    try:
        _set(monkeypatch, _url(proxy), "http_proxy", "HTTP_PROXY")
        _set(monkeypatch, "127.0.0.0/8", "no_proxy", "NO_PROXY")
        _start_server(monkeypatch)
        req = urllib.request.Request(_url(endpoint) + "/v1/models")
        with pytest.raises(urllib.error.HTTPError) as refused:
            config._urlopen_no_redirect(req, timeout=5)
        assert refused.value.code == 302
        assert seen == ["endpoint"]
    finally:
        for server in (endpoint, target, proxy):
            server.shutdown()
            server.server_close()
