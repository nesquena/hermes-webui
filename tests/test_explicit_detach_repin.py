"""Regression tests for the manual-scroll detach shake (Joe, 2026-12-20).

When the reader deliberately scrolls up to detach from follow-scrolling
(`_messageExplicitDetach=true`) but is still within 80px of the tail mid-stream,
`scrollIfPinned`'s re-pin used to fire at <=80px: after the 1200ms wheel-intent
suppress window expired and `_nearBottomCount` reached 2, the reader was re-pinned
(`_messageUserUnpinned=false`, `_scrollPinned=true`) and the smooth-follow chase
yanked them back to the bottom. Scrolling up again repeated the cycle — the
"severe shaking" Joe reported when detaching by hand.

Fix: an explicitly-detached reader must return to the true bottom (<=20px) to
re-pin; a reader who merely lost the pin re-pins at <=80px. So a reader who
detached by scrolling up a little (e.g. 50px) stays detached instead of being
yanked back by the chase.

Both tests run the real extracted function through node, so they fail on the
pre-fix tree and pass only on the fixed tree.

The shake had TWO re-pin paths. `scrollIfPinned` was fixed first (c8459dab9);
the second — the `#messages` scroll listener's movedDown debounce — still
re-pinned at a fixed <=80px band even for an explicitly-detached reader:
reader scrolls up 50px (detached), nudges back down two ticks landing at
~30px above the tail, the listener re-pins, and the chase yanks them back to
the bottom. Scroll up again — oscillation. The listener path now uses the same
dynamic threshold (`_messageExplicitDetach ? 20 : 80`) and clears the detach
flag on re-pin, including on the decisive caught-input-tail re-pin.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE = shutil.which("node") or str(Path.home() / ".local/bin/node")
_node_available = Path(NODE).exists()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


def _scrollifpinned_harness(bottom_distance: int, explicit_detach: bool, calls: int = 2) -> str:
    """Run the real scrollIfPinned with the reader unpinned at `bottom_distance`
    px above the tail. `explicit_detach` mirrors the wheel/touch/key detach flag.
    Called `calls` times so the _nearBottomCount debounce can reach its threshold."""
    scrollifpinned = function_body(UI_JS, "scrollIfPinned")
    return f"""
    const el = {{ scrollHeight: 1000, scrollTop: {1000 - 100 - bottom_distance}, clientHeight: 100 }};
    const window = {{ _autoScrollFollow: true }};
    let _messageUserUnpinned = true;
    let _messageExplicitDetach = {str(explicit_detach).lower()};
    let _scrollPinned = false;
    let _nearBottomCount = 0;
    let _messageJumpScrollOwner = null;
    let _smoothFollowRAF = null;
    function _messageBottomDistance() {{ return {bottom_distance}; }}
    function _recentNonMessageScrollIntent() {{ return false; }}
    function _recentMessageScrollIntent() {{ return false; }}
    function _recentMessageTouchScrollIntent() {{ return false; }}
    function _recentMessageWheelIntent() {{ return false; }}
    function _recentMessageKeyScrollIntent() {{ return false; }}
    function _smoothFollowBottom(el) {{}}
    function _settleMessageScrollToBottom(force) {{}}
    const document = {{ getElementById: (id) => el }};
    {scrollifpinned}
    for (let i = 0; i < {calls}; i++) scrollIfPinned();
    console.log(JSON.stringify({{
      userUnpinned: _messageUserUnpinned,
      scrollPinned: _scrollPinned,
      explicitDetach: _messageExplicitDetach,
      nearBottomCount: _nearBottomCount
    }}));
    """


@_node_tests
def test_explicitly_detached_reader_within_80px_stays_detached():
    """A reader who deliberately scrolled up 50px (inside the old 80px re-pin band)
    must stay detached — the re-pin must not yank them back while they sit above
    the true bottom."""
    metrics = _run_node(_scrollifpinned_harness(bottom_distance=50, explicit_detach=True))
    assert metrics["userUnpinned"] is True, (
        "An explicitly-detached reader 50px above the bottom must stay unpinned; "
        "the re-pin yanked them back (manual-scroll detach shake)."
    )
    assert metrics["scrollPinned"] is False, (
        "An explicitly-detached reader 50px above the bottom must not be re-pinned."
    )
    assert metrics["explicitDetach"] is True, "the explicit-detach flag stays set"


@_node_tests
def test_explicitly_detached_reader_at_true_bottom_re_pins():
    """When the explicitly-detached reader returns to the true bottom (<=20px),
    the re-pin fires and clears the detach flag."""
    metrics = _run_node(_scrollifpinned_harness(bottom_distance=15, explicit_detach=True))
    assert metrics["userUnpinned"] is False, "returning to the true bottom re-pins the reader"
    assert metrics["scrollPinned"] is True, "returning to the true bottom re-pins the reader"
    assert metrics["explicitDetach"] is False, "the re-pin clears the explicit-detach flag"


@_node_tests
def test_merely_unpinned_reader_within_80px_still_re_pins():
    """A reader who merely lost the pin (not an explicit detach) still re-pins at
    <=80px — the fix must not break the normal re-pin path."""
    metrics = _run_node(_scrollifpinned_harness(bottom_distance=50, explicit_detach=False))
    assert metrics["userUnpinned"] is False, "a merely-unpinned reader within 80px re-pins"
    assert metrics["scrollPinned"] is True, "a merely-unpinned reader within 80px re-pins"


# ── The scroll listener's movedDown re-pin path (second shake path) ──────────

def _listener_body() -> str:
    """Extract the #messages scroll listener's rAF callback body (same cut as
    tests/test_fast_stream_shrink_clamp_unpin.py)."""
    start = UI_JS.index("      const top=el.scrollTop;")
    end = UI_JS.index("        else _loadOlderMessages();", start)
    end = UI_JS.index("}", UI_JS.index("\n", end)) + 1
    return UI_JS[start:end]


def _run_listener_scenario(samples, explicit_detach=True, start_unpinned=True):
    """Run scroll-event samples through the real listener body in node, starting
    from the reader's detach state. Geometry: 2000px transcript, 500px viewport,
    true tail at scrollTop 1500."""
    body = _listener_body()
    payload = json.dumps({
        "body": body, "samples": samples,
        "explicitDetach": bool(explicit_detach),
        "startUnpinned": bool(start_unpinned),
    })
    script = """
