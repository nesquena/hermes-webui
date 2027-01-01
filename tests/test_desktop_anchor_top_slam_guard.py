"""Behavioral coverage for the desktop top-slam guards (#9790, extends #5637).

Greptile P1: the desktop-fallback guard in ``_restoreMessageScrollSnapshotSameFrame``
required ``snapshot.userUnpinned===true``, but ``_captureMessageScrollSnapshot`` records
``userUnpinned:false`` for a reader within 250px of the tail who has not explicitly
unpinned — so a stale anchor realign targeting the top would still write ``0`` and slam
that reader to the top of the transcript. The fix drops the userUnpinned gate: the
invariant is "a reader who is not already at the top must not be driven to the top by a
stale anchor realign", independent of the flag.

The relative-realign guard in ``_restoreMessageViewportAnchor`` and the desktop
fallback in ``_restoreMessageScrollSnapshotSameFrame`` both get behavioral
coverage. The Node harness drives the extracted production functions with
mocked messages geometry and controlled stale deltas; it does not merely look
for guard source strings.
"""

from pathlib import Path
import json
import shutil
import subprocess
import tempfile

import pytest

ROOT = Path(__file__).parent.parent
UI_JS = ROOT / "static" / "ui.js"

DRIVER = r"""
const fs = require('fs');
globalThis.performance = globalThis.performance || { now: () => Date.now() };
const src = fs.readFileSync(process.argv[2], 'utf8');

// Extract a top-level function by name via brace matching. These functions carry no
// string literals with unbalanced braces, so a simple depth count is safe.
function extractFn(name) {
  const start = src.indexOf('function ' + name + '(');
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start);
  let depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error('unbalanced braces in ' + name);
}
const FN = extractFn('_restoreMessageScrollSnapshotSameFrame');

// ---- mocked environment (reset per scenario) ----
let messagesEl = null;
let _realignValue = 0;
let _programmaticScroll = false, _programmaticScrollSetAt = 0;
let _lastScrollTop = 0, _lastMessageClientHeight = 0;
let _messageUserUnpinned = false, _scrollPinned = false, _nearBottomCount = 0;

function $(id) { return id === 'messages' ? messagesEl : null; }
function _restorePinnedMessageScrollSnapshot() { return false; }
function _isTouchLikeMessageViewport() { return false; }          // desktop, not touch
function _desktopAnchorRealignDelta() { return _realignValue; }    // controlled delta
function _deferClearProgrammaticScroll() {}
function requestAnimationFrame() {}

eval(FN);

function scenario(cfg) {
  messagesEl = {
    scrollTop: cfg.scrollTop,
    scrollHeight: cfg.scrollHeight,
    clientHeight: cfg.clientHeight,
    querySelector: function () { return null; },
  };
  _realignValue = cfg.realign;
  _programmaticScroll = false;
  _restoreMessageScrollSnapshotSameFrame({
    top: cfg.scrollTop,
    scrollHeight: cfg.scrollHeight,
    pinned: cfg.pinned,
    userUnpinned: cfg.userUnpinned,
    anchor: null,
    bottom: 100,
  });
  return { scrollTop: messagesEl.scrollTop };
}

const SH = 20000, CH = 800;
console.log(JSON.stringify({
  // Greptile P1: near-tail reader (userUnpinned:false), stale realign -> top target.
  nearTailStaleRealign: scenario({ scrollTop: 5000, scrollHeight: SH, clientHeight: CH, realign: -5000, pinned: false, userUnpinned: false }),
  // Original case: explicitly unpinned mid-transcript reader, stale realign -> top.
  midTranscriptStaleRealign: scenario({ scrollTop: 5000, scrollHeight: SH, clientHeight: CH, realign: -5000, pinned: false, userUnpinned: true }),
  // Legitimate position-holding realign: target stays well above the top.
  legitimateRealign: scenario({ scrollTop: 5000, scrollHeight: SH, clientHeight: CH, realign: 100, pinned: false, userUnpinned: false }),
}));
"""


