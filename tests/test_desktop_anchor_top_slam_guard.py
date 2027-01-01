"""Behavioral coverage for the desktop top-slam guards (#9790, extends #5637).

Greptile P1: the desktop-fallback guard in ``_restoreMessageScrollSnapshotSameFrame``
required ``snapshot.userUnpinned===true``, but ``_captureMessageScrollSnapshot`` records
``userUnpinned:false`` for a reader within 250px of the tail who has not explicitly
unpinned — so a stale anchor realign targeting the top would still write ``0`` and slam
that reader to the top of the transcript. The fix drops the userUnpinned gate: the
invariant is "a reader who is not already at the top must not be driven to the top by a
stale anchor realign", independent of the flag.

The relative-realign guard in ``_restoreMessageViewportAnchor`` was already broad (no
userUnpinned gate) and is unchanged, so it keeps a source-presence check; the fixed
desktop fallback gets real behavioral coverage that drives the extracted function in
Node with a mocked messages element and a controlled stale-delta source.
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


def _run_node():
    node = shutil.which("node")
    if not node:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
        fh.write(DRIVER)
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


# ---- guard in _restoreMessageViewportAnchor (relative-realign leg, unchanged) ----

def _extract_function(src: str, name: str) -> str:
    marker = f"function {name}("
    idx = src.find(marker)
    assert idx != -1, f"{name} not found"
    depth = 0
    for i, ch in enumerate(src[idx:], idx):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[idx:i + 1]
    raise AssertionError(f"Could not extract {name}")


def test_viewport_anchor_refuses_top_slam():
    """The relative-realign guard stays broad: no userUnpinned gate, before the write."""
    src = UI_JS.read_text(encoding="utf-8")
    fn = _extract_function(src, "_restoreMessageViewportAnchor")
    guard_idx = fn.find("container.scrollTop>2&&container.scrollTop+_realignDelta<=2")
    assert guard_idx != -1, (
        "_restoreMessageViewportAnchor must refuse a realign that would slam a "
        "scrolled-in reader (scrollTop > 2) to the top (proposed scrollTop <= 2)."
    )
    write_idx = fn.find(
        "container.scrollTop+=(rect.top-containerRect.top)-targetTop")
    assert write_idx != -1, "relative realign write not found"
    assert guard_idx < write_idx, (
        "the top-slam guard must precede the relative realign write it protects"
    )