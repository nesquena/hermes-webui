"""Behavioral regression tests for the programmatic-latch bypass (74b8ee9e6).

The vibration bug (Joe, 2026-12-20): during streaming the chase writes
``scrollTop`` every frame, keeping the ``_programmaticScroll`` latch fresh.
The ``#messages`` scroll listener's blanket ``if(_freshProgrammaticScrollActive())
return;`` bail then swallowed the reader's OWN wheel scroll-up — the scroll
event never reached the movedUp/unpin branch, so the reader stayed pinned
while the chase dragged them back toward the tail: the intermittent ~600px
pin-vibration (watchdog signature: dir=-1 + down-jumps).

Fix: bypass the latch when recent reader intent exists —
``if(_freshProgrammaticScrollActive() && !_recentMessageWheelIntent() &&
!_recentMessageTouchScrollIntent() && !_recentMessageKeyScrollIntent())
return;`` — pure programmatic writes (no reader intent) are still ignored,
preserving the #1469/#1360/#1731 latch fixes.

The tests below run the REAL scroll-listener registration extracted from
static/ui.js through node (the same pattern as test_manual_scroll_vibration
and test_reader_direction_gate), so they fail on the pre-fix tree: the
blanket bail ate the reader's scroll event and nothing unpinned.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
_node_available = Path(NODE).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _scroll_listener_registration() -> str:
    """Return the full ``el.addEventListener('scroll',()=>{...});`` block.

    Brace-walk the arrow-function body from its opening ``{`` back to depth 0,
    then include the closing ``);``. The anchor is unique in ui.js.
    """
    anchor = "el.addEventListener('scroll',"
    start = UI_JS.index(anchor)
    brace = UI_JS.index("{", start)
    depth = 0
    for i in range(brace, len(UI_JS)):
        ch = UI_JS[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = UI_JS.index(");", i)
                return UI_JS[start:end + 2]
    raise AssertionError("scroll listener registration not found")


# Harness scaffold: element stub + every global the listener touches.
# The reader's scroll event is dispatched by calling the captured handler
# directly (the browser fires 'scroll' after a scrollTop write).
_HARNESS_PRELUDE = """
const el = { scrollHeight: 10000, scrollTop: 9000, clientHeight: 600,
  addEventListener(type, fn) { if (type === 'scroll') scrollHandler = fn; } };
