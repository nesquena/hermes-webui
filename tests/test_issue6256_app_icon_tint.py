"""Acceptance spec for the app-icon tint setting (issue #6256 / PR #6266).

The original PR branch (`feat/6256-icon-tint`) is based on a July 2026 master
and conflicts with current master.  This spec pins the behaviour of the port
plus the four gaps requested in the maintainer re-review of 2026-12-10
(manifest must keep raster/shortcut icons, guarded favicon route, monotonic
edit guard + boot hydration, and the narrow SVG-only link selector).

Written before the implementation dispatch: the production code must satisfy
these tests unchanged.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from tests.js_source_extract import extract_function


ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
I18N_JS = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.sent_headers = []
        self.body = bytearray()
        self.headers = {}
        self.wfile = self

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent_headers.append((name, value))

    def end_headers(self):
        pass

    def write(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.body.extend(data)

    def header(self, name):
        for key, value in self.sent_headers:
            if key.lower() == name.lower():
                return value
        return None


def _get(path):
    from api.routes import handle_get

    handler = _FakeHandler()
    handle_get(handler, urlparse(f"http://example.com{path}"))
    return handler


def _run_node(script: str) -> str:
    if NODE is None:
        pytest.skip("node not available")
    result = subprocess.run(
        [NODE, "-"],
        input=script,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        "node harness failed:\n--- stdout ---\n"
        f"{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    return result.stdout


_BOOT_SEQ = re.compile(r"let\s+_iconTintEditSeq\s*=\s*0;")


def _boot_icon_tint_source() -> str:
    match = _BOOT_SEQ.search(BOOT_JS)
    assert match, "static/boot.js must declare let _iconTintEditSeq=0;"
    parts = [match.group(0)]
    for name in ("_normalizeIconTint", "_applyIconTint", "_pickIconTint"):
        parts.append(extract_function(BOOT_JS, name))
    return "\n".join(parts)


_LINKS_PRELUDE = r"""
const assert = require('assert');
const store = Object.create(null);
globalThis.localStorage = {
  getItem(key){ return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null; },
  setItem(key, value){ store[key] = String(value); },
  removeItem(key){ delete store[key]; },
};
globalThis._writeSettingsStorageMirror = function(key, value){
  localStorage.setItem(key, String(value));
  return true;
};
const els = Object.create(null);
globalThis.$ = function(id){
  if(!els[id]) els[id] = { id, value: '', checked: false, style: {}, dataset: {}, classList: { toggle(){}, add(){}, remove(){}, contains(){ return false; } } };
  return els[id];
};
let _scheduleCalls = 0;
globalThis._scheduleAppearanceAutosave = function(){ _scheduleCalls += 1; };
const links = [
  { rel: 'icon', type: 'image/svg+xml', sizes: 'any', href: 'static/favicon.svg' },
  { rel: 'icon', type: 'image/png', sizes: '32x32', href: 'static/favicon-32.png' },
  { rel: 'shortcut icon', href: 'static/favicon.ico' },
  { rel: 'apple-touch-icon', sizes: '512x512', href: 'static/apple-touch-icon.png' },
];
function attrMatch(link, expr){
  const m = /^(\w+)(?:([~*^$]?=)"([^"]*)")?$/.exec(expr);
  if(!m) return false;
  const name = m[1], op = m[2], val = m[3];
  const actual = link[name];
  if(op === undefined) return actual !== undefined;
  if(op === '=') return actual === val;
  if(op === '~=') return String(actual || '').split(/\s+/).includes(val);
  if(op === '*=') return String(actual || '').includes(val);
  return false;
}
globalThis.document = {
  querySelectorAll(selector){
    if(!/^link/.test(selector)) return [];
    return links.filter((link) => {
      let rest = selector.slice(4);
      let negated = false;
      rest = rest.replace(/:not\(\[([^\]]*)\]\)/g, (_, expr) => {
        if(attrMatch(link, expr)) negated = true;
        return '';
      });
      if(negated) return false;
      const attrs = [...rest.matchAll(/\[([^\]]*)\]/g)].map((m) => m[1]);
      return attrs.every((expr) => attrMatch(link, expr));
    });
  },
};
"""


# ── api/config.py ──────────────────────────────────────────────────────────


def test_icon_tint_is_a_validated_uppercased_setting(tmp_path, monkeypatch):
    from api import config

    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    assert config._SETTINGS_DEFAULTS["icon_tint"] == "#08EBF1"

    saved = config.save_settings({"icon_tint": "#e5484d"})
    assert saved["icon_tint"] == "#E5484D"

    saved = config.save_settings({"icon_tint": "red; background: url(evil)"})
    assert saved["icon_tint"] == "#E5484D"

    saved = config.save_settings({"icon_tint": "#12345"})
    assert saved["icon_tint"] == "#E5484D"


def test_icon_tint_load_normalises_a_malformed_stored_value(tmp_path, monkeypatch):
    from api import config

    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    config.SETTINGS_FILE.write_text(
        json.dumps({"icon_tint": "<svg onload=alert(1)>"}), encoding="utf-8"
    )
    assert config.load_settings()["icon_tint"] == "#08EBF1"

    config.SETTINGS_FILE.write_text(json.dumps({"icon_tint": "#abcdef"}), encoding="utf-8")
    assert config.load_settings()["icon_tint"] == "#ABCDEF"


# ── api/routes.py ──────────────────────────────────────────────────────────


def test_tinted_favicon_serves_requested_colour_without_settings_read(monkeypatch):
    from api import routes

    called = False

    def _fail():
        nonlocal called
        called = True
        raise AssertionError("load_settings must not run for an explicit tint query")

    monkeypatch.setattr(routes, "load_settings", _fail)
    handler = _get("/static/favicon.svg?tint=E5484D")

    assert not called
    assert handler.status == 200
    assert handler.header("Content-Type").startswith("image/svg+xml")
    assert handler.header("Cache-Control") == "no-store"
    assert "#E5484D" in bytes(handler.body).decode("utf-8")

    session_handler = _get("/session/static/favicon.svg?tint=7C3AED")
    assert session_handler.status == 200
    assert "#7C3AED" in bytes(session_handler.body).decode("utf-8")


def test_favicon_without_query_uses_the_saved_icon_tint(monkeypatch):
    from api import routes

    monkeypatch.setattr(routes, "load_settings", lambda: {"icon_tint": "#ABCDEF"})
    handler = _get("/static/favicon.svg")
    assert handler.status == 200
    assert "#ABCDEF" in bytes(handler.body).decode("utf-8")


def test_default_gradient_end_colour_follows_requested_tint():
    handler = _get("/static/favicon.svg?tint=3889FD")
    svg = bytes(handler.body).decode("utf-8")

    assert handler.status == 200
    assert svg.count('stop-color="#3889FD"') == 1
    assert svg.count('stop-color="#2760B1"') == 1


def test_missing_or_directory_favicon_returns_404_and_real_file_still_tints(
    tmp_path, monkeypatch
):
    from api import routes

    monkeypatch.setattr(routes.api_config, "get_static_root", lambda: tmp_path)
    missing = _get("/static/favicon.svg")
    assert missing.status == 404
    assert json.loads(bytes(missing.body).decode("utf-8")) == {"error": "not found"}

    (tmp_path / "favicon.svg").mkdir()
    directory = _get("/static/favicon.svg")
    assert directory.status == 404
    assert json.loads(bytes(directory.body).decode("utf-8")) == {"error": "not found"}

    (tmp_path / "favicon.svg").rmdir()
    (tmp_path / "favicon.svg").write_text(
        '<svg><defs><linearGradient><stop stop-color="#08EBF1"/>'
        '<stop stop-color="#3889FD"/></linearGradient></defs></svg>',
        encoding="utf-8",
    )
    ok = _get("/static/favicon.svg?tint=112233")
    assert ok.status == 200
    assert "#112233" in bytes(ok.body).decode("utf-8")


def test_manifest_tints_only_the_scalable_svg_and_keeps_png_shortcuts(monkeypatch):
    from api import routes

    monkeypatch.setattr(routes, "load_settings", lambda: {"icon_tint": "#E5484D"})
    handler = _get("/manifest.json")
    manifest = json.loads(bytes(handler.body).decode("utf-8"))

    assert handler.status == 200
    svg_icons = [i for i in manifest["icons"] if i.get("type") == "image/svg+xml"]
    assert len(svg_icons) == 1
    assert svg_icons[0]["src"] == "static/favicon.svg?tint=E5484D"
    assert svg_icons[0]["sizes"] == "any"

    png_icons = [i for i in manifest["icons"] if i.get("type") == "image/png"]
    assert [i["src"] for i in png_icons] == [
        "static/favicon-32.png",
        "static/favicon-192.png",
        "static/favicon-512.png",
    ]
    assert manifest["shortcuts"][0]["icons"][0] == {
        "src": "static/favicon-192.png",
        "sizes": "192x192",
        "type": "image/png",
    }


def test_manifest_without_svg_icons_is_served_byte_identical(tmp_path, monkeypatch):
    from api import routes

    static_root = tmp_path / "static"
    static_root.mkdir()
    payload = json.dumps({"name": "temp", "display": "standalone"}).encode("utf-8")
    (static_root / "manifest.json").write_bytes(payload)
    monkeypatch.setattr(routes.api_config, "get_static_root", lambda: static_root)
    monkeypatch.setattr(routes, "load_settings", lambda: {"icon_tint": "#E5484D"})

    handler = _get("/manifest.json")

    assert handler.status == 200
    assert bytes(handler.body) == payload


def test_tinted_icon_routes_remain_public_when_auth_is_enabled(monkeypatch):
    from api.auth import _invalidate_password_hash_cache, check_auth

    monkeypatch.setenv("HERMES_WEBUI_PASSWORD", "test-password")
    _invalidate_password_hash_cache()
    try:
        assert (
            check_auth(
                _FakeHandler(),
                SimpleNamespace(path="/static/favicon.svg", query="tint=E5484D"),
            )
            is True
        )
        assert (
            check_auth(
                _FakeHandler(),
                SimpleNamespace(
                    path="/session/static/favicon.svg", query="tint=E5484D"
                ),
            )
            is True
        )
    finally:
        monkeypatch.delenv("HERMES_WEBUI_PASSWORD", raising=False)
        _invalidate_password_hash_cache()


# ── static/boot.js ─────────────────────────────────────────────────────────


def test_apply_icon_tint_preserves_png_ico_and_apple_touch_links():
    script = _LINKS_PRELUDE + "\n" + _boot_icon_tint_source() + r"""