def _run_node(driver=DRIVER):
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(driver)
        driver = fh.name
    try:
        proc = subprocess.run(
            [node, driver, str(UI_JS)],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    finally:
        Path(driver).unlink(missing_ok=True)


def test_stale_realign_does_not_slam_near_tail_reader():
    """Greptile P1: a userUnpinned:false near-tail reader must still be held.

    The stale realign computes a top target (5000 + -5000 = 0); the guard must hold
    the reader at 5000 rather than slam them to the top. This fails if the guard
    again requires snapshot.userUnpinned===true.
    """
    result = _run_node()
    if result is None:
        pytest.skip("node unavailable")
    assert result["nearTailStaleRealign"]["scrollTop"] == 5000


def test_stale_realign_does_not_slam_mid_transcript_reader():
    """The original case: an explicitly unpinned mid-transcript reader is held."""
    result = _run_node()
    if result is None:
        pytest.skip("node unavailable")
    assert result["midTranscriptStaleRealign"]["scrollTop"] == 5000


def test_legitimate_realign_still_writes():
    """A position-holding realign (target well above the top) is not held."""
    result = _run_node()
    if result is None:
        pytest.skip("node unavailable")
    assert result["legitimateRealign"]["scrollTop"] == 5100


# ---- behavioral coverage for _restoreMessageViewportAnchor ----
ANCHOR_DRIVER = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');

// Extract real top-level functions without evaluating the rest of ui.js. The
// lexer skips comments and quoted strings so template literals in the lookup
// selectors cannot corrupt the brace count.
function extractFunc(name) {
  const start = src.search(new RegExp('function\\s+' + name + '\\s*\\('));
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start);
  let depth = 1, str = null, inLine = false, inBlock = false, inRegex = false, prev = '';
  i++;
  while (depth > 0 && i < src.length) {
    const c = src[i], n = src[i + 1];
    if (inLine) { if (c === '\n') inLine = false; i++; continue; }
    if (inBlock) { if (c === '*' && n === '/') { inBlock = false; i += 2; } else i++; continue; }
    if (str) { if (c === '\\') i += 2; else { if (c === str) str = null; i++; } continue; }
    if (inRegex) { if (c === '\\') i += 2; else { if (c === '/') inRegex = false; i++; } continue; }
    if (c === '/' && n === '/') { inLine = true; i += 2; continue; }
    if (c === '/' && n === '*') { inBlock = true; i += 2; continue; }
    if (c === '"' || c === "'" || c === '`') { str = c; i++; continue; }
    if (c === '/' && !'})]0123456789'.includes(prev) && !/[A-Za-z_$]/.test(prev)) { inRegex = true; i++; continue; }
    if (c === '{') depth++;
    else if (c === '}') depth--;
    if (c.trim()) prev = c;
    i++;
  }
  if (depth !== 0) throw new Error('unbalanced braces in ' + name);
  return src.slice(start, i);
}

const helpers = [
  '_browserOverflowAnchorActive',
  '_isIOSWebKit',
  '_isTouchLikeMessageViewport',
].map(extractFunc).join('\n');
eval(helpers);
eval(extractFunc('_restoreMessageViewportAnchor'));

let stTop = 5000;
let writes = [];
let rowContentPos = 1000;
let viewportWidth = 1280;
let pointerCoarse = false;
let computedOverflowAnchor = 'none';
const row = {
  dataset: { messageAnchorKey: 'k1' },
  getClientRects() { return [{}]; },
  getBoundingClientRect() { return { top: rowContentPos - stTop }; },
};
const container = {
  get scrollTop() { return stTop; },
  set scrollTop(value) { writes.push(Math.round(value)); stTop = value; },
  scrollHeight: 20000,
  clientHeight: 800,
  get clientWidth() { return viewportWidth; },
  style: { overflowAnchor: '' },
  getBoundingClientRect() { return { top: 0 }; },
  querySelectorAll() { return [row]; },
  querySelector() { return row; },
};
function $(id) { return id === 'messages' ? container : null; }
function _recentMessageScrollIntent() { return false; }
function _recentMessageTouchScrollIntent() { return false; }
function _suppressBrowserOverflowAnchor() { return null; }
function _deferClearProgrammaticScroll() {}
const performance = { now() { return 1; } };
globalThis.getComputedStyle = function (node) {
  const inline = node && node.style && node.style.overflowAnchor;
  return { overflowAnchor: inline || computedOverflowAnchor };
};

