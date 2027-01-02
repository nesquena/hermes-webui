"""Resizing the composer must not re-lay-out the whole transcript.

With a space-taking scrollbar and a transcript as wide as its pane, `overflow-y: auto`
made every composer height change lay out all rendered rows again. Chromium owns that
behavior, so this measures real layout with the shipped stylesheet.
"""
import os
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]

SHELL = """<!doctype html><html><head><meta name="viewport" content="width=device-width"></head>
<body><div class="layout"><main class="main"><div class="main-view" id="mainChat">
<div class="messages-shell"><div class="messages" id="messages">
<div class="messages-inner" id="msgInner"></div></div></div>
<div id="composer" style="flex:none;height:60px"></div>
</div></main></div></body></html>"""

FILL = """() => {
  const words = 'The build failed in three places and the logs explain why. ';
  document.getElementById('msgInner').innerHTML = Array.from({length: 400}, (_, i) =>
    `<div class="msg-row" data-role="assistant"><div class="msg-body"><p>${words.repeat(4)}</p>` +
    `<ul><li>${words}</li><li><code>step_${i}</code> ${words}</li></ul></div></div>`).join('');
}"""

# Median forced-layout time while the composer alternates between two heights.
RESIZE_COST = """contain => {
  const m = document.getElementById('messages'), c = document.getElementById('composer');
  m.style.contain = contain;
  void m.scrollHeight;
  const times = [];
  for (let i = 0; i < 21; i++) {
    const start = performance.now();
    c.style.height = (i % 2 ? 60 : 84) + 'px';
    void m.scrollHeight;
    times.push(performance.now() - start);
  }
  c.style.height = '60px';
  m.style.contain = '';
  return times.sort((a, b) => a - b)[10];
}"""

GEOMETRY = """contain => {
  const m = document.getElementById('messages');
  m.style.contain = contain;
  const r = m.getBoundingClientRect();
  const out = [r.x, r.y, r.width, r.height, m.clientWidth, m.clientHeight, m.scrollHeight];
  m.style.contain = '';
  return out;
}"""


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as pw:
        # Headless Chromium hides scrollbars by default, which hides this bug too.
        options = {"headless": True, "ignore_default_args": ["--hide-scrollbars"]}
        if os.environ.get("CHROMIUM_EXECUTABLE_PATH"):
            options["executable_path"] = os.environ["CHROMIUM_EXECUTABLE_PATH"]
        instance = pw.chromium.launch(**options)
        yield instance
        instance.close()


def _open(browser, width):
    page = browser.new_page(viewport={"width": width, "height": 720})
    page.set_content(SHELL)
    page.add_style_tag(content=(ROOT / "static/style.css").read_text(encoding="utf-8"))
    page.evaluate(FILL)
    return page


def test_composer_resize_does_not_relayout_transcript(browser):
    page = _open(browser, 560)
    try:
        scrollbar = page.evaluate(
            "() => { const m = document.getElementById('messages'); return m.offsetWidth - m.clientWidth; }")
        assert scrollbar > 0, "fixture must have a space-taking scrollbar"
        # The uncontained transcript in the same page is the control, so the check
        # is a ratio and does not depend on how fast the runner is.
        control = page.evaluate(RESIZE_COST, "none")
        shipped = page.evaluate(RESIZE_COST, "")
        assert shipped < control / 4, {"shipped_ms": shipped, "uncontained_ms": control}
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 560, 1280])
def test_containment_keeps_transcript_geometry(browser, width):
    page = _open(browser, width)
    try:
        assert page.evaluate(GEOMETRY, "") == page.evaluate(GEOMETRY, "none")
    finally:
        page.close()