_applyIconTint('#e5484d');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=E5484D');
assert.strictEqual(links[1].href, 'static/favicon-32.png');
assert.strictEqual(links[1].type, 'image/png');
assert.strictEqual(links[2].href, 'static/favicon.ico');
assert.strictEqual(links[3].href, 'static/apple-touch-icon.png');
console.log('OK');
"""
    _run_node(script)


def test_pick_icon_tint_bumps_sequence_and_schedules_autosave():
    script = _LINKS_PRELUDE + "\n" + _boot_icon_tint_source() + r"""
_pickIconTint('#aabbcc');
assert.strictEqual(_iconTintEditSeq, 1);
assert.strictEqual(store['hermes-icon-tint'], '#AABBCC');
assert.strictEqual(els.settingsIconTint.value, '#AABBCC');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=AABBCC');
assert.ok(_scheduleCalls >= 1, '_pickIconTint must schedule the appearance autosave');
_pickIconTint('not-a-colour');
assert.strictEqual(_iconTintEditSeq, 2);
assert.strictEqual(store['hermes-icon-tint'], '#08EBF1');
console.log('OK');
"""
    _run_node(script)


# ── static/panels.js ───────────────────────────────────────────────────────


def _panels_server_tint_fn() -> str:
    return extract_function(PANELS_JS, "_applyServerIconTint")


def _panels_autosave_fn() -> str:
    return extract_function(
        PANELS_JS, "_autosaveAppearanceSettings", prefix="async function"
    )


def test_stale_server_icon_tint_response_is_rejected_after_a_newer_pick():
    script = (
        _LINKS_PRELUDE
        + "\n"
        + _boot_icon_tint_source()
        + "\n"
        + _panels_server_tint_fn()
        + r"""
