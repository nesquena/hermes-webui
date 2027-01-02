"""
Tests for feat #450: MEDIA: token inline rendering in web UI chat.

Covers:
1. /api/media endpoint: serves local image files by absolute path
2. /api/media endpoint: rejects paths outside allowed roots (path traversal)
3. /api/media endpoint: 404 for non-existent files
4. /api/media endpoint: auth gate when auth is enabled
5. renderMd() MEDIA: stash/restore logic (static JS analysis)
6. /api/media endpoint: integration test via live server (requires 8788)
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request

from tests._pytest_port import BASE, TEST_STATE_DIR
from tests.conftest import TEST_WORKSPACE

REPO_ROOT = pathlib.Path(__file__).parent.parent
UI_JS = (REPO_ROOT / "static" / "ui.js").read_text(encoding="utf-8")
I18N_JS = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
WORKSPACE_JS = (REPO_ROOT / "static" / "workspace.js").read_text(encoding="utf-8")


def _media_fixture_dir() -> pathlib.Path:
    # Dot-prefixed so the persistent fixture dir stays OUT of
    # /api/workspaces/suggest's default (non-hidden) results — otherwise it
    # pollutes the shared TEST_WORKSPACE and breaks sibling tests that assert an
    # exact workspace-suggestion set (e.g. test_sprint5
    # test_workspace_suggest_hidden_dirs_only_when_requested). Kept under
    # TEST_WORKSPACE (a MEDIA_ALLOWED_ROOT) and Windows-portable (no /tmp).
    fixture_dir = TEST_WORKSPACE / ".media-fixtures"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    return fixture_dir


# /api/media grants a few roots unconditionally, /tmp among them, so a plain
# TemporaryDirectory() is never "outside every allowed root" — and neither is
# one under REPO_ROOT when the checkout itself lives in /tmp (git worktrees, CI
# scratch dirs). Tests that assert the fail-closed 403 must therefore pick a
# fixture location verified against those roots rather than assume one.
_UNCONDITIONAL_MEDIA_ROOTS = (
    pathlib.Path("/tmp"),
    pathlib.Path.home() / ".hermes",
)


def _is_within(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


@contextlib.contextmanager
def _outside_allowed_roots_dir():
    """Yield a temp dir verified to sit outside every unconditional media root.

    Skips the test when no candidate location qualifies, which beats asserting
    403 on a path the endpoint is entitled to serve.
    """
    for parent in (REPO_ROOT, pathlib.Path.home() / ".cache"):
        if any(_is_within(parent, root) for root in _UNCONDITIONAL_MEDIA_ROOTS):
            continue
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        with tempfile.TemporaryDirectory(dir=parent) as outside:
            yield pathlib.Path(outside)
            return
    raise unittest.SkipTest(
        "no fixture directory available outside the /api/media allowed roots "
        f"({', '.join(str(r) for r in _UNCONDITIONAL_MEDIA_ROOTS)})"
    )


def _skip_without_posix_modes(testcase, what="POSIX file modes"):
    """Skip where file modes cannot deny access: Windows, or running as root."""
    if os.name == "nt":
        testcase.skipTest(f"{what} required")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        testcase.skipTest(f"{what} do not restrict root")


def _skip_without_symlink_swaps(testcase):
    """Skip where the no-follow open cannot be exercised (Windows, no symlinks)."""
    if os.name == "nt" or os.open not in os.supports_dir_fd:
        testcase.skipTest("POSIX symlinks with dir_fd required")


class _CapturingHandler:
    """Minimal handler that records the status and body of one media response."""

    def __init__(self):
        self.status = None
        self.headers = {}
        self.body = b""

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.headers[key.lower()] = value

    def end_headers(self):
        pass

    class _W:
        def __init__(self, owner):
            self.owner = owner

        def write(self, data):
            self.owner.body += data

        def flush(self):
            pass

    @property
    def wfile(self):
        return self._W(self)


def _dispatch_media(query: str) -> _CapturingHandler:
    from api import routes

    handler = _CapturingHandler()
    routes._handle_media(handler, SimpleNamespace(query=query, path="/api/media"))
    return handler


@contextlib.contextmanager
def _patched_media(routes, hermes_home, workspace, session=None):
    cms = [
        mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}),
        mock.patch.object(routes, "get_last_workspace", lambda: str(workspace)),
        mock.patch("api.auth.is_auth_enabled", lambda: False),
    ]
    if session is not None:
        cms.append(mock.patch.object(routes, "get_session", return_value=session))
    with contextlib.ExitStack() as stack:
        for cm in cms:
            stack.enter_context(cm)
        yield


# ── Static analysis: renderMd MEDIA stash ────────────────────────────────────

class TestMediaRenderMdStash(unittest.TestCase):
    """Verify the MEDIA: stash/restore logic exists in ui.js."""

    def test_media_stash_defined(self):
        self.assertIn("media_stash", UI_JS,
                      "media_stash array must be defined in renderMd()")

    def test_media_token_regex(self):
        self.assertIn("MEDIA:", UI_JS,
                      "MEDIA: token regex must be present in renderMd()")

    def test_bare_file_urls_are_stashed_as_media_artifacts(self):
        self.assertIn("file:// links for local artifacts", UI_JS)
        self.assertIn("file:\\/\\/[^\\s<>", UI_JS)

    def test_file_urls_are_rewritten_through_media_endpoint(self):
        self.assertIn("new URL(ref)", UI_JS)
        self.assertIn("u.pathname", UI_JS)
        self.assertIn("api/media?path=", UI_JS)

    def test_media_restore_produces_img_tag(self):
        self.assertIn("msg-media-img", UI_JS,
                      "restore pass must produce <img class='msg-media-img'>")

    def test_media_restore_produces_download_link(self):
        self.assertIn("msg-media-link", UI_JS,
                      "restore pass must produce download link for non-image files")

    def test_local_image_media_uses_clean_image_with_hover_download(self):
        # #3220 redesign: generated local images render as a clean inline image
        # (keeping the lightbox-on-click) with a hover/focus-revealed Download
        # overlay — matching the ChatGPT/Claude/Gemini pattern — instead of a
        # permanent bordered card with always-visible Open/Download buttons.
        self.assertIn("localArtifactCard", UI_JS)
        self.assertIn("msg-artifact-image", UI_JS)
        self.assertIn("msg-artifact-download", UI_JS)
        self.assertIn("msg-media-img", UI_JS)
        self.assertIn("t('media_download')", UI_JS)
        self.assertIn("media_download:", I18N_JS)
        # The clean-image redesign drops the permanent card chrome.
        self.assertNotIn("msg-artifact-card", UI_JS)
        self.assertNotIn("msg-artifact-actions", UI_JS)
        self.assertNotIn("downloadUrl=src+(String(src).includes('?')?'&':'?')+'download=1'", UI_JS)
        self.assertNotIn("openUrl=src+(String(src).includes('?')?'&':'?')+'inline=1'", UI_JS)

    def test_media_api_url_pattern(self):
        self.assertIn("api/media?path=", UI_JS,
                      "renderMd must build api/media?path=... URL for local files")

    def test_local_media_api_url_carries_session_id_when_available(self):
        self.assertIn("session_id='+encodeURIComponent(mediaSessionId)", UI_JS,
                      "local MEDIA: image URLs must include session_id so the server can authorize session-referenced artifacts")

    def test_local_audio_video_media_tokens_request_inline_streaming(self):
        self.assertIn("apiUrl+'&inline=1'", UI_JS,
                      "MEDIA: audio/video local paths must request inline streaming")

    def test_media_stash_uses_null_byte_token(self):
        self.assertIn("\\x00D", UI_JS,
                      "MEDIA stash must use null-byte token (\\x00D) to avoid conflicts")

    def test_media_stash_runs_before_fence_stash(self):
        media_pos = UI_JS.find("media_stash")
        fence_pos = UI_JS.find("fence_stash")
        self.assertGreater(fence_pos, media_pos,
                           "media_stash must be defined before fence_stash in renderMd()")

    def test_image_extension_regex_covers_common_types(self):
        # The JS source has these extensions in a regex like /\.png|jpg|.../i
        # Check for the extension strings (without the dot, which may be escaped as \.)
        for ext in ["png", "jpg", "jpeg", "gif", "webp"]:
            self.assertIn(ext, UI_JS,
                          f"Image extension {ext} must be in the MEDIA img-check regex")

    def test_http_url_media_rendered_as_img(self):
        # renderMd should treat MEDIA:https://... as an <img>
        # In the JS source, the regex is /^https?:\/\//i (escaped)
        self.assertTrue(
            "https?:" in UI_JS or "http" in UI_JS,
            "MEDIA: restore must handle HTTPS URLs",
        )

    def test_zoom_toggle_on_click(self):
        # PR #1135: CSS class toggle replaced by proper lightbox overlay
        self.assertIn("_openImgLightbox", UI_JS,
                      "Clicking the image must open lightbox overlay (_openImgLightbox)")


# ── Static analysis: CSS ──────────────────────────────────────────────────────

class TestMediaCSS(unittest.TestCase):

    CSS = (REPO_ROOT / "static" / "style.css").read_text(encoding="utf-8")

    def test_msg_media_img_class_defined(self):
        self.assertIn(".msg-media-img", self.CSS)

    def test_msg_media_img_max_width(self):
        # PR #1135: resting thumbnail is 120x90px (fixed size); no max-width needed.
        # Lightbox shows full-size. Check width is set instead.
        idx = self.CSS.find(".msg-media-img{")
        self.assertGreater(idx, 0)
        rule = self.CSS[idx:idx+200]
        self.assertIn("width:120px", rule, "Thumbnail must have fixed 120px width")

    def test_msg_media_img_full_class_defined(self):
        # PR #1135: .msg-media-img--full removed; lightbox replaces inline zoom.
        self.assertIn(".img-lightbox", self.CSS,
                      "Full-size toggle class must exist for zoom-on-click")

    def test_msg_media_link_class_defined(self):
        self.assertIn(
            ".msg-media-link",
            self.CSS,
            "Download link style must be defined for non-image media",
        )

    def test_generated_artifact_image_css_defined(self):
        # #3220 redesign: clean image + hover-revealed download overlay.
        for cls in [
            ".msg-artifact-image",
            ".msg-artifact-download",
        ]:
            self.assertIn(cls, self.CSS)
        # Hover/focus reveals the download button (hidden by default).
        self.assertIn(".msg-artifact-image:hover .msg-artifact-download", self.CSS)
        # The old permanent-card classes are gone.
        self.assertNotIn(".msg-artifact-card", self.CSS)
        self.assertNotIn(".msg-artifact-action", self.CSS)



class TestInlineAudioVideoEditor(unittest.TestCase):
    """Static checks for inline audio/video preview controls in chat and workspace."""

    CSS = (REPO_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    WORKSPACE_JS = (REPO_ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
    INDEX_HTML = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_audio_and_video_extension_detection_exists(self):
        self.assertIn("_AUDIO_EXTS", UI_JS)
        self.assertIn("_VIDEO_EXTS", UI_JS)
        for ext in ["mp3", "wav", "m4a", "mp4", "mov", "webm"]:
            self.assertIn(ext, UI_JS)

    def test_media_player_markup_has_native_controls(self):
        self.assertIn("_mediaPlayerHtml", UI_JS)
        self.assertIn("<audio", UI_JS)
        self.assertIn("<video", UI_JS)
        self.assertIn("controls", UI_JS)
        self.assertIn("playsinline", UI_JS)

    def test_variable_speed_buttons_and_playback_rate_handler_exist(self):
        self.assertIn("MEDIA_PLAYBACK_RATES", UI_JS)
        for rate in ["0.5", "0.75", "1.25", "1.5", "2"]:
            self.assertIn(rate, UI_JS)
        self.assertIn("playbackRate", UI_JS)
        self.assertIn("media-speed-btn", UI_JS)
        self.assertIn("aria-pressed", UI_JS)

    def test_playback_speed_preference_persists_in_localstorage(self):
        self.assertIn("MEDIA_PLAYBACK_STORAGE_KEY", UI_JS)
        self.assertIn("localStorage.getItem(MEDIA_PLAYBACK_STORAGE_KEY)", UI_JS)
        self.assertIn("localStorage.setItem(MEDIA_PLAYBACK_STORAGE_KEY", UI_JS)
        self.assertIn("_applyMediaPlaybackRate", UI_JS)
        self.assertIn('addEventListener("loadedmetadata"', UI_JS)
        self.assertIn("MutationObserver", UI_JS)
        self.assertIn("setTimeout(_initMediaPlaybackObserver,0)", UI_JS)
        self.assertIn("_applyMediaPlaybackPreferences(inner)", UI_JS)
        self.assertIn("_applyMediaPlaybackPreferences(wrap)", WORKSPACE_JS)

    def test_message_attachments_render_audio_video_instead_of_badges(self):
        self.assertIn("_renderAttachmentHtml", UI_JS)
        self.assertIn("data-media-kind", UI_JS)
        self.assertIn("api/file/raw?session_id=", UI_JS)

    def test_composer_tray_recognizes_audio_video_files(self):
        self.assertIn("attach-chip--media", UI_JS)
        self.assertIn("attach-chip--'+mediaKind", UI_JS)
        self.assertIn("URL.createObjectURL(f)", UI_JS)

    def test_workspace_preview_routes_audio_video_inline(self):
        self.assertIn("AUDIO_EXTS", self.WORKSPACE_JS)
        self.assertIn("VIDEO_EXTS", self.WORKSPACE_JS)
        self.assertIn("previewMediaWrap", self.WORKSPACE_JS)
        self.assertIn("showPreview(mode)", self.WORKSPACE_JS)
        self.assertIn("&inline=1", self.WORKSPACE_JS)
        self.assertIn('id="previewMediaWrap"', self.INDEX_HTML)

    def test_media_editor_css_defined(self):
        for cls in [".msg-media-editor", ".msg-media-player", ".msg-media-video", ".media-speed-controls", ".media-speed-btn", ".preview-media-wrap"]:
            self.assertIn(cls, self.CSS)


class TestWorkspacePdfViewer(unittest.TestCase):
    """Static checks for inline PDF preview support in the workspace panel."""

    CSS = (REPO_ROOT / "static" / "style.css").read_text(encoding="utf-8")
    WORKSPACE_JS = (REPO_ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
    INDEX_HTML = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_pdf_extension_routes_to_inline_viewer(self):
        self.assertIn("PDF_EXTS", self.WORKSPACE_JS)
        self.assertIn("PDF_EXTS.has(ext)", self.WORKSPACE_JS)
        self.assertIn("showPreview('pdf')", self.WORKSPACE_JS)
        self.assertIn("&inline=1", self.WORKSPACE_JS)

    def test_pdf_viewer_markup_exists(self):
        self.assertIn('id="previewPdfWrap"', self.INDEX_HTML)
        self.assertIn('id="previewPdfFrame"', self.INDEX_HTML)
        self.assertIn('title="PDF preview"', self.INDEX_HTML)

    def test_pdf_preview_css_defined(self):
        for cls in [".preview-pdf-wrap", ".preview-pdf-frame", ".preview-badge.pdf"]:
            self.assertIn(cls, self.CSS)

# ── Backend: /api/media endpoint (unit-level, no server needed) ─────────────

class TestMediaEndpointUnit(unittest.TestCase):
    """Test route registration and handler logic via imports."""

    def test_handle_media_function_exists(self):
        from api import routes
        self.assertTrue(
            hasattr(routes, "_handle_media"),
            "_handle_media must be defined in api/routes.py",
        )

    def test_api_media_route_registered(self):
        """The GET dispatch must include the /api/media path."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        self.assertIn('"/api/media"', routes_src,
                      '/api/media must be registered in the GET route dispatch')

    def test_allowed_roots_include_tmp(self):
        """Handler must allow /tmp so screenshot paths work."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        self.assertIn('/tmp', routes_src,
                      '/tmp must be in the allowed roots list for /api/media')

    def test_svg_forces_download(self):
        """.svg must not be served inline (XSS risk)."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        # SVG should be in _DOWNLOAD_TYPES or explicitly excluded from inline
        self.assertIn("image/svg+xml", routes_src,
                      "SVG MIME type must be handled (forced download) in _handle_media")

    def test_inline_preview_mime_whitelist_exists(self):
        """Only the explicit safe preview whitelist should be eligible for inline display."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        self.assertIn("_INLINE_IMAGE_TYPES", routes_src,
                      "_INLINE_IMAGE_TYPES whitelist must exist in _handle_media")
        self.assertIn("_AUDIO_VIDEO_PDF_TYPES", routes_src,
                      "shared audio/video/PDF preview MIME whitelist must exist in _handle_media")
        self.assertIn('{"text/html"}', routes_src,
                      "HTML must be added only to the session-token whitelist")

    def test_media_allowed_roots_env_var_referenced(self):
        """Handler must reference MEDIA_ALLOWED_ROOTS for configurable roots."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        self.assertIn("MEDIA_ALLOWED_ROOTS", routes_src,
                      "MEDIA_ALLOWED_ROOTS env var must be parsed in _handle_media")

    def test_media_allowed_roots_uses_os_pathsep(self):
        """MEDIA_ALLOWED_ROOTS must use the platform path separator."""
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        start = routes_src.index("extra_roots =")
        block = routes_src[start:start + 900]
        self.assertIn(".split(os.pathsep)", block)
        self.assertNotIn('.split(":")', block)

    def test_path_is_within_root_treats_commonpath_valueerror_as_not_within(self):
        """Windows cross-drive commonpath() errors must not crash /api/media."""
        from api import routes

        with mock.patch.object(
            routes.os.path,
            "commonpath",
            side_effect=ValueError("Paths don't have the same drive"),
        ):
            self.assertFalse(
                routes._path_is_within_root(
                    pathlib.Path("D:/outputs/card.png"),
                    pathlib.Path("C:/Users/agent/.hermes"),
                )
            )

    def test_path_is_within_root_accepts_child_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            root = pathlib.Path(tmpd).resolve()
            child = root / "media" / "card.png"
            child.parent.mkdir()
            child.write_bytes(b"png")
            self.assertTrue(routes._path_is_within_root(child.resolve(), root))

    def test_active_workspace_carveout_gated_against_hermes_roots(self):
        """#3234: the active-workspace carve-out must NOT re-open the disclosure
        when the active workspace is pathologically set to a broad/internal root
        ($HOME, ~/.hermes, a profile root, etc.). A state.db sitting under such a
        workspace must still be denied (403), not served.
        """
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self._buf = []
            def send_response(self, code):
                self.status = code
            def send_header(self, *a, **k):
                pass
            def end_headers(self):
                pass
            class _W:
                def write(self_inner, b):
                    pass
            wfile = _W()

        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            secret = hermes_home / "state.db"
            secret.write_bytes(b"secret-state")
            target = secret.resolve()

            handler = _Handler()
            parsed = SimpleNamespace(
                query=f"path={urllib.parse.quote(str(target))}", path="/api/media"
            )
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(hermes_home)), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False):
                routes._handle_media(handler, parsed)

            self.assertEqual(
                handler.status, 403,
                "state.db must stay denied even when the active workspace IS the "
                "Hermes home (carve-out must be gated against internal roots)",
            )

    def test_active_workspace_under_state_dir_serves_but_sessions_denied(self):
        """#3234: a workspace at STATE_DIR/workspace is legitimate user media —
        STATE_DIR/workspace/shot.png must serve (not 403), while a sibling
        STATE_DIR/sessions/<sid>.json (internal state) must stay denied (403).

        Regression for the over-block where STATE_DIR was denied wholesale.
        """
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
            def send_response(self, code):
                self.status = code
            def send_header(self, *a, **k):
                pass
            def end_headers(self):
                pass
            class _W:
                def write(self_inner, b):
                    pass
                def flush(self_inner):
                    pass
            wfile = _W()

        png_bytes = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00'
            b'\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            state_dir = hermes_home / "webui-state"
            ws = state_dir / "workspace"
            sessions = state_dir / "sessions"
            ws.mkdir(parents=True)
            sessions.mkdir(parents=True)
            shot = ws / "shot.png"
            shot.write_bytes(png_bytes)
            sess_file = sessions / "abc.json"
            sess_file.write_text('{"messages":[]}', encoding="utf-8")

            env = {
                "HERMES_HOME": str(hermes_home),
                "HERMES_WEBUI_STATE_DIR": str(state_dir),
            }
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False), \
                 mock.patch("api.config.STATE_DIR", state_dir):
                # workspace media → not blocked by the #3234 deny
                h1 = _Handler()
                routes._handle_media(h1, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str(shot.resolve()))}&inline=1",
                    path="/api/media"))
                self.assertNotEqual(
                    h1.status, 403,
                    "STATE_DIR/workspace/shot.png must NOT be blocked (legit media)")
                # sessions state → still denied
                h2 = _Handler()
                routes._handle_media(h2, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str(sess_file.resolve()))}",
                    path="/api/media"))
                self.assertEqual(
                    h2.status, 403,
                    "STATE_DIR/sessions/abc.json must stay denied (internal state)")

    def test_named_profile_workspace_serves_but_profile_secrets_denied(self):
        """#3234: a named-profile workspace (<base>/profiles/p1/workspace) is
        legitimate media and must serve, while that profile's secrets
        (<base>/profiles/p1/auth.json) and a SIBLING profile's secrets
        (<base>/profiles/other/auth.json) must stay denied (403).

        Regression for the over-block where the whole `profiles` tree was denied.
        """
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
            def send_response(self, code):
                self.status = code
            def send_header(self, *a, **k):
                pass
            def end_headers(self):
                pass
            class _W:
                def write(self_inner, b):
                    pass
                def flush(self_inner):
                    pass
            wfile = _W()

        png_bytes = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00'
            b'\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        with tempfile.TemporaryDirectory() as home:
            base = pathlib.Path(home) / ".hermes"
            p1_ws = base / "profiles" / "p1" / "workspace"
            p1_ws.mkdir(parents=True)
            (p1_ws / "shot.png").write_bytes(png_bytes)
            p1_secret = base / "profiles" / "p1" / "auth.json"
            p1_secret.write_text("{}", encoding="utf-8")
            other_secret = base / "profiles" / "other" / "auth.json"
            other_secret.parent.mkdir(parents=True)
            other_secret.write_text("{}", encoding="utf-8")

            active = base / "profiles" / "p1"  # active profile HERMES_HOME
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(active)}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(p1_ws)), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False), \
                 mock.patch("api.profiles._DEFAULT_HERMES_HOME", base):
                # named-profile workspace media → served
                h1 = _Handler()
                routes._handle_media(h1, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str((p1_ws / 'shot.png').resolve()))}&inline=1",
                    path="/api/media"))
                self.assertNotEqual(
                    h1.status, 403,
                    "named-profile workspace media must NOT be blocked")
                # this profile's own secret → denied
                h2 = _Handler()
                routes._handle_media(h2, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str(p1_secret.resolve()))}",
                    path="/api/media"))
                self.assertEqual(h2.status, 403, "profile auth.json must be denied")
                # sibling profile's secret → denied
                h3 = _Handler()
                routes._handle_media(h3, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str(other_secret.resolve()))}",
                    path="/api/media"))
                self.assertEqual(h3.status, 403, "sibling profile auth.json must be denied")
                # per-profile webui_state/sessions → denied (not a direct child of root)
                ws_sess = active / "webui_state" / "sessions"
                ws_sess.mkdir(parents=True, exist_ok=True)
                ws_sess_file = ws_sess / "s1.json"
                ws_sess_file.write_text('{"messages":[]}', encoding="utf-8")
                h4 = _Handler()
                routes._handle_media(h4, SimpleNamespace(
                    query=f"path={urllib.parse.quote(str(ws_sess_file.resolve()))}",
                    path="/api/media"))
                self.assertEqual(
                    h4.status, 403,
                    "profile webui_state/sessions/*.json must be denied")

    def test_media_allowed_roots_env_var_serves_outside_hermes_root(self):
        """MEDIA_ALLOWED_ROOTS must still allow legitimate outside-root media."""
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
            def send_response(self, code):
                self.status = code
            def send_header(self, *a, **k):
                pass
            def end_headers(self):
                pass
            class _W:
                def write(self_inner, b):
                    pass
                def flush(self_inner):
                    pass
            wfile = _W()
            headers = {}

        png_bytes = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00'
            b'\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as extra:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            outside_root = pathlib.Path(extra).resolve()
            image = outside_root / "settings_artifact.png"
            image.write_bytes(png_bytes)

            with mock.patch.dict(
                os.environ,
                {
                    "HERMES_HOME": str(hermes_home),
                    "MEDIA_ALLOWED_ROOTS": str(outside_root),
                },
            ), mock.patch.object(
                routes, "get_last_workspace", lambda: str(hermes_home / "workspace")
            ), mock.patch(
                "api.auth.is_auth_enabled", lambda: False
            ):
                handler = _Handler()
                routes._handle_media(
                    handler,
                    SimpleNamespace(
                        query=f"path={urllib.parse.quote(str(image))}&inline=1",
                        path="/api/media",
                    ),
                )

            self.assertEqual(
                handler.status, 200,
                "MEDIA_ALLOWED_ROOTS media outside Hermes roots must still serve",
            )

    def test_bad_media_allowed_roots_entry_does_not_break_workspace_media(self):
        """A broken MEDIA_ALLOWED_ROOTS entry is skipped, not fatal.

        A symlink loop makes ``resolve()`` raise, and an entry under a folder
        the server cannot search makes ``is_dir()`` raise ``PermissionError``.
        Either one used to fail every ``/api/media`` request. An ordinary
        workspace png must still serve 200, and a good entry next to the bad
        one must still be honoured.
        """
        from api import routes

        png_bytes = b"\x89PNG\r\n\x1a\nWORKSPACE-PNG"
        real_resolve = pathlib.Path.resolve
        real_is_dir = pathlib.Path.is_dir

        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as extra:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            shot = ws / "shot.png"
            shot.write_bytes(png_bytes)
            good_root = pathlib.Path(extra).resolve() / "good"
            good_root.mkdir()
            extra_png = good_root / "extra.png"
            extra_png.write_bytes(png_bytes)
            loop_entry = pathlib.Path(extra) / "loop-raises"
            perm_entry = pathlib.Path(extra) / "perm-raises"

            def _resolve(self, *a, **k):
                if self == loop_entry:
                    raise RuntimeError(f"Symlink loop from {self!r}")
                return real_resolve(self, *a, **k)

            def _is_dir(self, *a, **k):
                if self.name == perm_entry.name:
                    raise PermissionError(13, "Permission denied", str(self))
                return real_is_dir(self, *a, **k)

            for label, entry in (("resolve raises", loop_entry), ("is_dir raises", perm_entry)):
                roots = os.pathsep.join([str(entry), str(good_root)])
                for path in (shot, extra_png):
                    with self.subTest(entry=label, path=path.name):
                        with _patched_media(routes, hermes_home, ws), \
                                mock.patch.dict(os.environ, {"MEDIA_ALLOWED_ROOTS": roots}), \
                                mock.patch.object(pathlib.Path, "resolve", _resolve), \
                                mock.patch.object(pathlib.Path, "is_dir", _is_dir):
                            handler = _dispatch_media(
                                "path=" + urllib.parse.quote(str(path)) + "&inline=1")
                        self.assertEqual(handler.status, 200, handler.body)
                        self.assertIn(png_bytes, handler.body)

            if os.name != "nt":
                # The same with a real symlink loop, no patching.
                a = pathlib.Path(extra) / "loop-a"
                b = pathlib.Path(extra) / "loop-b"
                a.symlink_to(b)
                b.symlink_to(a)
                roots = os.pathsep.join([str(a), str(good_root)])
                with self.subTest(entry="real symlink loop"):
                    with _patched_media(routes, hermes_home, ws), \
                            mock.patch.dict(os.environ, {"MEDIA_ALLOWED_ROOTS": roots}):
                        handler = _dispatch_media("path=" + urllib.parse.quote(str(shot)))
                    self.assertEqual(handler.status, 200, handler.body)

    def test_media_endpoints_advertise_byte_range_support(self):
        routes_src = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
        self.assertIn("Accept-Ranges", routes_src)
        self.assertIn("Content-Range", routes_src)
        self.assertIn("206", routes_src)

    def test_session_media_token_allows_exact_image_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            image = pathlib.Path(tmpd) / "card.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": f"MEDIA:{image}"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertTrue(
                    routes._session_media_token_allows_image_path(
                        "s-media", image, {"image/png"}
                    )
                )

    def test_session_media_token_allows_wrapped_and_punctuated_image_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            image = pathlib.Path(tmpd) / "card.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            for content in (
                f"**MEDIA:{image}**",
                f'"MEDIA:{image}".',
                f"'MEDIA:{image}'.",
            ):
                with self.subTest(content=content):
                    session = SimpleNamespace(
                        messages=[{"role": "assistant", "content": content}]
                    )
                    with mock.patch.object(routes, "get_session", return_value=session):
                        self.assertTrue(
                            routes._session_media_token_allows_image_path(
                                "s-media", image, {"image/png"}
                            )
                        )

    def test_session_media_token_does_not_rebind_wrapped_punctuation_to_sibling(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            image = pathlib.Path(tmpd) / "card.png"
            punctuated = pathlib.Path(tmpd) / "card.png."
            image.write_bytes(b"base")
            punctuated.write_bytes(b"punctuated")
            session = SimpleNamespace(
                messages=[{"role": "assistant", "content": f"**MEDIA:{punctuated}**"}]
            )
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_image_path(
                        "s-media", image, {"image/png"}
                    )
                )
                self.assertTrue(
                    routes._session_media_token_allows_path(
                        "s-media", punctuated, {"application/octet-stream"}
                    )
                )

    def test_session_media_token_does_not_strip_ambiguous_bare_punctuation(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            image = pathlib.Path(tmpd) / "card.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            session = SimpleNamespace(
                messages=[{"role": "assistant", "content": f"MEDIA:{image}."}]
            )
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_image_path(
                        "s-media", image, {"image/png"}
                    )
                )

    def test_session_media_token_rejects_unmentioned_image_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            image = pathlib.Path(tmpd) / "card.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": "MEDIA:/tmp/other.png"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_image_path(
                        "s-media", image, {"image/png"}
                    )
                )

    def test_session_media_token_rejects_non_image_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            text_file = pathlib.Path(tmpd) / "notes.txt"
            text_file.write_text("secret", encoding="utf-8")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": f"MEDIA:{text_file}"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_image_path(
                        "s-media", text_file, {"image/png"}
                    )
                )

    def test_session_media_token_allows_exact_html_path_when_mime_is_safe(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            html = pathlib.Path(tmpd) / "report.html"
            html.write_text("<h1>Report</h1>", encoding="utf-8")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": f"MEDIA:{html}"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertTrue(
                    routes._session_media_token_allows_path(
                        "s-media", html, {"text/html"}
                    )
                )

    def test_session_media_token_rejects_mentioned_html_when_mime_not_allowed(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            html = pathlib.Path(tmpd) / "report.html"
            html.write_text("<h1>Report</h1>", encoding="utf-8")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": f"MEDIA:{html}"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_path(
                        "s-media", html, {"image/png"}
                    )
                )

    def test_session_media_token_rejects_user_authored_html_path(self):
        from api import routes

        with tempfile.TemporaryDirectory() as tmpd:
            html = pathlib.Path(tmpd) / "report.html"
            html.write_text("<h1>Report</h1>", encoding="utf-8")
            session = SimpleNamespace(messages=[{"role": "user", "content": f"MEDIA:{html}"}])
            with mock.patch.object(routes, "get_session", return_value=session):
                self.assertFalse(
                    routes._session_media_token_allows_path(
                        "s-media", html, {"text/html"}
                    )
                )

    def test_handle_media_session_authorizes_html_artifact_outside_roots(self):
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.headers[k.lower()] = v
            def end_headers(self):
                pass
            class _W:
                def __init__(self, owner):
                    self.owner = owner
                def write(self, b):
                    self.owner.body += b
                def flush(self):
                    pass
            @property
            def wfile(self):
                return self._W(self)

        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            html = pathlib.Path(outside) / "report.html"
            html.write_text("<h1>Report</h1>", encoding="utf-8")
            session = SimpleNamespace(messages=[{"role": "assistant", "content": f"MEDIA:{html}"}])
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                 mock.patch.object(routes, "get_session", return_value=session), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False):
                handler = _Handler()
                routes._handle_media(
                    handler,
                    SimpleNamespace(
                        query=(
                            f"path={urllib.parse.quote(str(html.resolve()))}"
                            "&session_id=s-media&inline=1"
                        ),
                        path="/api/media",
                    ),
                )

            self.assertEqual(handler.status, 200)
            self.assertIn("text/html", handler.headers.get("content-type", ""))
            self.assertIn("sandbox", handler.headers.get("content-security-policy", ""))
            self.assertIn(b"Report", handler.body)


    def test_handle_media_session_authorizes_xlsx_artifact_outside_roots(self):
        """Office artifacts outside the media roots are downloadable when the
        owning session emitted an exact MEDIA: token, and ``inline=1`` still
        forces Content-Disposition: attachment (no inline preview)."""
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.headers[k.lower()] = v
            def end_headers(self):
                pass
            class _W:
                def __init__(self, owner):
                    self.owner = owner
                def write(self, b):
                    self.owner.body += b
                def flush(self):
                    pass
            @property
            def wfile(self):
                return self._W(self)

        cases = (
            ("report.xlsx", "spreadsheetml"),
            ("report.xls", "vnd.ms-excel"),
            ("report.docx", "wordprocessingml"),
            ("report.doc", "application/msword"),
            ("report.pptx", "presentationml"),
            ("report.ppt", "vnd.ms-powerpoint"),
        )
        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            for name, mime_marker in cases:
                with self.subTest(name=name):
                    path = pathlib.Path(outside) / name
                    path.write_bytes(b"PK\x03\x04fake-office")
                    session = SimpleNamespace(
                        messages=[{"role": "assistant", "content": f"**MEDIA:{path}**"}]
                    )
                    with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}), \
                         mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                         mock.patch.object(routes, "get_session", return_value=session), \
                         mock.patch("api.auth.is_auth_enabled", lambda: False):
                        handler = _Handler()
                        routes._handle_media(
                            handler,
                            SimpleNamespace(
                                query=(
                                    f"path={urllib.parse.quote(str(path.resolve()))}"
                                    "&session_id=s-media&inline=1"
                                ),
                                path="/api/media",
                            ),
                        )

                    self.assertEqual(handler.status, 200)
                    self.assertIn(mime_marker, handler.headers.get("content-type", ""))
                    disposition = handler.headers.get("content-disposition", "")
                    self.assertIn("attachment", disposition)
                    self.assertNotIn("inline", disposition.split(";", 1)[0])
                    self.assertIn(b"fake-office", handler.body)

        from api.config import MIME_MAP
        for macro_ext in (".xlsm", ".docm", ".pptm"):
            self.assertNotIn(macro_ext, MIME_MAP)

    def test_handle_media_does_not_follow_symlink_swapped_after_check(self):
        """A symlink planted between the allow check and the open must not
        serve a forbidden session transcript (404, never the transcript bytes)."""
        _skip_without_symlink_swaps(self)
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.headers[k.lower()] = v
            def end_headers(self):
                pass
            class _W:
                def __init__(self, owner):
                    self.owner = owner
                def write(self, b):
                    self.owner.body += b
                def flush(self):
                    pass
            @property
            def wfile(self):
                return self._W(self)

        secret = b"FORBIDDEN-SESSION-TRANSCRIPT-MARKER"
        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            transcript = hermes_home / "sessions" / "secret.json"
            transcript.parent.mkdir()
            transcript.write_bytes(secret)
            office = pathlib.Path(outside) / "report.xlsx"
            office.write_bytes(b"PK\x03\x04fake-office")
            office_resolved = office.resolve()
            session = SimpleNamespace(
                messages=[{"role": "assistant", "content": f"**MEDIA:{office}**"}]
            )
            real_open = routes._open_file_read_fd

            def _swap_then_open(target, anchor_root=None):
                if pathlib.Path(target) == office_resolved:
                    pathlib.Path(target).unlink()
                    pathlib.Path(target).symlink_to(transcript)
                return real_open(target, anchor_root)

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                 mock.patch.object(routes, "get_session", return_value=session), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False), \
                 mock.patch.object(routes, "_open_file_read_fd", side_effect=_swap_then_open):
                handler = _Handler()
                routes._handle_media(
                    handler,
                    SimpleNamespace(
                        query=(
                            f"path={urllib.parse.quote(str(office_resolved))}"
                            "&session_id=s-media&inline=1"
                        ),
                        path="/api/media",
                    ),
                )

            self.assertEqual(handler.status, 404)
            self.assertNotIn(secret, handler.body)
            self.assertNotIn(b"fake-office", handler.body)

    def test_handle_media_serves_file_under_search_only_parent(self):
        """A 0311 directory (enter, don't list) must still serve on Linux.

        The anchored walk used to open every ancestor ``O_RDONLY`` and answered
        404. A plain open only needs search permission, which is what master did.
        """
        _skip_without_posix_modes(self, "POSIX directory modes")
        from api import routes

        payload = b"PNG-UNDER-0311"
        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            shot = ws / "shot.png"
            shot.write_bytes(payload)
            opened = []
            real_open = routes.open_anchored_fd

            def _record(root, target, **kwargs):
                opened.append(pathlib.Path(root))
                return real_open(root, target, **kwargs)

            # The allowed root itself cannot be listed. The walk has to start
            # here and open it search-only.
            ws.chmod(0o311)
            try:
                self.assertEqual(ws.stat().st_mode & 0o777, 0o311)
                with _patched_media(routes, hermes_home, ws), \
                     mock.patch.object(routes, "open_anchored_fd", side_effect=_record):
                    handler = _dispatch_media("path=" + urllib.parse.quote(str(shot)))
                self.assertEqual(handler.status, 200, handler.body)
                self.assertEqual(opened[0].resolve(), ws.resolve())
                self.assertIn(payload, handler.body)
            finally:
                ws.chmod(0o755)

            parent = ws / "enter-only"
            parent.mkdir()
            nested = parent / "nested.png"
            nested.write_bytes(payload)
            parent.chmod(0o311)
            try:
                self.assertEqual(parent.stat().st_mode & 0o777, 0o311)
                with _patched_media(routes, hermes_home, ws):
                    handler = _dispatch_media("path=" + urllib.parse.quote(str(nested)))
                self.assertEqual(handler.status, 200, handler.body)
                self.assertIn(payload, handler.body)
            finally:
                parent.chmod(0o755)

        # Token grant outside the roots: the walk starts at ``/`` and still
        # crosses the 0311 parent.
        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            parent = pathlib.Path(outside) / "enter-only"
            parent.mkdir()
            office = parent / "report.xlsx"
            office.write_bytes(b"PK\x03\x04under-0311")
            session = SimpleNamespace(
                messages=[{"role": "assistant", "content": f"**MEDIA:{office}**"}]
            )
            opened = []
            real_open = routes.open_anchored_fd

            def _record(root, target, **kwargs):
                opened.append(pathlib.Path(root))
                return real_open(root, target, **kwargs)

            parent.chmod(0o311)
            try:
                with _patched_media(routes, hermes_home, ws, session), \
                     mock.patch.object(routes, "open_anchored_fd", side_effect=_record):
                    handler = _dispatch_media(
                        "path=" + urllib.parse.quote(str(office.resolve()))
                        + "&session_id=s-media"
                    )
                self.assertEqual(handler.status, 200, handler.body)
                self.assertIn(b"PK\x03\x04under-0311", handler.body)
                self.assertIsNone(routes._media_open_anchor(office.resolve()))
                self.assertEqual(opened[0].resolve(), pathlib.Path(office.anchor).resolve())
            finally:
                parent.chmod(0o755)

    def test_handle_media_parent_and_leaf_swap_return_404(self):
        """Swapping the parent directory or the leaf after the check is a 404.

        Covers an Office file and a CSV, from ``/`` (token grant) and from an
        allowed media root. Neither response may contain the other file's bytes.
        A search-only parent must not disable the leaf check.
        """
        _skip_without_symlink_swaps(self)
        from api import routes

        def _assert_swap(leaf, secret_path, legit, secret, kind, *, session, hermes_home, ws):
            resolved = leaf.resolve()
            real_open = routes._open_file_read_fd

            def _swap(target, anchor_root=None):
                if os.path.normpath(str(target)) == os.path.normpath(str(resolved)):
                    if kind == "leaf":
                        leaf.unlink()
                        leaf.symlink_to(secret_path)
                    else:
                        parent = leaf.parent
                        moved = parent.with_name(parent.name + "-moved")
                        os.rename(parent, moved)
                        os.symlink(secret_path if secret_path.is_dir() else secret_path.parent,
                                   parent, target_is_directory=True)
                return real_open(target, anchor_root)

            try:
                with _patched_media(routes, hermes_home, ws, session), \
                     mock.patch.object(routes, "_open_file_read_fd", side_effect=_swap):
                    query = "path=" + urllib.parse.quote(str(resolved))
                    if session is not None:
                        query += "&session_id=s-media"
                    handler = _dispatch_media(query)
                self.assertEqual(handler.status, 404, handler.body)
                self.assertNotIn(secret, handler.body)
                self.assertNotIn(legit, handler.body)
            finally:
                parent = leaf.parent
                if parent.is_symlink():
                    parent.unlink()
                moved = parent.with_name(parent.name + "-moved")
                if moved.exists() and not parent.exists():
                    os.rename(moved, parent)

        outside_cases = (
            ("report.xlsx", b"PK\x03\x04office-legit", b"FORBIDDEN-OFFICE-OTHER"),
            ("sample.csv", b"name,value\nlegit,1\n", b"FORBIDDEN-CSV-OTHER"),
        )
        for name, legit, secret in outside_cases:
            for kind in ("leaf", "parent"):
                with self.subTest(where="token", name=name, kind=kind):
                    with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
                        hermes_home = pathlib.Path(home) / ".hermes"
                        hermes_home.mkdir(parents=True)
                        ws = hermes_home / "workspace"
                        ws.mkdir()
                        good = pathlib.Path(outside) / f"good-{kind}"
                        evil = pathlib.Path(outside) / f"evil-{kind}"
                        good.mkdir()
                        evil.mkdir()
                        leaf = good / name
                        leaf.write_bytes(legit)
                        secret_file = evil / name
                        secret_file.write_bytes(secret)
                        session = SimpleNamespace(
                            messages=[{"role": "assistant", "content": f"**MEDIA:{leaf}**"}]
                        )
                        _assert_swap(
                            leaf, evil if kind == "parent" else secret_file,
                            legit, secret, kind,
                            session=session, hermes_home=hermes_home, ws=ws,
                        )

        for kind in ("leaf", "parent"):
            with self.subTest(where="workspace", name="shot.png", kind=kind):
                with tempfile.TemporaryDirectory() as home:
                    hermes_home = pathlib.Path(home) / ".hermes"
                    hermes_home.mkdir(parents=True)
                    ws = hermes_home / "workspace"
                    ws.mkdir()
                    good = ws / f"good-{kind}"
                    evil = ws / f"evil-{kind}"
                    good.mkdir()
                    evil.mkdir()
                    legit = b"PNG-LEGIT-BYTES"
                    secret = b"PNG-SWAPPED-BYTES"
                    leaf = good / "shot.png"
                    leaf.write_bytes(legit)
                    (evil / "shot.png").write_bytes(secret)
                    _assert_swap(
                        leaf, evil if kind == "parent" else evil / "shot.png",
                        legit, secret, kind,
                        session=None, hermes_home=hermes_home, ws=ws,
                    )

        with self.subTest(where="search-only", name="shot.png", kind="leaf"):
            with tempfile.TemporaryDirectory() as home:
                hermes_home = pathlib.Path(home) / ".hermes"
                hermes_home.mkdir(parents=True)
                ws = hermes_home / "workspace"
                ws.mkdir()
                parent = ws / "enter-only"
                parent.mkdir()
                legit = b"PNG-LEGIT-BYTES"
                secret = b"PNG-SWAPPED-BYTES"
                leaf = parent / "shot.png"
                leaf.write_bytes(legit)
                secret_file = ws / "other.png"
                secret_file.write_bytes(secret)
                parent.chmod(0o311)
                try:
                    _assert_swap(
                        leaf, secret_file, legit, secret, "leaf",
                        session=None, hermes_home=hermes_home, ws=ws,
                    )
                finally:
                    parent.chmod(0o755)

    def test_handle_media_unreadable_leaf_returns_403(self):
        """A file the server cannot read is 403, not 404 and not 500."""
        _skip_without_posix_modes(self)
        from api import routes

        def _deny(path, *, session, hermes_home, ws, query_path):
            path.chmod(0o000)
            try:
                with _patched_media(routes, hermes_home, ws, session):
                    query = "path=" + urllib.parse.quote(str(query_path))
                    if session is not None:
                        query += "&session_id=s-media"
                    return _dispatch_media(query)
            finally:
                path.chmod(0o644)

        payload = b"UNREADABLE-LEAF-BYTES"
        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            shot = ws / "shot.png"
            shot.write_bytes(payload)
            handler = _deny(shot, session=None, hermes_home=hermes_home, ws=ws, query_path=shot)
            self.assertEqual(handler.status, 403, handler.body)
            self.assertNotIn(payload, handler.body)

            parent = ws / "enter-only"
            parent.mkdir()
            nested = parent / "nested.png"
            nested.write_bytes(payload)
            nested.chmod(0o000)
            parent.chmod(0o311)
            try:
                with _patched_media(routes, hermes_home, ws):
                    handler = _dispatch_media("path=" + urllib.parse.quote(str(nested)))
                self.assertEqual(handler.status, 403, handler.body)
                self.assertNotIn(payload, handler.body)
            finally:
                parent.chmod(0o755)
                nested.chmod(0o644)

        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            office = pathlib.Path(outside) / "report.xlsx"
            office.write_bytes(payload)
            session = SimpleNamespace(
                messages=[{"role": "assistant", "content": f"**MEDIA:{office}**"}]
            )
            handler = _deny(
                office, session=session, hermes_home=hermes_home, ws=ws,
                query_path=office.resolve(),
            )
            self.assertEqual(handler.status, 403, handler.body)
            self.assertNotIn(payload, handler.body)

    def test_handle_media_without_opath_falls_back_only_for_search_permission(self):
        """macOS/BSD have no O_PATH. A search-only parent still serves.

        The walk stays in place for symlink swaps: those are not permission
        errors, so the plain-open fallback must not follow them.
        """
        _skip_without_posix_modes(self, "POSIX directory modes")
        from api import routes

        payload = b"PNG-FALLBACK-BYTES"
        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            parent = ws / "enter-only"
            parent.mkdir()
            shot = parent / "shot.png"
            shot.write_bytes(payload)
            parent.chmod(0o311)
            try:
                with _patched_media(routes, hermes_home, ws), \
                     mock.patch("api.workspace._O_PATH", 0):
                    handler = _dispatch_media("path=" + urllib.parse.quote(str(shot)))
                self.assertEqual(handler.status, 200, handler.body)
                self.assertIn(payload, handler.body)
            finally:
                parent.chmod(0o755)

            secret = b"PNG-FALLBACK-SECRET"
            other = ws / "other.png"
            other.write_bytes(secret)
            leaf = ws / "shot.png"
            leaf.write_bytes(payload)
            real_open = routes._open_file_read_fd

            def _swap_leaf(target, anchor_root=None):
                if os.path.normpath(str(target)) == os.path.normpath(str(leaf.resolve())):
                    leaf.unlink()
                    leaf.symlink_to(other)
                return real_open(target, anchor_root)

            with _patched_media(routes, hermes_home, ws), \
                 mock.patch("api.workspace._O_PATH", 0), \
                 mock.patch.object(routes, "_open_file_read_fd", side_effect=_swap_leaf):
                handler = _dispatch_media("path=" + urllib.parse.quote(str(leaf.resolve())))
            self.assertEqual(handler.status, 404, handler.body)
            self.assertNotIn(secret, handler.body)
            self.assertNotIn(payload, handler.body)

            good = ws / "good"
            evil = ws / "evil"
            good.mkdir()
            evil.mkdir()
            (good / "shot.png").write_bytes(payload)
            (evil / "shot.png").write_bytes(secret)
            resolved = (good / "shot.png").resolve()

            def _swap_parent(target, anchor_root=None):
                if os.path.normpath(str(target)) == os.path.normpath(str(resolved)):
                    moved = good.with_name("good-moved")
                    os.rename(good, moved)
                    os.symlink(evil, good, target_is_directory=True)
                return real_open(target, anchor_root)

            try:
                with _patched_media(routes, hermes_home, ws), \
                     mock.patch("api.workspace._O_PATH", 0), \
                     mock.patch.object(routes, "_open_file_read_fd", side_effect=_swap_parent):
                    handler = _dispatch_media("path=" + urllib.parse.quote(str(resolved)))
                self.assertEqual(handler.status, 404, handler.body)
                self.assertNotIn(secret, handler.body)
                self.assertNotIn(payload, handler.body)
            finally:
                if good.is_symlink():
                    good.unlink()
                moved = ws / "good-moved"
                if moved.exists() and not good.exists():
                    os.rename(moved, good)

    def test_handle_media_session_authorizes_safe_text_artifacts_outside_roots(self):
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.headers[k.lower()] = v
            def end_headers(self):
                pass
            class _W:
                def __init__(self, owner):
                    self.owner = owner
                def write(self, b):
                    self.owner.body += b
                def flush(self):
                    pass
            @property
            def wfile(self):
                return self._W(self)

        cases = {
            "report.html": ("<h1>Report</h1>", "text/html"),
            "sample.csv": ("name,value\nalpha,1\n", "text/csv"),
            "sample.diff": ("--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n", "text/x-diff"),
            "sample.patch": ("--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n", "text/x-diff"),
            "board.excalidraw": (
                '{"type":"excalidraw","version":2,"elements":[],"appState":{},"files":{}}',
                "application/vnd.excalidraw+json",
            ),
        }
        with tempfile.TemporaryDirectory() as home, _outside_allowed_roots_dir() as outside:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            outside_root = pathlib.Path(outside)
            files = []
            for name, (content, _mime) in cases.items():
                target = outside_root / name
                target.write_text(content, encoding="utf-8")
                files.append(target)
            session = SimpleNamespace(
                messages=[
                    {
                        "role": "assistant",
                        "content": "\n".join(f"MEDIA:{target}" for target in files),
                    }
                ]
            )

            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                 mock.patch.object(routes, "get_session", return_value=session), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False):
                for target in files:
                    for role in ("assistant", "tool", "user", "system", "developer", "", "unknown", None, "missing"):
                        message = {"content": "\n".join(f"MEDIA:{item}" for item in files)}
                        if role != "missing":
                            message["role"] = role
                        session.messages = [message]
                        handler = _Handler()
                        routes._handle_media(
                            handler,
                            SimpleNamespace(
                                query=(
                                    f"path={urllib.parse.quote(str(target.resolve()))}"
                                    "&session_id=s-media&inline=1"
                                ),
                                path="/api/media",
                            ),
                        )
                        with self.subTest(suffix=target.suffix, role=role):
                            if role in {"assistant", "tool"}:
                                self.assertEqual(handler.status, 200)
                                self.assertIn(cases[target.name][1], handler.headers.get("content-type", ""))
                                self.assertIn(cases[target.name][0].encode("utf-8"), handler.body)
                                if target.suffix != ".html":
                                    self.assertIn("attachment", handler.headers.get("content-disposition", ""))
                                self.assertEqual(handler.headers.get("x-content-type-options"), "nosniff")
                            else:
                                self.assertEqual(handler.status, 403)
                                self.assertNotIn(cases[target.name][0].encode("utf-8"), handler.body)

                    denied = _Handler()
                    routes._handle_media(
                        denied,
                        SimpleNamespace(
                            query=f"path={urllib.parse.quote(str(target.resolve()))}&inline=1",
                            path="/api/media",
                        ),
                    )
                    with self.subTest(suffix=target.suffix, mode="without_session"):
                        self.assertEqual(denied.status, 403)

    def test_handle_media_hard_deny_beats_session_token_grant(self):
        """#3234 x session tokens: the state/secret deny guard must run BEFORE
        the session-token grant, so a session whose transcript mentions a
        hard-denied file (attacker-influenced agent output can do exactly
        that) still gets 403 even with the owning session_id attached.

        Uses a .csv inside the state sessions/ subdir so that, were the deny
        guard ordered after the grant, the request WOULD succeed: the path is
        within an allowed root, the MIME is session-grantable, and the token
        mentions the exact path.
        """
        from api import routes

        class _Handler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.headers[k.lower()] = v
            def end_headers(self):
                pass
            class _W:
                def __init__(self, owner):
                    self.owner = owner
                def write(self, b):
                    self.owner.body += b
                def flush(self):
                    pass
            @property
            def wfile(self):
                return self._W(self)

        with tempfile.TemporaryDirectory() as home:
            hermes_home = pathlib.Path(home) / ".hermes"
            hermes_home.mkdir(parents=True)
            ws = hermes_home / "workspace"
            ws.mkdir()
            # deny-by-subdir with a session-grantable MIME (text/csv)
            sess_dir = hermes_home / "sessions"
            sess_dir.mkdir()
            state_csv = sess_dir / "report.csv"
            state_csv.write_text("name,value\nalpha,1\n", encoding="utf-8")
            # deny-by-filename
            settings = hermes_home / "settings.json"
            settings.write_text('{"secret":"value"}', encoding="utf-8")
            session = SimpleNamespace(
                messages=[
                    {
                        "role": "assistant",
                        "content": f"MEDIA:{state_csv}\nMEDIA:{settings}",
                    }
                ]
            )
            with mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home), "MEDIA_ALLOWED_ROOTS": ""}), \
                 mock.patch.object(routes, "get_last_workspace", lambda: str(ws)), \
                 mock.patch.object(routes, "get_session", return_value=session), \
                 mock.patch("api.auth.is_auth_enabled", lambda: False):
                for target in (state_csv, settings):
                    handler = _Handler()
                    routes._handle_media(
                        handler,
                        SimpleNamespace(
                            query=(
                                f"path={urllib.parse.quote(str(target.resolve()))}"
                                "&session_id=s-media&inline=1"
                            ),
                            path="/api/media",
                        ),
                    )
                    with self.subTest(name=target.name):
                        self.assertEqual(handler.status, 403)
                        self.assertNotIn(b"alpha", handler.body)
                        self.assertNotIn(b"secret", handler.body)


