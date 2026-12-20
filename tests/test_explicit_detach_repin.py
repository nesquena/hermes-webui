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
"""

import json
import subprocess
from pathlib import Path

from tests._jsfn import function_body

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")


def _run_node(source: str) -> dict:
    proc = subprocess.run(["node", "-e", source], capture_output=True, text=True)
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


def test_explicitly_detached_reader_at_true_bottom_re_pins():
    """When the explicitly-detached reader returns to the true bottom (<=20px),
    the re-pin fires and clears the detach flag."""
    metrics = _run_node(_scrollifpinned_harness(bottom_distance=15, explicit_detach=True))
    assert metrics["userUnpinned"] is False, "returning to the true bottom re-pins the reader"
    assert metrics["scrollPinned"] is True, "returning to the true bottom re-pins the reader"
    assert metrics["explicitDetach"] is False, "the re-pin clears the explicit-detach flag"


def test_merely_unpinned_reader_within_80px_still_re_pins():
    """A reader who merely lost the pin (not an explicit detach) still re-pins at
    <=80px — the fix must not break the normal re-pin path."""
    metrics = _run_node(_scrollifpinned_harness(bottom_distance=50, explicit_detach=False))
    assert metrics["userUnpinned"] is False, "a merely-unpinned reader within 80px re-pins"
    assert metrics["scrollPinned"] is True, "a merely-unpinned reader within 80px re-pins"