const payload = %s;
let _lastScrollTop = null;
let _lastMessageClientHeight = null;
let _lastMessageScrollHeight = null;
let _messageScrollInputTailHeight = null;
let _messageScrollInputTailGeneration = 0;
let _messageScrollInputTailConsumedGeneration = 0;
let _nearBottomCount = 0;
let _scrollPinned = !payload.startUnpinned;
let _messageUserUnpinned = !!payload.startUnpinned;
let _messageExplicitDetach = !!payload.explicitDetach;
globalThis.__snap = false;
const window = { _autoScrollFollow: true };
const noop = () => {};
const _cancelBottomSettle = noop;
const _clearNewMessageScrollCue = noop;
const _syncScrollToBottomCue = noop;
const _isSessionEndlessScrollEnabled = () => false;
const _setMessageScrollToBottom = () => { globalThis.__snap = true; };
const _recentMessageRenderArtifactWindow = () => false;
const _recentMessageTouchScrollIntent = () => false;
const _recentNonMessageScrollIntent = () => false;
const _recentMessageWheelIntent = () => false;
const _recentMessageKeyScrollIntent = () => false;
const step = new Function(
  'el', '_lastScrollTop', '_lastMessageClientHeight', '_lastMessageScrollHeight',
  '_messageScrollInputTailHeight', '_messageScrollInputTailGeneration',
  '_messageScrollInputTailConsumedGeneration', '_nearBottomCount', '_scrollPinned',
  '_messageUserUnpinned', '_messageExplicitDetach', '_newMessageCueVisible',
  '_cancelBottomSettle', '_clearNewMessageScrollCue', '_syncScrollToBottomCue',
  '_isSessionEndlessScrollEnabled', '_messagesTruncated', '_setMessageScrollToBottom',
  '_recentMessageRenderArtifactWindow', '_recentMessageTouchScrollIntent',
  '_recentNonMessageScrollIntent', '_recentMessageWheelIntent',
  '_recentMessageKeyScrollIntent',
  payload.body + `
return {_lastScrollTop, _messageScrollInputTailHeight, _messageScrollInputTailGeneration,
        _messageScrollInputTailConsumedGeneration, _nearBottomCount, _scrollPinned,
        _messageUserUnpinned, _messageExplicitDetach, snapped: globalThis.__snap};`
);
let st = {_lastScrollTop, _messageScrollInputTailHeight: null,
          _messageScrollInputTailGeneration: 0, _messageScrollInputTailConsumedGeneration: 0,
          _nearBottomCount, _scrollPinned, _messageUserUnpinned,
          _messageExplicitDetach, snapped: false};
