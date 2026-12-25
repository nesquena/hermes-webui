"""Regression: composer attachment previews must not leak blob: URLs.

renderTray() rebuilds every chip and mints a fresh URL.createObjectURL() for
each image/audio/video file on every call (adding a file, removing a chip,
clearing after send, switching chats). It must release the URLs owned by the
chips it discards, otherwise each re-render pins the staged File's bytes for
the life of the page.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
UI_JS_PATH = REPO_ROOT / "static" / "ui.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract(src: str, start_marker: str, end_marker: str) -> str:
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


def _run(script: str) -> dict:
    ui = UI_JS_PATH.read_text(encoding="utf-8")
    render_tray = _extract(ui, "function _revokeTrayPreviewUrls(", "function _uploadTooLargeMessage(")
    exts = "\n".join(
        _extract(ui, f"const {name}=", "\n")
        for name in ("_IMAGE_EXTS", "_SVG_EXTS", "_AUDIO_EXTS", "_VIDEO_EXTS")
    )
    media_kind = _extract(ui, "function _mediaKindForName(", "function _mediaSpeedControlsHtml(")
    from tests.js_source_extract import extract_function

    open_image = extract_function(ui, "_openImgLightbox")
    close_image = extract_function(ui, "_closeImgLightbox")
    source = f"""
let seq = 0;
const live = new Set();
const URL = {{
  createObjectURL() {{ const u = 'blob:test/' + (++seq); live.add(u); return u; }},
  revokeObjectURL(u) {{ live.delete(u); }},
}};
function makeChip() {{
  const chip = {{
    className: '', dataset: {{}}, _html: '', btn: {{onclick: null}},
    set innerHTML(v) {{ this._html = v; }}, get innerHTML() {{ return this._html; }},
    querySelector() {{ return this.btn; }},
  }};
  return chip;
}}
const tray = {{
  children: [],
  classList: {{add() {{}}, remove() {{}}}},
  set innerHTML(v) {{ if (v === '') this.children = []; }},
  appendChild(c) {{ this.children.push(c); }},
  querySelectorAll(sel) {{
    if (sel !== '[data-blob-url]') throw new Error('unexpected selector ' + sel);
    return this.children.filter(c => c.dataset.blobUrl);
  }},
}};
const document = {{createElement: () => makeChip(), removeEventListener() {{}}}};
{open_image}
{close_image}
const $ = id => (id === 'attachTray' ? tray : null);
const esc = s => String(s);
const li = () => '';
const t = k => k;
function updateSendBtn() {{}}
const S = {{pendingFiles: []}};
{exts}
{media_kind}
{render_tray}
const f = name => ({{name}});
{script}
console.log(JSON.stringify({{live: [...live], chips: tray.children.length, created: seq}}));
"""
    result = subprocess.run([NODE], input=source, text=True, capture_output=True, cwd=REPO_ROOT, timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip())


def test_rerender_revokes_previous_preview_urls():
    out = _run("""
S.pendingFiles = [f('a.png'), f('b.mp3'), f('notes.txt')];
renderTray();
S.pendingFiles.push(f('c.mp4'));
renderTray();
renderTray();
""")
    assert out["created"] == 2 + 3 + 3
    # Only the URLs owned by the chips currently on screen stay alive.
    assert len(out["live"]) == 3
    assert out["chips"] == 4


def test_clearing_tray_after_send_revokes_all_preview_urls():
    out = _run("""
S.pendingFiles = [f('a.png'), f('b.webp')];
renderTray();
renderTray();
S.pendingFiles = [];
renderTray();
""")
    assert out["live"] == []
    assert out["chips"] == 0


def test_removing_a_chip_releases_every_discarded_url():
    out = _run("""
S.pendingFiles = [f('a.png'), f('b.png'), f('c.png')];
renderTray();
const discarded = [...live];
tray.children[1].btn.onclick();
if (discarded.some(url => live.has(url))) throw Error('discarded preview still live');
for (const chip of tray.children) {
  if (!live.has(chip.dataset.blobUrl)) throw Error('replacement preview missing');
}
""")
    assert out["chips"] == 2
    assert len(out["live"]) == 2


def test_open_tray_image_remains_readable_until_lightbox_closes():
    result = _run("""
let dialog;
function _openImgLightboxWithNav(src) {
  dialog = {src, parentNode: {removeChild(){}}, style: {}};
  return dialog;
}
S.pendingFiles = [f('photo.png')];
renderTray();
const chip = tray.children[0];
_openImgLightbox({src: chip.dataset.blobUrl, closest: s => s === '.attach-tray' ? tray : chip});
S.pendingFiles = [];
renderTray();
if (!live.has(dialog.src) || live.size !== 1) throw Error('open image is unavailable');
_closeImgLightbox(dialog);
""")
    assert result["live"] == []
