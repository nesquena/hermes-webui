"""Tests for inline HTML preview in workspace panel (issue #779)."""
import pytest


def _get_routes_content():
    return open("api/routes.py", encoding="utf-8").read()


def _get_workspace_js():
    return open("static/workspace.js", encoding="utf-8").read()


def _get_index_html():
    return open("static/index.html", encoding="utf-8").read()


def test_inline_preview_param_in_file_raw():
    """?inline=1 must bypass Content-Disposition: attachment for text/html."""
    content = _get_routes_content()
    assert "inline_preview" in content, (
        "_handle_file_raw must read the inline query parameter"
    )
    assert "html_inline_ok" in content, (
        "_handle_file_raw must allow HTML inline when inline_preview=True"
    )


def test_iframe_uses_inline_param():
    """workspace.js must pass &inline=1 when setting the preview iframe src."""
    content = _get_workspace_js()
    assert "inline=1" in content, (
        "workspace.js must pass ?inline=1 to api/file/raw for the HTML preview iframe"
    )


def test_open_in_browser_uses_unconditional_inline_param():
    """Workspace Open in browser must use the explicit inline/sandbox open path."""
    content = _get_workspace_js()
    idx = content.find("function openInBrowser()")
    assert idx != -1, "openInBrowser() must exist"
    block = content[idx:idx + 700]
    assert "&inline=1" in block, (
        "openInBrowser() must include inline=1 so HTML opens instead of downloading"
    )
    assert "download=1" not in block, (
        "openInBrowser() must not reuse the Download button path"
    )
    assert "window.open(url,'_blank','noopener')" in block or 'window.open(url,"_blank","noopener")' in block, (
        "openInBrowser() should use noopener for the new tab"
    )


def test_html_preview_iframe_exists_in_html():
    """The previewHtmlIframe element must be present in index.html."""
    content = _get_index_html()
    assert "previewHtmlIframe" in content, (
        "index.html must contain the previewHtmlIframe element"
    )


def test_html_exts_defined_in_workspace_js():
    """HTML_EXTS set must include .html and .htm."""
    content = _get_workspace_js()
    assert "HTML_EXTS" in content, "workspace.js must define HTML_EXTS"
    assert "'.html'" in content or '".html"' in content, "HTML_EXTS must include .html"
    assert "'.htm'" in content or '".htm"' in content, "HTML_EXTS must include .htm"


def test_sandbox_allows_scripts_only():
    """iframe sandbox must not include allow-same-origin (XSS risk)."""
    content = _get_index_html()
    # Find the sandbox attribute value
    import re
    sandboxes = re.findall(r'sandbox="([^"]*)"', content)
    preview_sandboxes = [s for s in sandboxes if "allow" in s]
    for sb in preview_sandboxes:
        assert "allow-same-origin" not in sb, (
            "HTML preview iframe must not have allow-same-origin (would expose parent cookies)"
        )


def test_mime_map_includes_html_and_htm():
    """MIME_MAP must map .html/.htm to text/html — without this, _handle_file_raw
    falls back to application/octet-stream and browsers refuse to render the
    response inside the preview iframe (issue #779 follow-up: PR #1070)."""
    from api.config import MIME_MAP
    assert MIME_MAP.get(".html") == "text/html", (
        "MIME_MAP['.html'] must be 'text/html' for the workspace HTML preview iframe"
    )
    assert MIME_MAP.get(".htm") == "text/html", (
        "MIME_MAP['.htm'] must be 'text/html' for the workspace HTML preview iframe"
    )


def test_inline_html_response_sets_csp_sandbox():
    """Defense-in-depth: ?inline=1 HTML responses must set Content-Security-Policy:
    sandbox so the same origin isolation applies even when the URL is opened
    directly in a top-level tab (not just inside the workspace panel iframe).

    Without this, a user tricked into clicking a chat link like
    /api/file/raw?path=evil.html&inline=1 would render the HTML in the WebUI's
    origin without any sandbox, giving the page full access to cookies and
    localStorage. The CSP sandbox directive (no allow-same-origin) downgrades
    the document to a unique opaque origin server-side.
    """
    from api import routes as routes_mod

    sandbox_policy = routes_mod.HTML_PREVIEW_CSP
    assert sandbox_policy.startswith("sandbox "), "HTML preview CSP must be a sandbox policy"
    assert "allow-same-origin" not in sandbox_policy, (
        "CSP sandbox must NOT include allow-same-origin — that would defeat the isolation"
    )
    # PDF previews must NOT be sandboxed: CSP sandbox sets SandboxFlag::Plugins,
    # and WebKit then refuses the PDF plugin inside the preview iframe (#9412).
    assert "sandbox" not in routes_mod.PREVIEW_FRAME_CSP
    # The sandbox policy must actually reach the response headers.
    content = _get_routes_content()
    assert "csp=HTML_PREVIEW_CSP" in content, (
        "_serve_inline_html_preview must receive the sandbox policy"
    )


def test_file_raw_inline_responses_use_sandbox_csp():
    """The explicit inline-open contract should sandbox non-download raw files.

    PDFs are the documented exception (#9412): they receive the framing-only
    policy because WebKit refuses the PDF plugin in sandboxed documents.
    """
    content = _get_routes_content()
    idx = content.find("def _handle_file_raw")
    assert idx != -1, "_handle_file_raw not found"
    block = content[idx:idx + 2200]
    assert "_inline_preview_csp" in block, (
        "_handle_file_raw must derive the CSP through _inline_preview_csp"
    )
    assert "inline_preview" in block
    assert 'mime == "application/pdf"' in content[content.find("def _inline_preview_csp") : content.find("def _handle_escape_file_raw")]
