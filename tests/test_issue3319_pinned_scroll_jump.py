"""Regression coverage for #3319: pinned chat should recover after DOM rebuilds.

The recovery assertions are behavioral (executed in node against the real
production function bodies): a pinned reader far from the bottom must reach the
true tail through scrollIfPinned()'s settle path without a redundant
pre-write, and the settle path must keep retrying after the next layout frame.
"""
import json
import re
import subprocess

import pytest

from pathlib import Path

from tests._jsfn import node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")

NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _extract_fn(src: str, name: str) -> str:
    marker = f"function {name}"
    start = src.find(marker)
    assert start >= 0, f"{name} not found"
    brace = src.find("{", start)
    assert brace >= 0, f"{name} body not found"
    depth = 0
    for i in range(brace, len(src)):
        ch = src[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"{name} body did not close")


def _glide_consts():
    """The module-level Glide chase tuning constants _smoothFollowBottom reads.

    Extracted from source so the node harnesses stay in sync with the real values
    (the extracted function body does not include the module-level consts).
    """
    return "\n".join(re.findall(r"^(?:const GLIDE_[A-Z_]+|const READER_DIRECTION_WINDOW_MS)=[\d.]+;", UI_JS, re.M))


def test_scroll_to_bottom_retries_after_next_layout_frame():
    fn = _extract_fn(UI_JS, "_setMessageScrollToBottom")
    # Bottom-follow delegates to the shared Glide core (_moveMessages): a hard snap
    # (instant) or the continuous rAF-eased chase (_smoothFollowBottom) on the growing
    # tail. The core runs the move once on the hot path and retries it on the next
    # layout frame so a DOM rebuild that grows the transcript after the first write
    # doesn't strand a pinned reader (#3319).
    assert "_moveMessages(" in fn
    core = _extract_fn(UI_JS, "_moveMessages")
    assert "_smoothFollowBottom(el" in core
    assert "requestAnimationFrame(()=>{" in core
    assert "_lastScrollTop=el.scrollTop;" in core


@_node_tests
def test_smooth_follow_bottom_chases_to_tail_and_stops_on_unpin():
    """_smoothFollowBottom eases toward the bottom each frame and stops when the
    reader scrolls away (sticky-unpin), so streaming follow never fights the reader
    and never strands a pinned conversation mid-transcript."""
    fn_src = _extract_fn(UI_JS, "_smoothFollowBottom")
    # 1) the chase converges to the tail (reaches the latest message)
    script_a = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
const _msgInner={{ appendChild(c){{ c.parentNode=_msgInner; }} }};
const el={{ scrollHeight:1000, clientHeight:300, scrollTop:0, querySelector:(s)=>(s==='.messages-inner'?_msgInner:null) }};
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{ createElement:()=>({{ className:'', style:{{}}, setAttribute(){{}}, parentNode:null }}), getElementById:(id)=>id==='messages'?el:null }};
{_glide_consts()}
{fn_src}
_smoothFollowBottom(el);
let steps=0;
while(pending.length && steps<500){{ const cb=pending.shift(); cb(); steps++; }}
const target=el.scrollHeight-el.clientHeight;
console.log(JSON.stringify({{reached: el.scrollTop>=target-1, scrollTop:el.scrollTop, target, steps}}));
"""
    ra = subprocess.run([NODE, "-e", script_a], capture_output=True, text=True, timeout=30)
    assert ra.returncode == 0, ra.stderr
    a = json.loads(ra.stdout.strip().splitlines()[-1])
    assert a["reached"], f"chase must reach the tail: {a}"
    # 2) stops immediately when the reader scrolls away (sticky-unpin)
    script_b = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let _messageUserUnpinned=true; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
const _msgInner={{ appendChild(c){{ c.parentNode=_msgInner; }} }};
const el={{ scrollHeight:1000, clientHeight:300, scrollTop:0, querySelector:(s)=>(s==='.messages-inner'?_msgInner:null) }};
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{ createElement:()=>({{ className:'', style:{{}}, setAttribute(){{}}, parentNode:null }}), getElementById:(id)=>id==='messages'?el:null }};
{_glide_consts()}
{fn_src}
_smoothFollowBottom(el);
let steps=0;
while(pending.length && steps<500){{ const cb=pending.shift(); cb(); steps++; }}
console.log(JSON.stringify({{stoppedAtTop: el.scrollTop===0, steps}}));
"""
    rb = subprocess.run([NODE, "-e", script_b], capture_output=True, text=True, timeout=30)
    assert rb.returncode == 0, rb.stderr
    b = json.loads(rb.stdout.strip().splitlines()[-1])
    assert b["stoppedAtTop"], f"chase must stop when reader unpins: {b}"