function scenario(cfg) {
  stTop = 5000;
  writes = [];
  pointerCoarse = !!cfg.pointerCoarse;
  computedOverflowAnchor = cfg.computedOverflowAnchor || 'none';
  rowContentPos = stTop + 1000 + cfg.delta;
  viewportWidth = cfg.viewportWidth || 1280;
  container.scrollHeight = 20000;
  container.style.overflowAnchor = '';
  globalThis.matchMedia = (query) => ({
    matches: query === '(pointer:coarse)' && pointerCoarse,
  });
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: {
      userAgent: cfg.ua || 'desktop',
      platform: cfg.platform || 'Linux x86_64',
      maxTouchPoints: cfg.maxTouchPoints || 0,
    },
  });
  const anchor = {
    key: 'k1', sessionIdx: 1, rawIdx: 1, topOffset: 1000,
    scrollHeightAtCapture: 20000,
  };
  const returned = _restoreMessageViewportAnchor(anchor, 0);
  return {
    returned,
    writes: writes.slice(),
    finalScrollTop: stTop,
    viewportWidth,
    touchLike: _isTouchLikeMessageViewport(container),
  };
}

const desktopUa = 'Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0';
const androidUa = 'Mozilla/5.0 (Linux; Android 13; Pixel 7) Chrome/120.0 Mobile';
const iosUa = 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148';
console.log(JSON.stringify({
  desktopTopSlam: scenario({ delta: -5000, ua: desktopUa }),
  narrowDesktopTopSlam: scenario({ delta: -5000, viewportWidth: 390, ua: desktopUa }),
  androidTouchTopSlam: scenario({
    delta: -5000, pointerCoarse: true, computedOverflowAnchor: 'auto',
    ua: androidUa, platform: 'Linux armv8l', maxTouchPoints: 5,
  }),
  iosTouchTopSlam: scenario({
    delta: -5000, pointerCoarse: true, computedOverflowAnchor: 'auto',
    ua: iosUa, platform: 'iPhone', maxTouchPoints: 5,
  }),
  legitimateDesktopRealign: scenario({ delta: 100, ua: desktopUa }),
}));
"""


@pytest.mark.parametrize(("case_name", "expected_touch_like"), [
    ("desktopTopSlam", False),
    ("narrowDesktopTopSlam", False),
    ("androidTouchTopSlam", True),
    ("iosTouchTopSlam", False),
])
def test_viewport_anchor_refuses_top_slam_across_viewports(case_name, expected_touch_like):
    """A non-top reader is held at 5000, not written to the top, in every viewport class."""
    result = _run_node(ANCHOR_DRIVER)
    if result is None:
        pytest.skip("node unavailable")
    case = result[case_name]
    if case_name == "narrowDesktopTopSlam":
        assert case["viewportWidth"] == 390
    assert case["touchLike"] is expected_touch_like
    assert case["returned"] is False
    assert case["writes"] == []
    assert case["finalScrollTop"] == 5000


def test_viewport_anchor_legitimate_realign_still_writes():
    """A real above-viewport compensation is not mistaken for a top slam."""
    result = _run_node(ANCHOR_DRIVER)
    if result is None:
        pytest.skip("node unavailable")
    case = result["legitimateDesktopRealign"]
    assert case["returned"] is True
    assert case["writes"] == [5100]
    assert case["finalScrollTop"] == 5100
