"""Regression tests for the Glide API (Joe, 2026-12-20).

The Glide API is the self-documenting front-end over the velocity chase that moves
the message pane. Instead of poking ``el.scrollTop`` and the chase variables by hand
everywhere, scroll movement now goes through named methods over one shared core
(``_moveMessages``):

  Smooth (rAF-eased chase):    glideTo / glideToAbsolute / glideToBottom / glideToTop /
                               glideToRelative / followTail
  Jump (hard same-frame snap): jumpTo / jumpToAbsolute / jumpToBottom / jumpToTop /
                               jumpToRelative

These tests run the real extracted functions through node, so they fail on a tree
where the Glide API is missing or mis-wired and pass only on the fixed tree.
"""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE, NODE_AVAILABLE = node_config()
pytestmark = pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


def _base(scroll_pinned=False, message_user_unpinned=False):
    return f"""
    const el = {{ scrollHeight: 1000, clientHeight: 100, scrollTop: 500 }};
    const document = {{ getElementById(id){{ return el; }} }};
    const window = {{ _autoScrollFollow: true }};
    let _scrollPinned = {str(scroll_pinned).lower()};
    let _messageUserUnpinned = {str(message_user_unpinned).lower()};
    let _nearBottomCount = 0;
    let _lastScrollTop = 0;
    let _lastMessageClientHeight = 0;
    let _smoothFollowRAF = 0;
    let _smoothFollowVel = 0; let _smoothFollowAccel = 0;
    let _programmaticScroll = false;
    let _programmaticScrollSetAt = 0;
    let _lastMessageWheelIntentMs = -Infinity;
    let _lastMessageScrollIntentMs = -Infinity;
    let _lastMessageKeyScrollIntentMs = -Infinity;
    let _lastMessageTouchIntentMs = -Infinity;
    const _chaseCalls = [];
    function _smoothFollowBottom(el, target, stopOnConverge){{ _chaseCalls.push({{target, stopOnConverge}}); }}
    function _deferClearProgrammaticScroll(){{}}
    function _recentNonMessageScrollIntent(){{ return false; }}
    function cancelAnimationFrame(id){{}}
    const _rafCallbacks = [];
    function requestAnimationFrame(cb){{ _rafCallbacks.push(cb); }}
    """


def _api():
    # NOTE: the bare "jumpTo"/"glideTo" one-liners are skipped for "jumpTo" because
    # function_body("jumpTo") substring-matches the async jumpToSessionStart (its
    # `await` breaks a non-async harness); jumpTo is a trivial duplicate of
    # jumpToAbsolute, which is covered by test_jump_to_absolute_clamps_to_scrollable_range.
    names = ["_moveMessages", "glideTo", "glideToAbsolute", "glideToBottom", "glideToTop",
             "glideToRelative", "followTail", "jumpToAbsolute", "jumpToBottom",
             "jumpToTop", "jumpToRelative"]
    return "\n".join(function_body(UI_JS, n) for n in names)


def test_jump_to_bottom_snaps_to_tail_and_pins():
    src = _base() + _api() + """
    jumpToBottom();
    console.log(JSON.stringify({ scrollTop: el.scrollTop, pinned: _scrollPinned, chase: _chaseCalls.length }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 900, f"jumpToBottom must snap to maxTop (900), got {m['scrollTop']}"
    assert m["pinned"] is True, "jumpToBottom pins the reader at the tail"
    assert m["chase"] == 0, "an instant jump must not arm the smooth chase"


def test_jump_to_top_snaps_to_zero():
    src = _base() + _api() + """
    jumpToTop();
    console.log(JSON.stringify({ scrollTop: el.scrollTop }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 0, f"jumpToTop must snap to 0, got {m['scrollTop']}"


def test_jump_to_absolute_clamps_to_scrollable_range():
    src = _base() + _api() + """
    jumpToAbsolute(9999);
    const high = el.scrollTop;
    el.scrollTop = 500;
    jumpToAbsolute(-50);
    console.log(JSON.stringify({ high, low: el.scrollTop }));
    """
    m = _run_node(src)
    assert m["high"] == 900, f"jumpToAbsolute above maxTop must clamp to 900, got {m['high']}"
    assert m["low"] == 0, f"jumpToAbsolute below 0 must clamp to 0, got {m['low']}"


def test_jump_to_relative_moves_by_delta():
    src = _base() + _api() + """
    jumpToRelative(-200);
    console.log(JSON.stringify({ scrollTop: el.scrollTop }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 300, f"jumpToRelative(-200) from 500 must land at 300, got {m['scrollTop']}"


def test_glide_to_bottom_arms_tail_oriented_chase():
    src = _base() + _api() + """
    glideToBottom();
    console.log(JSON.stringify({ scrollTop: el.scrollTop, chase: _chaseCalls }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 500, "a glide must not hard-snap; the chase moves the pane"
    assert len(m["chase"]) == 1 and m["chase"][0]["target"] == 900 and m["chase"][0]["stopOnConverge"] is False, (
        f"glideToBottom must arm a bottom-oriented chase to maxTop, got {m['chase']}"
    )


def test_glide_to_top_arms_fixed_target_chase():
    src = _base() + _api() + """
    glideToTop();
    console.log(JSON.stringify({ chase: _chaseCalls }));
    """
    m = _run_node(src)
    assert len(m["chase"]) == 1 and m["chase"][0]["target"] == 0 and m["chase"][0]["stopOnConverge"] is True, (
        f"glideToTop must arm a fixed-target chase to 0 that stops on convergence, got {m['chase']}"
    )


def test_follow_tail_chases_growing_tail():
    src = _base() + _api() + """
    followTail();
    console.log(JSON.stringify({ chase: _chaseCalls }));
    """
    m = _run_node(src)
    assert len(m["chase"]) == 1 and m["chase"][0]["target"] is None and m["chase"][0]["stopOnConverge"] is False, (
        f"followTail must arm a chase on the growing tail (target=null), got {m['chase']}"
    )


def test_move_messages_pin_false_leaves_reader_unpinned():
    src = _base(scroll_pinned=False, message_user_unpinned=True) + _api() + """
    _moveMessages(300, {instant:true, pin:false});
    console.log(JSON.stringify({ scrollTop: el.scrollTop, pinned: _scrollPinned, userUnpinned: _messageUserUnpinned }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 300, f"the move must still land at the target, got {m['scrollTop']}"
    assert m["pinned"] is False, "pin:false must not pin an unpinned reader"
    assert m["userUnpinned"] is True, "pin:false must leave the reader's unpinned state untouched"


def test_move_messages_raf_retry_rereads_bottom_geometry():
    src = _base() + _api() + """
    jumpToBottom();
    el.scrollHeight = 1200;
    el.clientHeight = 100;
    el.scrollTop = 500;
    const retry = _rafCallbacks.shift();
    if (retry) retry();
    console.log(JSON.stringify({ scrollTop: el.scrollTop }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 1100, (
        "the rAF retry must re-read scrollHeight/clientHeight and use the new bottom, "
        f"not the captured target; got {m['scrollTop']}"
    )


def test_move_messages_raf_retry_rechecks_pin_state():
    src = _base() + _api() + """
    jumpToBottom();
    _messageUserUnpinned = false;
    _scrollPinned = false;
    el.scrollTop = 400;
    const retry = _rafCallbacks.shift();
    if (retry) retry();
    console.log(JSON.stringify({ scrollTop: el.scrollTop }));
    """
    m = _run_node(src)
    assert m["scrollTop"] == 400, (
        "the rAF retry must re-check _scrollPinned and leave a changed reader position alone; "
        f"got {m['scrollTop']}"
    )
