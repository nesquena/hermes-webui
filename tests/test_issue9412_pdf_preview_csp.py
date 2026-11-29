"""Regression tests for #9412: blank PDF previews in Safari/WebKit.

A workspace PDF preview is an iframe whose src is ``/api/file/raw?...&inline=1``.
That response used to carry an enforcing ``sandbox`` CSP. CSP sandbox sets
``SandboxFlag::Plugins``, and WebKit then refuses to instantiate the PDF plugin
inside the iframe (``SubframeLoader::pluginIsLoadable``), so the preview stayed
blank. Chromium is unaffected because its PDF viewer is a ``MimeHandlerView``,
not a sandbox-gated plugin.

Fix under test: PDF preview responses carry a framing-only policy
(``frame-ancestors 'self'``) instead of the sandbox directive, while HTML
previews keep the sandbox because they execute author-supplied scripts.

The tests exercise the real route handlers and then compose the headers through
the real ``Handler.end_headers()``, so the assertion covers what the browser
actually receives (enforcing CSP plus the application report-only policy).
"""

from __future__ import annotations

import io
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

import api.routes as routes
from server import Handler

PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
HTML_BYTES = b"<!doctype html><title>t</title><script>parent.postMessage(1,'*')</script>"


class _Capture:
    """Minimal BaseHTTPRequestHandler stand-in: records status and headers."""

    def __init__(self):
        self.status = None
        self.request_headers = {}
        self.sent: list[tuple[str, str]] = []
        self.wfile = io.BytesIO()
        self.close_connection = False
        self.command = "GET"
        self.request_version = "HTTP/1.1"

    @property
    def headers(self):
        return self.request_headers

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.sent.append((key, value))

    def end_headers(self):
        pass

    def response_headers(self):
        return dict(self.sent)


def _composed(headers: dict[str, str], monkeypatch) -> dict[str, str]:
    """Add the headers emitted by the real Handler.end_headers() hook.

    end_headers() is where the application report-only policy is attached to
    every response, including preview responses.
    """
    monkeypatch.setattr(BaseHTTPRequestHandler, "end_headers", lambda self: None)
    handler = Handler.__new__(Handler)
    sent: list[tuple[str, str]] = []
    handler.send_header = lambda key, value: sent.append((key, value))
    Handler.end_headers(handler)
    return {**headers, **dict(sent)}


def _raw(monkeypatch, tmp_path, name, query=""):
    """Run the real _handle_file_raw against a file in tmp_path."""
    target = tmp_path / name
    target.write_bytes(PDF_BYTES if name.endswith(".pdf") else HTML_BYTES)
    monkeypatch.setattr(
        routes, "get_session_for_file_ops",
        lambda _sid: SimpleNamespace(workspace=str(tmp_path)),
    )
    monkeypatch.setattr(
        routes, "_file_raw_target",
        lambda _s, _sid, _rel: (tmp_path, target),
    )
    handler = _Capture()
    parsed = SimpleNamespace(path="/api/file/raw", query=f"session_id=s1&path={name}{query}")
    assert routes._handle_file_raw(handler, parsed) is not False
    return handler


def _escape_raw(monkeypatch, tmp_path, name, query=""):
    """Run the real _handle_escape_file_raw against a file in tmp_path."""
    target = tmp_path / name
    target.write_bytes(PDF_BYTES if name.endswith(".pdf") else HTML_BYTES)
    monkeypatch.setattr(
        routes, "get_session_for_file_ops",
        lambda _sid: SimpleNamespace(workspace=str(tmp_path)),
    )
    monkeypatch.setattr(
        routes, "raw_authorized_escape_target",
        lambda *_a, **_kw: (tmp_path, target),
    )
    handler = _Capture()
    parsed = SimpleNamespace(
        path="/api/file/raw/escape",
        query=f"session_id=s1&token=t&path={name}{query}",
    )
    routes._handle_escape_file_raw(handler, parsed)
    return handler


# ── PDF preview: no sandbox directive ─────────────────────────────────────