@_node_tests
def test_smooth_follow_bottom_lands_on_actual_bottom_not_stale():
    """The fine-scroll chase must finish on the ACTUAL bottom, not a stale one.

    When the chase converges against a collapsed scrollHeight (virtualized
    content-visibility rows still reporting zero intrinsic-size reserves), it
    lands above the real tail and stops. The bottom recheck must then resume the
    chase once layout settles and carry it to the true bottom -- the "fine scroll
    loses the bottom" bug (reader stranded short, forced to scroll manually)."""
    fn_src = _extract_fn(UI_JS, "_smoothFollowBottom")
    recheck_src = _extract_fn(UI_JS, "_scheduleBottomRecheck")
    script = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let timers=[];
global.setTimeout=(cb,ms)=>{{ timers.push(cb); return timers.length; }};
global.clearTimeout=()=>{{}};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0; let _bottomRecheckTimer=0;
// The element starts with a COLLAPSED scrollHeight: only a 20px scrollable tail.
const _msgInner={{ appendChild(c){{ c.parentNode=_msgInner; }} }};
const el={{ scrollHeight:320, clientHeight:300, scrollTop:0, querySelector:(s)=>(s==='.messages-inner'?_msgInner:null) }};
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{ createElement:()=>({{ className:'', style:{{}}, setAttribute(){{}}, parentNode:null }}), getElementById:(id)=>id==='messages'?el:null }};
{_glide_consts()}
{fn_src}
{recheck_src}
_smoothFollowBottom(el);
let steps=0;
while(pending.length && steps<500){{ const cb=pending.shift(); cb(); steps++; }}
const staleBottom=el.scrollHeight-el.clientHeight;
const convergedAt=el.scrollTop;
// The virtualized rows lay out: the real tail is far below where we stopped.
el.scrollHeight=1000;
// Fire the pending bottom-recheck timer (the 150ms settle).
const fired=timers.splice(0);
fired.forEach(cb=>cb());
// Run the resumed chase to convergence against the real bottom.
steps=0;
while(pending.length && steps<500){{ const cb=pending.shift(); cb(); steps++; }}
const actualBottom=el.scrollHeight-el.clientHeight;
console.log(JSON.stringify({{
  staleBottom, convergedAt, actualBottom,
  landedOnActual: el.scrollTop>=actualBottom-1,
  stoppedShortBeforeRecheck: convergedAt<actualBottom-1
}}));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["stoppedShortBeforeRecheck"], (
        f"the collapsed-scrollHeight chase must stop short of the real tail first: {out}"
    )
    assert out["landedOnActual"], (
        f"the bottom recheck must carry the chase to the ACTUAL bottom, not the "
        f"stale one: {out}"
    )


def _run_scroll_if_pinned(*, bottom_distance: int) -> dict:
    """Run the real scrollIfPinned body against mocked collaborators.

    Counts direct tail writes (`_setMessageScrollToBottom`) versus settle-path
    invocations (`_settleMessageScrollToBottom`), so the executed behavior —
    not a source literal — pins the recovery contract.
    """
    fn_src = _extract_fn(UI_JS, "scrollIfPinned")
    script = f"""
let directWrites=0;
let settleCalls=0;
let _scrollPinned=true;
let _messageUserUnpinned=false;
let _nearBottomCount=0;
const window={{_autoScrollFollow:true}};
const _messageBottomDistance=()=>{bottom_distance};
const _recentMessageWheelIntent=()=>false;
const _recentMessageKeyScrollIntent=()=>false;
const _recentMessageTouchScrollIntent=()=>false;
const _recentNonMessageScrollIntent=()=>false;
const _setMessageScrollToBottom=()=>{{directWrites++;}};
const _settleMessageScrollToBottom=()=>{{settleCalls++;}};
{_glide_consts()}
{fn_src}
scrollIfPinned();
console.log(JSON.stringify({{directWrites,settleCalls}}));
"""
    result = subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@_node_tests