assert.strictEqual(_applyServerIconTint('#111111', 0), true);
assert.strictEqual(store['hermes-icon-tint'], '#111111');
_pickIconTint('#222222');
assert.strictEqual(_iconTintEditSeq, 1);
assert.strictEqual(_applyServerIconTint('#111111', 0), false);
assert.strictEqual(store['hermes-icon-tint'], '#222222');
assert.strictEqual(els.settingsIconTint.value, '#222222');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=222222');
assert.strictEqual(_applyServerIconTint('#333333', 1), true);
assert.strictEqual(store['hermes-icon-tint'], '#333333');
assert.strictEqual(els.settingsIconTint.value, '#333333');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=333333');
console.log('OK');
"""
    )
    _run_node(script)


def test_autosave_response_cannot_revert_a_newer_icon_tint_pick():
    script = (
        _LINKS_PRELUDE
        + "\n"
        + _boot_icon_tint_source()
        + "\n"
        + _panels_server_tint_fn()
        + "\n"
        + _panels_autosave_fn()
        + r"""
let _settingsAppearanceAutosaveRetryPayload = null;
const window = {};
function _rememberAppearanceSaved(payload){}
function _syncChatActivityDisplayModeControl(){}
function _syncTransparentEventTimestampsControl(){}
function _applySessionNavigationPrefs(){}
function _persistAutoScrollFollow(){}
function _applyStructuredCodeViewSettings(){}
function _syncStructuredCodeLinesEnabled(){}
function _ensureComposerControlVisibilityState(){}
function _setComposerControlOrder(order){ return order; }
function _renderComposerControlChips(){}
function _renderComposerSituationalControlChips(){}
function _applyComposerFooterVisibilitySettings(){}
function _setAppearanceAutosaveStatus(){}
const deferred = [];
function _enqueueSettingsPost(){ return new Promise((resolve) => { deferred.push(resolve); }); }
(async () => {
  const first = _autosaveAppearanceSettings({ icon_tint: '#111111' });
  _pickIconTint('#222222');
  assert.strictEqual(_iconTintEditSeq, 1);
  assert.strictEqual(deferred.length, 1);
  deferred.shift()({ icon_tint: '#111111' });
  await first;
  assert.strictEqual(store['hermes-icon-tint'], '#222222', 'stale autosave response must not overwrite a newer pick');
  assert.strictEqual(els.settingsIconTint.value, '#222222');
  assert.strictEqual(links[0].href, 'static/favicon.svg?tint=222222');

  const second = _autosaveAppearanceSettings({ icon_tint: '#333333' });
  deferred.shift()({ icon_tint: '#333333' });
  await second;
  assert.strictEqual(store['hermes-icon-tint'], '#333333');
  assert.strictEqual(els.settingsIconTint.value, '#333333');
  assert.strictEqual(links[0].href, 'static/favicon.svg?tint=333333');
  console.log('OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
    )
    _run_node(script)


def test_load_settings_panel_captures_edit_sequence_before_awaiting_settings():
    assert re.search(r"let\s+_settingsLoadIconTintSeq\s*=\s*0;", PANELS_JS)
    src = extract_function(
        PANELS_JS, "loadSettingsPanel", prefix="async function"
    )
    await_idx = src.index("await api('/api/settings')")
    head = src[:await_idx]
    assert "_settingsLoadIconTintSeq" in head
    assert "_iconTintEditSeq" in head
    tail = src[await_idx:]
    assert re.search(
        r"_applyServerIconTint\(\s*settings\.icon_tint\s*,\s*_settingsLoadIconTintSeq\s*\)",
        tail,
    )


def test_settings_get_hydration_refuses_a_stale_icon_tint_value():
    src = extract_function(PANELS_JS, "loadSettingsPanel", prefix="async function")
    call = re.search(
        r"_applyServerIconTint\(\s*settings\.icon_tint\s*,\s*_settingsLoadIconTintSeq\s*\)",
        src,
    )
    assert call, "loadSettingsPanel must hydrate icon_tint with the pre-await sequence"
    script = (
        _LINKS_PRELUDE
        + "\n"
        + _boot_icon_tint_source()
        + "\n"
        + _panels_server_tint_fn()
        + "\n"
        + r"""
let _settingsLoadIconTintSeq = 0;
let settings = { icon_tint: '#111111' };
_pickIconTint('#222222');
assert.strictEqual(_iconTintEditSeq, 1);
"""
        + call.group(0)
        + r""";
assert.strictEqual(store['hermes-icon-tint'], '#222222', 'stale settings GET must not revert a newer pick');
assert.strictEqual(els.settingsIconTint.value, '#222222');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=222222');
_settingsLoadIconTintSeq = _iconTintEditSeq;
"""
        + call.group(0)
        + r""";
assert.strictEqual(store['hermes-icon-tint'], '#111111');
assert.strictEqual(els.settingsIconTint.value, '#111111');
assert.strictEqual(links[0].href, 'static/favicon.svg?tint=111111');
console.log('OK');
"""
    )
    _run_node(script)


# ── UI wiring and locales ──────────────────────────────────────────────────


def test_icon_tint_control_is_wired_into_settings_payload_and_save():
    assert 'id="settingsIconTint"' in INDEX_HTML
    assert 'oninput="_pickIconTint(this.value)"' in INDEX_HTML
    assert 'data-i18n="settings_label_icon_tint"' in INDEX_HTML
    assert 'data-i18n="settings_desc_icon_tint"' in INDEX_HTML
    assert 'rel="icon" type="image/png"' in INDEX_HTML
    assert 'rel="shortcut icon"' in INDEX_HTML

    payload = extract_function(PANELS_JS, "_appearancePayloadFromUi")
    assert "icon_tint:" in payload

    save = extract_function(PANELS_JS, "saveSettings", prefix="async function")
    compact = re.sub(r"\s+", "", save)
    assert "settingsIconTint" in compact
    assert "body.icon_tint=iconTint;" in compact


def test_icon_tint_locales_are_complete_and_clarify_raster_fallback():
    assert I18N_JS.count("settings_label_icon_tint:") == 15
    assert I18N_JS.count("settings_desc_icon_tint:") == 15
    assert "Safari" in I18N_JS
    english = re.search(r"settings_desc_icon_tint:\s*'([^']*)'", I18N_JS)
    assert english and "raster" in english.group(1).lower()
