"""Model-discovery probes follow the Agent's NO_PROXY rules (#9727 follow-up).

``api.config._urlopen_no_redirect`` builds a fresh opener per probe, so a named
profile's ``.env`` proxy applies to its ``/models`` probes. Stdlib urllib doesn't
understand NO_PROXY ranges (``127.0.0.0/8``) or ``*.host`` entries, while the
Agent's chat client does. These tests pin that the probe takes the same route as
the chat: direct when the Agent's matcher says bypass, through the proxy
otherwise. Case and test shape from the #9758 review.
"""

import http.server
import threading
import urllib.request

import pytest

from api import config


def _serve(name, seen):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(name)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _route_probe(monkeypatch, no_proxy):
    seen = []
    endpoint, proxy = _serve("endpoint", seen), _serve("proxy", seen)
    try:
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_address[1]}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.setenv(name, no_proxy)
        req = urllib.request.Request(f"http://127.0.0.1:{endpoint.server_address[1]}/v1/models")
        with config._urlopen_no_redirect(req, timeout=5) as response:
            assert response.status == 200
        return seen
    finally:
        for server in (endpoint, proxy):
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize(
    "no_proxy, expected",
    [("127.0.0.0/8", "endpoint"), ("127.0.0.1", "endpoint"), ("10.0.0.0/8", "proxy"), ("", "proxy")],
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