def test_scroll_if_pinned_recovers_when_far_from_bottom():
    """A pinned reader left far above the tail after a DOM rebuild recovers: the
    settle path runs (its sync write + ResizeObserver retry re-anchor the tail)
    exactly once, with no duplicate direct pre-write on the hot path."""
    observed = _run_scroll_if_pinned(bottom_distance=1000)
    assert observed == {"directWrites": 0, "settleCalls": 1}, (
        "scrollIfPinned() must delegate the single initial bottom write to the "
        "settle path — a separate pre-write doubles scrollTop writes in the "
        "streaming hot path (the settle's sync write + observer retry already "
        "anchor and re-anchor the tail)."
    )


@_node_tests
def test_scroll_if_pinned_delegates_near_bottom_recovery_to_settle():
    """Same contract when the rebuild left the reader just past the tail: the
    settle path is the only writer, so recovery never duplicates writes."""
    observed = _run_scroll_if_pinned(bottom_distance=4)
    assert observed == {"directWrites": 0, "settleCalls": 1}


@_node_tests
def test_converged_reader_follows_new_content_after_restart():
    """After the chase converges and stops, new content must still be followed.

    Joe's report: "when you catch up to end and new content is printed to the
    stream, it will not stay with the new content and I will have to manually
    scroll." Root cause: the convergence stop did not reset el.__smoothChaseStart,
    so on the NEXT restart (new content lands) chaseAge was already >=500 from the
    previous chase. The chase converged on the COLLAPSED scrollHeight (the new rows
    had not laid out yet), readerAtBottom was true at the collapsed bottom, and it
    stopped immediately -- stranding the reader above the new tail. The fix resets
    __smoothChaseStart on stop so each restart gets a fresh 500ms minimum, letting
    the virtualized rows lay out and the chase glide to the REAL tail.

    Simulated with a fake clock so the 500ms minimum is real: phase 1 converges at
    the collapsed tail and stops; phase 2 restarts while the rows are still
    collapsed, the rows lay out mid-chase, and the reader must reach the real tail.
    """
    fn_src = _extract_fn(UI_JS, "_smoothFollowBottom")
    recheck_src = _extract_fn(UI_JS, "_scheduleBottomRecheck")
    script = f"""
let now=1000;
global.performance={{ now:()=>now }};
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let timers=[];
global.setTimeout=(cb,ms)=>{{ timers.push(cb); return timers.length; }};
global.clearTimeout=()=>{{}};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0; let _bottomRecheckTimer=0;
// Collapsed transcript: only a 20px scrollable tail.
const _msgInner={{ appendChild(c){{ c.parentNode=_msgInner; }} }};
const el={{ scrollHeight:320, clientHeight:300, scrollTop:0, querySelector:(s)=>(s==='.messages-inner'?_msgInner:null) }};
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{ createElement:()=>({{ className:'', style:{{}}, setAttribute(){{}}, parentNode:null }}), getElementById:(id)=>id==='messages'?el:null }};
{_glide_consts()}
{fn_src}
{recheck_src}
// Phase 1: chase converges at the collapsed tail (20px) and stops.
_smoothFollowBottom(el);
let steps=0;
while(pending.length && steps<2000){{ const cb=pending.shift(); now+=16; cb(now); steps++; }}
const convergedAt=el.scrollTop;
const stoppedAfterFirstChase=(_smoothFollowRAF===0);
// Phase 2: new content lands but the virtualized rows are still collapsed; the
// chase restarts (scrollIfPinned -> settle -> _setMessageScrollToBottom -> chase).
// The MIN_FOLLOW_VELOCITY floor keeps |vel|>=1 for a few frames, so the no-fix
// chase reaches the convergence stop ~7 frames in and stops at the collapsed
// height. The rows lay out at step 10 — AFTER that stop — so without the fix the
// reader is stranded at 20px while the real tail is 700px below.
_smoothFollowBottom(el);
let steps2=0;
while(pending.length && steps2<2000){{
  const cb=pending.shift(); now+=16; cb(now); steps2++;
  if(steps2===10){{ el.scrollHeight=1000; }} // virtualized rows lay out mid-chase
}}
// The rows have laid out by now even if the chase stopped early.
el.scrollHeight=1000;
const actualBottom=el.scrollHeight-el.clientHeight; // 700
console.log(JSON.stringify({{
  convergedAt, stoppedAfterFirstChase,
  finalScrollTop: el.scrollTop, actualBottom,
  landedOnRealTail: el.scrollTop>=actualBottom-1
}}));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["stoppedAfterFirstChase"], f"the first chase must converge and stop: {out}"
    assert out["landedOnRealTail"], (
        f"after a restart, a pinned reader must follow new content to the REAL tail, "
        f"not be stranded at the collapsed height: {out}"
    )
