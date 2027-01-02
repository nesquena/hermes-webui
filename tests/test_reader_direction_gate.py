"""Regression tests for the reader-direction gate (Joe, 2026-12-20, commits
effecb239 / 58800bdd6).

Joe's zero-tolerance rule: "NEVER in a one-direction scroll is going the
opposite direction acceptable. That opposite motion is the judder." Three
behaviors enforce it, none of which had regression coverage until now:

1. Chase hard stop (effecb239): while the reader is actively scrolling up
   (`_readerScrollDir===-1` within READER_DIRECTION_WINDOW_MS), the smooth-follow
   chase must not push down — velocity and acceleration are zeroed and the loop
   stays alive. When the reader stops or the window expires, the chase resumes
   from rest and ramps back to the tail on purpose.

2. Re-pin bail (effecb239): scrollIfPinned must not re-pin a reader who is
   actively scrolling up, even when they are inside the re-pin band — the
   re-arm was the chase that pulled them back down (the vibration).

3. Snapshot directional guard (58800bdd6): _restorePinnedMessageScrollSnapshot
   must preserve the reader's current position when a chunk lands mid-up-scroll,
   even if _messageUserUnpinned has not yet been set (a gentle trackpad scroll-up
   never trips the -30px sticky-unpin threshold).

Each test runs the real extracted function through node, and the companion
contrast case proves the gate is what makes the difference (without it, the
old behavior — yank back to the tail — fires).
"""

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _glide_consts():
    """Module-level Glide chase tuning constants _smoothFollowBottom reads."""
    return "\n".join(re.findall(r"^(?:const GLIDE_[A-Z_]+|const READER_DIRECTION_WINDOW_MS)=[\d.]+;", UI_JS, re.M))