# ── Integration tests: live server on TEST_PORT ───────────────────────────────
# No collection-time skip guard — conftest.py starts the server via its
# autouse session fixture BEFORE tests run.  A collection-time check always
# sees no server and turns every test into a skip.  Instead we assert
# reachability inside setUp() so failures are loud errors, not silent skips.


class TestMediaEndpointIntegration(unittest.TestCase):

    def setUp(self):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=5)
        except Exception as exc:
            self.fail(f"Test server at {BASE} is not reachable: {exc}")

    def _get(self, path, headers=None):
        req = urllib.request.Request(BASE + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read(), r.status, r.headers
        except urllib.error.HTTPError as e:
            return e.read(), e.code, e.headers

    def test_no_path_returns_400(self):
        _, status, _ = self._get("/api/media")
        self.assertEqual(status, 400)

    def test_nonexistent_file_returns_404(self):
        missing = _media_fixture_dir() / "__hermes_nonexistent_12345.png"
        _, status, _ = self._get(
            "/api/media?path=" + urllib.parse.quote(str(missing))
        )
        self.assertEqual(status, 404)

    def test_path_outside_allowed_root_rejected(self):
        # /etc/passwd is outside allowed roots
        _, status, _ = self._get("/api/media?path=/etc/passwd")
        self.assertIn(status, {403, 404})

    def test_valid_png_served_with_image_mime(self):
        """Create a 1-pixel PNG in the isolated test workspace and verify it serves."""
        # Minimal valid 1x1 transparent PNG (67 bytes)
        png_bytes = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00'
            b'\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        with tempfile.NamedTemporaryFile(
            suffix=".png", prefix="hermes_test_", dir=_media_fixture_dir(), delete=False
        ) as f:
            f.write(png_bytes)
            tmp_path = f.name
        try:
            body, status, headers = self._get(
                f"/api/media?path={urllib.parse.quote(tmp_path)}"
            )
            self.assertEqual(status, 200, f"Expected 200, got {status}")
            ct = headers.get("Content-Type", "")
            self.assertIn("image/png", ct, f"Expected image/png, got {ct}")
            self.assertEqual(body, png_bytes)
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_audio_media_endpoint_inline_and_range(self):
        """MEDIA: audio paths stream inline and support byte ranges for playback."""
        audio_bytes = b"RIFF" + (b"\x00" * 256)
        with tempfile.NamedTemporaryFile(
            suffix=".wav", prefix="hermes_test_", dir=_media_fixture_dir(), delete=False
        ) as f:
            f.write(audio_bytes)
            tmp_path = f.name
        try:
            encoded = urllib.parse.quote(tmp_path)
            body, status, headers = self._get(f"/api/media?path={encoded}&inline=1")
            self.assertEqual(status, 200)
            self.assertIn("audio/wav", headers.get("Content-Type", ""))
            self.assertIn("inline", headers.get("Content-Disposition", ""))
            self.assertEqual(headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(body, audio_bytes)

            body, status, headers = self._get(
                f"/api/media?path={encoded}&inline=1",
                headers={"Range": "bytes=0-3"},
            )
            self.assertEqual(status, 206)
            self.assertEqual(body, b"RIFF")
            self.assertEqual(headers.get("Content-Range"), f"bytes 0-3/{len(audio_bytes)}")
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_html_media_endpoint_inline_requires_csp_sandbox(self):
        """HTML opens inline only when requested and always carries CSP sandbox."""
        html_bytes = b"<!doctype html><title>Hermes</title><script>window.ok=1</script>"
        with tempfile.NamedTemporaryFile(
            suffix=".html", prefix="hermes_test_", dir=_media_fixture_dir(), delete=False
        ) as f:
            f.write(html_bytes)
            tmp_path = f.name
        try:
            encoded = urllib.parse.quote(tmp_path)

            body, status, headers = self._get(f"/api/media?path={encoded}")
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers.get("Content-Type", ""))
            self.assertIn("attachment", headers.get("Content-Disposition", ""))
            self.assertIn("DENY", headers.get_all("X-Frame-Options", []))
            self.assertFalse(
                any("sandbox allow-scripts" == h for h in headers.get_all("Content-Security-Policy", []))
            )
            self.assertEqual(body, html_bytes)
            # HTML responses must use no-store to prevent stale preview on
            # re-send of the same MEDIA: link (attachment branch).
            self.assertEqual(
                headers.get("Cache-Control"), "no-store",
                "HTML attachment must use Cache-Control: no-store"
            )

            body, status, headers = self._get(f"/api/media?path={encoded}&inline=1")
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers.get("Content-Type", ""))
            self.assertIn("inline", headers.get("Content-Disposition", ""))
            self.assertEqual(headers.get_all("X-Frame-Options", []), [])
            self.assertTrue(
                any("sandbox allow-scripts" == h for h in headers.get_all("Content-Security-Policy", []))
            )
            self.assertEqual(body, html_bytes)
            # Inline HTML preview must also use no-store (inline branch).
            self.assertEqual(
                headers.get("Cache-Control"), "no-store",
                "Inline HTML preview must use Cache-Control: no-store"
            )
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_path_traversal_rejected(self):
        _, status, _ = self._get(
            "/api/media?path=" + urllib.parse.quote("/tmp/../../etc/passwd")
        )
        self.assertIn(status, {403, 404})

    def test_webui_state_secret_files_denied(self):
        """#3234: /api/media must hard-deny WebUI state/secret files even though
        they live under an allowed root (the whole Hermes home is allowed).

        An authenticated session rendering attacker-influenced agent output that
        emits a file://  or MEDIA: link to settings.json / state.db / auth.json
        must NOT be able to fetch it through /api/media.
        """
        state_dir = pathlib.Path(TEST_STATE_DIR)
        state_dir.mkdir(parents=True, exist_ok=True)
        # settings.json by name (deny-by-filename)
        settings = state_dir / "settings.json"
        settings.write_text('{"secret":"value"}', encoding="utf-8")
        try:
            _, status, _ = self._get(
                "/api/media?path=" + urllib.parse.quote(str(settings.resolve()))
            )
            self.assertEqual(
                status, 403,
                f"settings.json under the state dir must be denied, got {status}",
            )
        finally:
            settings.unlink(missing_ok=True)

        # a file inside the sessions/ state subdir (deny-by-dir)
        sess_dir = state_dir / "sessions"
        sess_dir.mkdir(parents=True, exist_ok=True)
        sess_file = sess_dir / "abc123.json"
        sess_file.write_text('{"messages":[]}', encoding="utf-8")
        try:
            _, status, _ = self._get(
                "/api/media?path=" + urllib.parse.quote(str(sess_file.resolve()))
            )
            self.assertEqual(
                status, 403,
                f"files under the sessions/ state subdir must be denied, got {status}",
            )
        finally:
            sess_file.unlink(missing_ok=True)

    def test_deny_list_does_not_overblock_active_workspace_media(self):
        """#3234 follow-up: workspace media with a sensitive-looking basename must
        still serve when it lives under the active workspace carve-out.
        """
        png_bytes = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00'
            b'\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        # A test-workspace artifact whose stem collides with a denied basename
        # must still serve because the active workspace carve-out allows
        # legitimate user media even when the test workspace lives under
        # TEST_STATE_DIR.
        with tempfile.NamedTemporaryFile(
            suffix=".png",
            prefix="settings_artifact_",
            dir=_media_fixture_dir(),
            delete=False,
        ) as f:
            f.write(png_bytes)
            tmp_path = f.name
        try:
            body, status, headers = self._get(
                f"/api/media?path={urllib.parse.quote(tmp_path)}"
            )
            self.assertEqual(
                status, 200,
                f"a test-workspace PNG under the active workspace must serve, got {status}",
            )
            self.assertIn("image/png", headers.get("Content-Type", ""))
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_ts_artifact_served_as_text_plain_with_attachment(self):
        """.ts file via /api/media must have text/plain Content-Type,
        Content-Disposition: attachment, and X-Content-Type-Options: nosniff.
        Regression for PR #6372 — ensures narrow MIME_MAP fix is live."""
        ts_bytes = b"const x: number = 42;\nconsole.log(x);\n"
        with tempfile.NamedTemporaryFile(
            suffix=".ts", prefix="hermes_test_", dir=_media_fixture_dir(), delete=False
        ) as f:
            f.write(ts_bytes)
            tmp_path = f.name
        try:
            body, status, headers = self._get(
                f"/api/media?path={urllib.parse.quote(tmp_path)}"
            )
            self.assertEqual(status, 200)
            ct = headers.get("Content-Type", "")
            self.assertIn(
                "text/plain", ct,
                f"Expected text/plain Content-Type for .ts, got {ct}",
            )
            self.assertNotIn(
                "text/javascript", ct,
                f".ts must NOT be served as text/javascript, got {ct}",
            )
            disp = headers.get("Content-Disposition", "")
            self.assertIn(
                "attachment", disp,
                f"Expected attachment Content-Disposition for .ts, got {disp}",
            )
            self.assertEqual(
                headers.get("X-Content-Type-Options"),
                "nosniff",
                "X-Content-Type-Options: nosniff must be set on media responses",
            )
            self.assertEqual(body, ts_bytes)
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_tsx_artifact_served_as_text_plain_with_attachment(self):
        """.tsx file via /api/media must also have text/plain Content-Type
        and attachment disposition. Regression for PR #6372."""
        tsx_bytes = b"const App: React.FC = () => <div>Hello</div>;\n"
        with tempfile.NamedTemporaryFile(
            suffix=".tsx", prefix="hermes_test_", dir=_media_fixture_dir(), delete=False
        ) as f:
            f.write(tsx_bytes)
            tmp_path = f.name
        try:
            body, status, headers = self._get(
                f"/api/media?path={urllib.parse.quote(tmp_path)}"
            )
            self.assertEqual(status, 200)
            ct = headers.get("Content-Type", "")
            self.assertIn(
                "text/plain", ct,
                f"Expected text/plain Content-Type for .tsx, got {ct}",
            )
            self.assertNotIn(
                "text/javascript", ct,
                f".tsx must NOT be served as text/javascript, got {ct}",
            )
            disp = headers.get("Content-Disposition", "")
            self.assertIn(
                "attachment", disp,
                f"Expected attachment Content-Disposition for .tsx, got {disp}",
            )
            self.assertEqual(
                headers.get("X-Content-Type-Options"),
                "nosniff",
            )
            self.assertEqual(body, tsx_bytes)
        finally:
            pathlib.Path(tmp_path).unlink(missing_ok=True)

    def test_file_raw_js_not_served_as_inline_executable(self):
        """.js files served via /api/file/raw must NOT get text/javascript
        Content-Type — they should fall through to application/octet-stream
        since MIME_MAP intentionally omits .js. Regression for PR #6372."""
        # Create a session so we can use /api/file/raw
        try:
            req = urllib.request.Request(
                BASE + "/api/session/new",
                data=b"{}",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                sess_data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            sess_data = json.loads(e.read())
            self.fail(f"Cannot create test session: {sess_data}")
        sid = sess_data.get("session_id") or sess_data.get("session", {}).get("session_id", "")
        self.assertTrue(sid, f"No session_id in response: {sess_data}")
        ws = pathlib.Path(
            sess_data.get("workspace") or sess_data.get("session", {}).get("workspace", "")
        )
        self.assertTrue(str(ws), f"No workspace in response: {sess_data}")

        js_bytes = b"const x = 1;\n"
        js_file = ws / "exploit_test.js"
        try:
            js_file.write_bytes(js_bytes)

            encoded = urllib.parse.quote("exploit_test.js")
            body, status, headers = self._get(
                f"/api/file/raw?session_id={sid}&path={encoded}"
            )
            self.assertEqual(status, 200)
            ct = headers.get("Content-Type", "")
            self.assertNotIn(
                "text/javascript", ct,
                f".js via /api/file/raw must NOT be text/javascript, got {ct}",
            )
            # Without a .js MIME_MAP entry, it falls back to application/octet-stream
            self.assertEqual(
                ct, "application/octet-stream",
                f"Expected application/octet-stream for unmapped .js, got {ct}",
            )
            self.assertEqual(body, js_bytes)
        finally:
            js_file.unlink(missing_ok=True)

    def test_health_check_still_works(self):
        """Sanity: server is up and /health works."""
        body, status, _ = self._get("/health")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["status"], "ok")