def test_pdf_inline_preview_uses_framing_policy_not_sandbox(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1").response_headers()

    assert headers["Content-Type"] == "application/pdf"
    assert headers["Content-Disposition"].startswith("inline")
    assert headers["Content-Security-Policy"] == routes.PREVIEW_FRAME_CSP == "frame-ancestors 'self'"
    assert "sandbox" not in headers["Content-Security-Policy"]
    # XFO must be absent, otherwise the iframe is blocked before CSP applies.
    assert "X-Frame-Options" not in headers


def test_pdf_preview_keeps_nosniff_and_referrer_hardening(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1").response_headers()

    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "same-origin"
    assert "camera=()" in headers["Permissions-Policy"]


def test_pdf_download_stays_locked_down(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1&download=1").response_headers()

    assert headers["Content-Disposition"].startswith("attachment")
    # Non-preview responses fall back to the shared security headers.
    assert headers["X-Frame-Options"] == "DENY"
    # The page policy carries frame-ancestors 'none', never the sandbox policy.
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "sandbox" not in headers["Content-Security-Policy"]


def test_escape_route_pdf_preview_uses_framing_policy(monkeypatch, tmp_path):
    headers = _escape_raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1").response_headers()

    assert headers["Content-Security-Policy"] == "frame-ancestors 'self'"
    assert "X-Frame-Options" not in headers


# ── HTML preview: sandbox must survive the change ─────────────────────────


def test_html_inline_preview_still_sandboxed(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "page.html", "&inline=1").response_headers()

    policy = headers["Content-Security-Policy"]
    assert policy.startswith("sandbox ")
    assert "allow-scripts" in policy
    assert "allow-same-origin" not in policy
    assert "X-Frame-Options" not in headers


def test_html_without_inline_param_is_forced_to_download(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "page.html").response_headers()

    assert headers["Content-Disposition"].startswith("attachment")
    assert headers["X-Frame-Options"] == "DENY"


def test_escape_route_html_preview_still_sandboxed(monkeypatch, tmp_path):
    policy = _escape_raw(monkeypatch, tmp_path, "page.html", "&inline=1").response_headers()[
        "Content-Security-Policy"
    ]

    assert policy.startswith("sandbox ")
    assert "allow-same-origin" not in policy


# ── Composed headers, as the browser sees them ────────────────────────────


def test_pdf_preview_composed_headers_reach_end_headers(monkeypatch, tmp_path):
    headers = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1").response_headers()
    composed = _composed(headers, monkeypatch)

    # The application report-only policy is still attached to preview responses:
    # the fix must not depend on removing it, because it never blocked anything.
    report_only = composed["Content-Security-Policy-Report-Only"]
    assert "frame-ancestors 'none'" in report_only
    # Only the enforcing policy decides the plugin gate.
    assert composed["Content-Security-Policy"] == "frame-ancestors 'self'"
    assert "sandbox" not in composed["Content-Security-Policy"]


def test_normal_response_after_preview_on_same_connection_is_unaffected(monkeypatch, tmp_path):
    """HTTP keep-alive reuses the handler; the preview policy must not leak."""
    handler = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1")
    preview = handler.response_headers()
    assert preview["Content-Security-Policy"] == "frame-ancestors 'self'"

    second = _raw(monkeypatch, tmp_path, "doc.pdf", "&inline=1&download=1")
    second_headers = second.response_headers()
    assert second_headers["X-Frame-Options"] == "DENY"
    # No state leak: the download must not inherit the preview framing policy.
    assert second_headers["Content-Security-Policy"] != routes.PREVIEW_FRAME_CSP
    assert "sandbox" not in second_headers["Content-Security-Policy"]


# ── Helper contract ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "mime,inline,disposition,force_download,expected",
    [
        ("application/pdf", True, "inline", False, routes.PREVIEW_FRAME_CSP),
        ("text/html", True, "inline", False, routes.HTML_PREVIEW_CSP),
        ("text/plain", True, "inline", False, routes.HTML_PREVIEW_CSP),
        ("application/pdf", True, "attachment", True, None),
        ("application/pdf", False, "inline", False, None),
        ("application/pdf", True, "inline", True, None),
    ],
)
def test_inline_preview_csp_contract(mime, inline, disposition, force_download, expected):
    assert routes._inline_preview_csp(mime, inline, disposition, force_download) == expected


def test_preview_policies_are_never_empty():
    """An empty CSP would make _serve_file_bytes() emit X-Frame-Options: DENY."""
    assert routes.PREVIEW_FRAME_CSP.strip()
    assert routes.HTML_PREVIEW_CSP.strip()
    assert "sandbox" not in routes.PREVIEW_FRAME_CSP