@_node_tests
def test_chase_hard_stops_while_reader_scrolls_up_and_resumes_after_window():
    """The live-tail chase only ever pushes DOWN. While the reader is actively
    scrolling up, that downward push is the opposing motion — the judder. The
    chase must hold position (zeroed momentum, loop alive) for the duration of
    the reader-direction window, then resume from rest once they stop."""
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let now=0;
global.performance={{ now:()=>now }};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
let _readerScrollDir=-1; let _readerScrollDirMs=0;
function _recentMessageWheelIntent(){{ return false; }}
function _recentMessageTouchScrollIntent(){{ return false; }}
function _recentMessageKeyScrollIntent(){{ return false; }}
const _msgInner={{ appendChild(c){{ c.parentNode=_msgInner; }} }};
const el={{ scrollHeight:1000, clientHeight:300, scrollTop:0, querySelector:(s)=>(s==='.messages-inner'?_msgInner:null) }};
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{ createElement:()=>({{ className:'', style:{{}}, setAttribute(){{}}, parentNode:null }}), getElementById:(id)=>id==='messages'?el:null }};
{_glide_consts()}
{fn_src}
_smoothFollowBottom(el);
// Phase A: reader actively scrolling up for the full production window.
let maxTop=0; let framesA=0;
while(pending.length && framesA<Math.ceil(READER_DIRECTION_WINDOW_MS/16)){{ const cb=pending.shift(); cb(); now+=16; framesA++; maxTop=Math.max(maxTop,el.scrollTop); }}
const heldAtTop = (maxTop===0);
const momentumDropped = (_smoothFollowVel===0 && _smoothFollowAccel===0);
const loopStillAlive = pending.length>0 || _smoothFollowRAF!==0;
// Phase B: direction window expired (reader stopped scrolling up). The chase
// must resume from rest and glide to the tail.
now=READER_DIRECTION_WINDOW_MS+100;
let steps=0;
while(pending.length && steps<500){{ const cb=pending.shift(); cb(); now+=16; steps++; }}
const target=el.scrollHeight-el.clientHeight;
console.log(JSON.stringify({{heldAtTop, momentumDropped, loopStillAlive, resumed: el.scrollTop>=target-1, scrollTop:el.scrollTop, target, framesA, steps}}));
"""
    m = _run_node(script)
    assert m["heldAtTop"], (
        f"Chase pushed the reader DOWN while they were actively scrolling up "
        f"(maxTop={m.get('scrollTop')}): {m}"
    )
    assert m["momentumDropped"], f"Momentum must be dropped so a re-arm cannot carry the reader back down: {m}"
    assert m["loopStillAlive"], f"Chase loop must stay alive to resume when the reader stops: {m}"
    assert m["resumed"], (
        f"Chase must resume from rest once the reader-direction window expires "
        f"and reach the tail: {m}"
    )


@_node_tests
def test_scrollifpinned_bails_repin_during_active_scroll_up():
    """A reader inside the re-pin band who is actively scrolling up must not be
    re-pinned — the re-arm pulls them back down (the vibration). Contrast: with
    no active scroll-up direction, the same position re-pins after the debounce."""
    scrollifpinned = function_body(UI_JS, "scrollIfPinned")

    def harness(reader_dir: int) -> str:
        return f"""
    const el = {{ scrollHeight: 1000, scrollTop: 850, clientHeight: 100 }};
    const window = {{ _autoScrollFollow: true }};
    let _messageUserUnpinned = true;
    let _messageExplicitDetach = false;
    let _scrollPinned = false;
    let _nearBottomCount = 0;
    let _messageJumpScrollOwner = null;
    let _smoothFollowRAF = null;
    let _readerScrollDir = {reader_dir};
    let _readerScrollDirMs = 0;
    let now = 0;
    global.performance = {{ now: () => now }};
    function _messageBottomDistance() {{ return 50; }}
    function _recentNonMessageScrollIntent() {{ return false; }}
    function _recentMessageScrollIntent() {{ return false; }}
    function _recentMessageTouchScrollIntent() {{ return false; }}
    function _recentMessageWheelIntent() {{ return false; }}
    function _recentMessageKeyScrollIntent() {{ return false; }}
    function _smoothFollowBottom(el) {{}}
    function _settleMessageScrollToBottom(force) {{}}
    const document = {{ getElementById: (id) => el }};
    {_glide_consts()}
    {scrollifpinned}
    scrollIfPinned();
    scrollIfPinned();
    console.log(JSON.stringify({{
      userUnpinned: _messageUserUnpinned,
      scrollPinned: _scrollPinned,
      nearBottomCount: _nearBottomCount
    }}));
    """

    # Reader actively scrolling up 50px above the bottom (inside the 80px band).
    m_up = _run_node(harness(reader_dir=-1))
    assert m_up["userUnpinned"] is True, (
        f"Re-pin fired mid scroll-up and yanked the reader toward the tail: {m_up}"
    )
    assert m_up["scrollPinned"] is False, f"scrollPinned must stay false during active scroll-up: {m_up}"
    assert m_up["nearBottomCount"] == 0, f"Bail must reset the debounce counter: {m_up}"
    # Contrast: no active direction — the normal re-pin path fires.
    m_idle = _run_node(harness(reader_dir=0))
    assert m_idle["userUnpinned"] is False and m_idle["scrollPinned"] is True, (
        f"Without an active scroll-up direction the same 50px-above-bottom reader "
        f"must re-pin normally: {m_idle}"
    )


@_node_tests
def test_restore_schedules_layout_recovery_only_for_displacement():
    restore = function_body(UI_JS, "_restorePinnedMessageScrollSnapshot")

    def harness(*, current_top: int, snapshot_top: int, height: int, snapshot_height: int):
        return f"""
    const el = {{ scrollHeight:{height}, clientHeight:300, scrollTop:{current_top}, isConnected:true }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _nearBottomCount = 0;
    let _lastScrollTop = null;
    let _lastMessageClientHeight = null;
    let _readerScrollDir = 0;
    let _readerScrollDirMs = 0;
    let _smoothFollowRAF = 1;
    let recoveryCalls = 0;
    function _reapplyBottomRelativeScrollAfterLayout(el, preBottom) {{ recoveryCalls++; }}
    global.performance = {{ now: () => 0 }};
    {_glide_consts()}
    {restore}
    const snap = {{ pinned:true, userUnpinned:false, top:{snapshot_top}, bottom:0, scrollHeight:{snapshot_height} }};
    _restorePinnedMessageScrollSnapshot(snap);
    console.log(JSON.stringify({{ recoveryCalls, scrollTop:el.scrollTop }}));
    """

    normal_growth = _run_node(harness(current_top=900, snapshot_top=899, height=1200, snapshot_height=1200))
    displaced = _run_node(harness(current_top=0, snapshot_top=900, height=300, snapshot_height=1200))
    assert normal_growth["recoveryCalls"] == 0, normal_growth
    assert displaced["recoveryCalls"] == 1, displaced


@_node_tests
def test_restore_snapshot_preserves_position_during_active_scroll_up():
    """When a chunk lands mid-up-scroll, _restorePinnedMessageScrollSnapshot must
    preserve the reader's current position even though _messageUserUnpinned is
    still false (a gentle trackpad scroll-up never trips the sticky-unpin
    threshold). Contrast: with no active scroll-up direction, the cold-path
    restore snaps the reader to the tail."""
    restore = function_body(UI_JS, "_restorePinnedMessageScrollSnapshot")

    def harness(reader_dir: int, chase_active: bool) -> str:
        return f"""
    const el = {{ scrollHeight: 1200, clientHeight: 300, scrollTop: 500 }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _nearBottomCount = 0;
    let _lastScrollTop = null;
    let _lastMessageClientHeight = null;
    let _readerScrollDir = {reader_dir};
    let _readerScrollDirMs = 0;
    let now = 0;
    global.performance = {{ now: () => now }};
    let _smoothFollowRAF = {1 if chase_active else 0};
    {_glide_consts()}
    {restore}
    const snap = {{ pinned: true, userUnpinned: false, top: 480, bottom: 20, scrollHeight: 1180 }};
    const ret = _restorePinnedMessageScrollSnapshot(snap);
    console.log(JSON.stringify({{
      ret, scrollTop: el.scrollTop, scrollPinned: _scrollPinned,
      userUnpinned: _messageUserUnpinned, nearBottomCount: _nearBottomCount
    }}));
    """

    # Active scroll-up: position preserved, auto-follow released.
    m_up = _run_node(harness(reader_dir=-1, chase_active=False))
    assert m_up["ret"] is True, f"Snapshot restore must handle the mid-up-scroll case: {m_up}"
    assert m_up["scrollTop"] == 500, (
        f"Chunk landing mid-up-scroll moved the reader (scrollTop={m_up['scrollTop']} "
        f"vs 500): the directional guard must preserve their position."
    )
    assert m_up["scrollPinned"] is False and m_up["nearBottomCount"] == 0, (
        f"Auto-follow must be released for the up-scrolling reader: {m_up}"
    )
    # Contrast: no active direction, cold path — reader is snapped to the tail.
    m_cold = _run_node(harness(reader_dir=0, chase_active=False))
    assert m_cold["scrollTop"] == 900, (
        f"Cold-path restore must land the pinned reader on the post-rebuild tail "
        f"(maxTop=900): {m_cold}"
    )
    assert m_cold["scrollPinned"] is True and m_cold["userUnpinned"] is False, (
        f"Cold-path restore keeps the reader pinned: {m_cold}"
    )


@_node_tests
def test_active_chase_restore_does_not_replay_stale_snapshot_top():
    """A delayed restore must not move an active chase back to its older top."""
    restore = function_body(UI_JS, "_restorePinnedMessageScrollSnapshot")
    script = f"""
    const el = {{ scrollHeight: 1200, clientHeight: 300, scrollTop: 900 }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _nearBottomCount = 0;
    let _lastScrollTop = null;
    let _lastMessageClientHeight = null;
    let _readerScrollDir = 0;
    let _readerScrollDirMs = 0;
    let now = 0;
    global.performance = {{ now: () => now }};
    let _smoothFollowRAF = 1;
    {_glide_consts()}
    {restore}
    const snap = {{ pinned: true, userUnpinned: false, top: 899, bottom: 1, scrollHeight: 1200 }};
    const ret = _restorePinnedMessageScrollSnapshot(snap);
    console.log(JSON.stringify({{
      ret, scrollTop: el.scrollTop, lastScrollTop: _lastScrollTop, pinned: _scrollPinned
    }}));
    """
    m = _run_node(script)
    assert m["ret"] is True, m
    assert m["scrollTop"] == 900, (
        f"Active chase was pulled back to stale snapshot top {m['scrollTop']} instead of 900: {m}"
    )
    assert m["lastScrollTop"] == 900 and m["pinned"] is True, m


@_node_tests
def test_live_stream_idle_chase_does_not_replay_stale_snapshot_top():
    """A live turn with an idle chase must not restore an older snapshot top.

    This is the delayed-restore window after a tool/search status settles: the
    reader is already farther down than the snapshot, so replaying that older
    top moves the viewport up before the next follow writes pull it back down.
    """
    restore = function_body(UI_JS, "_restorePinnedMessageScrollSnapshot")
    script = f"""
    const el = {{ scrollHeight: 1200, clientHeight: 300, scrollTop: 900 }};
    function $(id) {{ return el; }}
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _nearBottomCount = 0;
    let _lastScrollTop = null;
    let _lastMessageClientHeight = null;
    let _readerScrollDir = 0;
    let _readerScrollDirMs = 0;
    global.performance = {{ now: () => 0 }};
    let _smoothFollowRAF = 0;
    const S = {{ activeStreamId: 'stream', busy: true, session: {{session_id: 'sid'}} }};
    const document = {{ getElementById: (id) => id === 'liveAssistantTurn' ? {{}} : null }};
    {_glide_consts()}
    {restore}
    const snap = {{ pinned: true, userUnpinned: false, top: 850, bottom: 20, scrollHeight: 1180 }};
    const ret = _restorePinnedMessageScrollSnapshot(snap);
    console.log(JSON.stringify({{ ret, scrollTop: el.scrollTop, lastScrollTop: _lastScrollTop, pinned: _scrollPinned }}));
    """
    m = _run_node(script)
    assert m["ret"] is True, m
    assert m["scrollTop"] == 900, (
        f"Idle-chase live-stream restore replayed stale snapshot top 850 instead of preserving 900: {m}"
    )
    assert m["lastScrollTop"] == 900 and m["pinned"] is True, m


@_node_tests
def test_touch_intent_stops_chase_then_schedules_guarded_retry():
    chase = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
    let frames = [];
    let timers = [];
    let _smoothFollowRAF = 0;
    let _smoothFollowVel = 0;
    let _smoothFollowAccel = 0;
    let _messageUserUnpinned = false;
    let _scrollPinned = true;
    let _recentMessageTouchScrollIntent = () => true;
    let _recentMessageWheelIntent = () => false;
    let _recentMessageKeyScrollIntent = () => false;
    const performance = {{ now: () => 0 }};
    function requestAnimationFrame(cb) {{ frames.push(cb); return frames.length; }}
    function cancelAnimationFrame() {{}}
    function setTimeout(cb, delay) {{ timers.push({{ cb, delay }}); return timers.length; }}
    function clearTimeout() {{}}
    const el = {{ scrollTop:0, scrollHeight:1000, clientHeight:300, offsetHeight:1000 }};
    const S = {{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
    let _loadSessionGeneration=1;
    const document = {{getElementById:(id)=>id==='messages'?el:null}};
    {chase}
    function reset(pinned) {{
      _smoothFollowRAF = 0;
      _smoothFollowVel = 0;
      _smoothFollowAccel = 0;
      _messageUserUnpinned = !pinned;
      _scrollPinned = pinned;
      frames = [];
      timers = [];
      _recentMessageTouchScrollIntent = () => true;
    }}
    reset(true);
    _smoothFollowBottom(el);
    frames.shift()(0);
    const tapStopped = {{ raf:_smoothFollowRAF, timerCount:timers.length, frameCount:frames.length }};
    _recentMessageTouchScrollIntent = () => false;
    if(timers.length) {{ timers.shift().cb(); }}
    const tapRestarted = {{ raf:_smoothFollowRAF, frameCount:frames.length }};
    reset(false);
    _smoothFollowBottom(el);
    frames.shift()(0);
    const unpinned = {{ raf:_smoothFollowRAF, timerCount:timers.length }};
    console.log(JSON.stringify({{ tapStopped, tapRestarted, unpinned }}));
    """
    result = _run_node(script)
    assert result["tapStopped"]["timerCount"] == 1, result
    assert result["tapRestarted"]["frameCount"] == 1, result
    assert result["unpinned"]["timerCount"] == 0, result


@_node_tests
def test_watchdog_expires_direction_and_resets_on_session_switch():
    watch = function_body(UI_JS, "_watchScrollDirection")
    reset = function_body(UI_JS, "_resetScrollDirectionTracker")
    script = f"""
    let now = 1000;
    const performance = {{ now:()=>now }};
    const el = {{ scrollTop:100 }};
    const document = {{ getElementById:(id)=>id==='messages'?el:null }};
    const window = {{}};
    function requestAnimationFrame() {{}}
    function clearTimeout() {{}}
    function _cancelMessageJumpScroll() {{}}
    function _clearNewMessageScrollCue() {{}}
    let _readerScrollDir = -1;
    let _readerScrollDirMs = 1000;
    {_glide_consts()}
    let _watchLastTop = null;
    const _scrollDirWatch = [];
    let _scrollDirWatchRAF = 0, _scrollDirWatchActive = true;
    let _lastScrollTop = null, _lastMessageClientHeight = null, _lastMessageScrollHeight = null;
    let _messageScrollInputTailHeight = null;
    let _messageScrollInputTailConsumedGeneration = 0, _messageScrollInputTailGeneration = 0;
    let _messageUserUnpinned = false, _scrollPinned = true, _nearBottomCount = 0;
    let _touchStartY = null, _messageTouchScrollActive = false, _lastMessageTouchScrollIntentMs = -Infinity;
    let _lastMessageWheelIntentMs = -Infinity, _lastMessageScrollIntentMs = -Infinity, _lastMessageKeyScrollIntentMs = -Infinity;
    let _deferredOlderMessagesTimer = 0;
    {watch}
    {reset}
    _watchScrollDirection();
    now = 1700;
    el.scrollTop = 200;
    _watchScrollDirection();
    const expiredWarnings = _scrollDirWatch.length;
    _readerScrollDir = -1;
    _readerScrollDirMs = 1000;
    _watchLastTop = 200;
    _resetScrollDirectionTracker();
    console.log(JSON.stringify({{ expiredWarnings, dir:_readerScrollDir, dirMs:_readerScrollDirMs, watchLastTop:_watchLastTop }}));
    """
    result = _run_node(script)
    assert result["expiredWarnings"] == 0, result
    assert result["dir"] == 0 and result["dirMs"] is None and result["watchLastTop"] is None, result