let scrollHandler = null;
let rafQ = [];
function requestAnimationFrame(cb) { rafQ.push(cb); return rafQ.length; }
function cancelAnimationFrame() { rafQ.length = 0; }
function drainRaf() { while (rafQ.length) rafQ.shift()(); }
let _messageJumpScrollOwner = null;
let _lastScrollTop = 9000;
let _lastMessageClientHeight = null;
let _lastMessageScrollHeight = null;
let _scrollRaf = 0;
let _nearBottomCount = 0;
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _readerScrollDir = 0;
let _readerScrollDirMs = 0;
let _newMessageCueVisible = false;
var _wheelIntent = false;
var _keyIntent = false;
var _touchIntent = false;
function _scheduleMessageJumpScrollReconcile() {}
function _scheduleMessageVirtualizedRender() {}
function _markMessageVirtualScrollActive() {}
function _cancelBottomSettle() {}
function _clearNewMessageScrollCue() {}
function _syncScrollToBottomCue() {}
function _isSessionEndlessScrollEnabled() { return false; }
function _recentMessageRenderArtifactWindow() { return false; }
function _recentMessageTouchScrollIntent() { return _touchIntent; }
function _recentNonMessageScrollIntent() { return false; }
function _recentMessageWheelIntent() { return _wheelIntent; }
function _recentMessageKeyScrollIntent() { return _keyIntent; }
function _freshProgrammaticScrollActive() { return true; }
"""


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


@_node_tests
def test_reader_wheel_up_through_fresh_latch_unpins():
    """Streaming chase keeps the latch fresh, but a reader's own wheel scroll-up
    must still reach the movedUp/unpin branch — this is the vibration fix."""
    registration = _scroll_listener_registration()
    source = f"""
    {_HARNESS_PRELUDE}
    {registration}
    if (!scrollHandler) throw new Error('listener not registered');
    // Reader wheels up 600px mid-stream while the chase holds the latch fresh.
    _wheelIntent = true;
    el.scrollTop = 8400;
    scrollHandler();          // browser fires the scroll event
    drainRaf();               // the listener's rAF callback does the work
    console.log(JSON.stringify({{
      unpinned: _messageUserUnpinned,
      pinned: _scrollPinned,
      count: _nearBottomCount,
      dir: _readerScrollDir,
      lastTop: _lastScrollTop
    }}));
    """
    metrics = _run_node(source)
    assert metrics["unpinned"] is True, (
        "A reader wheel scroll-up during an active chase must set "
        "_messageUserUnpinned — the fresh latch must NOT swallow their event "
        "(the ~600px pin-vibration)."
    )
    assert metrics["pinned"] is False, (
        "The reader must be unpinned so the chase stops dragging them back."
    )
    assert metrics["count"] == 0, "Near-bottom counter resets on the unpin path."
    assert metrics["dir"] == -1, (
        "The reader's direction must be stamped -1 for the chase's "
        "directional gate (hard-stop while scrolling up)."
    )
    assert metrics["lastTop"] == 8400, (
        "_lastScrollTop must track the reader's real position, not the "
        "chase's last programmatic write."
    )


@_node_tests
def test_pure_programmatic_write_still_bails_without_reader_intent():
    """Contrast case: a chase/DOM write with NO recent reader intent must still
    short-circuit the listener (#1469/#1360/#1731 latch preservation)."""
    registration = _scroll_listener_registration()
    source = f"""
    {_HARNESS_PRELUDE}
    {registration}
    // Chase writes scrollTop down as content grows; latch fresh, no reader input.
    _wheelIntent = false; _touchIntent = false; _keyIntent = false;
    el.scrollTop = 9200;
    scrollHandler();
    drainRaf();
    console.log(JSON.stringify({{
      unpinned: _messageUserUnpinned,
      pinned: _scrollPinned,
      lastTop: _lastScrollTop,
      rafScheduled: rafQ.length
    }}));
    """
    metrics = _run_node(source)
    assert metrics["rafScheduled"] == 0, (
        "A pure programmatic scroll must bail before scheduling the rAF "
        "callback, so it never pollutes _lastScrollTop or spuriously unpins."
    )
    assert metrics["lastTop"] == 9000, (
        "_lastScrollTop must stay at the pre-write value — the programmatic "
        "write is ignored by the listener."
    )
    assert metrics["unpinned"] is False, "No reader intent -> no unpin."
    assert metrics["pinned"] is True, "The pinned follower stays pinned."


@_node_tests
def test_reader_touch_up_also_bypasses_the_latch():
    """Touch scroll-up (trackpad/mobile) carries the same intent bypass."""
    registration = _scroll_listener_registration()
    source = f"""
    {_HARNESS_PRELUDE}
    {registration}
    _touchIntent = true;
    el.scrollTop = 8400;
    scrollHandler();
    drainRaf();
    console.log(JSON.stringify({{ unpinned: _messageUserUnpinned, dir: _readerScrollDir }}));
    """
    metrics = _run_node(source)
    assert metrics["unpinned"] is True, "Touch scroll-up must bypass the latch too."
    assert metrics["dir"] == -1


@_node_tests
def test_bail_expression_carries_all_three_intent_terms():
    """Needle lock: the bail must name all three reader-intent bypasses so a
    future rewrite cannot silently drop one (each channel is a real detach path)."""
    anchor = "el.addEventListener('scroll',"
    start = UI_JS.index(anchor)
    listener = UI_JS[start:start + 4000]
    bail_idx = listener.index("if(_freshProgrammaticScrollActive()")
    bail_end = listener.index(";", bail_idx)
    bail = listener[bail_idx:bail_end]
    for term in ("_recentMessageWheelIntent()", "_recentMessageTouchScrollIntent()",
                 "_recentMessageKeyScrollIntent()"):
        assert term in bail, (
            f"The latch bail must carry the {term} bypass — without it the "
            "blanket swallow eats that reader's scroll-up (pin-vibration)."
        )
    # And the bail must run before the rAF scheduling, per #1731.
    assert listener.index("requestAnimationFrame") > bail_idx