for (const s of payload.samples) {
  if (Object.prototype.hasOwnProperty.call(s, 'inputTailHeight')) {
    st._messageScrollInputTailGeneration += 1;
    st._messageScrollInputTailHeight = s.inputTailHeight;
  }
  const el = {scrollTop: s.scrollTop, scrollHeight: s.scrollHeight, clientHeight: s.clientHeight};
  st = step(el, st._lastScrollTop, st._lastMessageClientHeight, st._lastMessageScrollHeight,
    st._messageScrollInputTailHeight, st._messageScrollInputTailGeneration,
    st._messageScrollInputTailConsumedGeneration, st._nearBottomCount, st._scrollPinned,
    st._messageUserUnpinned, st._messageExplicitDetach, false,
    _cancelBottomSettle, _clearNewMessageScrollCue, _syncScrollToBottomCue,
    _isSessionEndlessScrollEnabled, false, _setMessageScrollToBottom,
    _recentMessageRenderArtifactWindow, _recentMessageTouchScrollIntent,
    _recentNonMessageScrollIntent, _recentMessageWheelIntent, _recentMessageKeyScrollIntent);
}
console.log(JSON.stringify(st));
""" % payload
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@_node_tests
def test_detached_reader_nudging_down_near_tail_stays_detached():
    """The oscillation core: an explicitly-detached reader 50px above the tail
    nudges back down two ticks, landing ~30px above the bottom (inside the old
    80px re-pin band). The listener must NOT re-pin — the chase yank + scroll-up
    repeat is the manual-scroll detach shake."""
    st = _run_listener_scenario([
        {"scrollTop": 1500, "scrollHeight": 2000, "clientHeight": 500},  # baseline
        {"scrollTop": 1450, "scrollHeight": 2000, "clientHeight": 500},  # scrolled up 50px
        {"scrollTop": 1460, "scrollHeight": 2000, "clientHeight": 500},  # nudge down, 40px left
        {"scrollTop": 1470, "scrollHeight": 2000, "clientHeight": 500},  # nudge down, 30px left
    ], explicit_detach=True)
    assert st["_scrollPinned"] is False, (
        "An explicitly-detached reader 30px above the bottom must stay unpinned; "
        "the listener's <=80px re-pin yanked them back (detach shake)."
    )
    assert st["_messageUserUnpinned"] is True
    assert st["_messageExplicitDetach"] is True


@_node_tests
def test_detached_reader_returning_to_true_bottom_re_pins_and_clears_flag():
    """When the detached reader actively returns to the true bottom (<=20px),
    the listener re-pins and clears the detach flag so the normal 80px band
    applies again."""
    st = _run_listener_scenario([
        {"scrollTop": 1500, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1450, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1480, "scrollHeight": 2000, "clientHeight": 500},  # 20px left
        {"scrollTop": 1485, "scrollHeight": 2000, "clientHeight": 500},  # 15px left -> re-pin
    ], explicit_detach=True)
    assert st["_scrollPinned"] is True, "returning to the true bottom re-pins the reader"
    assert st["_messageUserUnpinned"] is False
    assert st["_messageExplicitDetach"] is False, (
        "the re-pin clears the explicit-detach flag"
    )


@_node_tests
def test_merely_unpinned_reader_nudging_down_within_80px_re_pins():
    """Contrast: a reader who merely lost the pin (no explicit detach) still
    re-pins at <=80px — the dynamic threshold must not break the normal path."""
    st = _run_listener_scenario([
        {"scrollTop": 1500, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1450, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1460, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1465, "scrollHeight": 2000, "clientHeight": 500},  # 35px left -> re-pin
    ], explicit_detach=False)
    assert st["_scrollPinned"] is True, "a merely-unpinned reader within 80px re-pins"
    assert st["_messageUserUnpinned"] is False


@_node_tests
def test_detached_reader_catching_input_tail_repins_immediately_and_clears_flag():
    """The decisive caught-input-tail re-pin (fast-stream race path) also
    re-pins an explicitly-detached reader immediately and must clear the
    detach flag — the reader actively wheeled back down to the tail."""
    st = _run_listener_scenario([
        {"scrollTop": 1500, "scrollHeight": 2000, "clientHeight": 500},
        {"scrollTop": 1450, "scrollHeight": 2000, "clientHeight": 500},
        # Wheels down hard, catching the input-captured tail (1500) within the
        # 80px slack — decisive immediate re-pin.
        {"scrollTop": 1460, "scrollHeight": 2000, "clientHeight": 500, "inputTailHeight": 1500},
    ], explicit_detach=True)
    assert st["_scrollPinned"] is True, "catching the input tail re-pins immediately"
    assert st["_messageUserUnpinned"] is False
    assert st["_messageExplicitDetach"] is False, (
        "the decisive re-pin clears the explicit-detach flag"
    )
    assert st["snapped"] is True, "the decisive re-pin snaps to the true bottom"