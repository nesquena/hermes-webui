"""Regression tests for the streaming vibration fix (Joe, 2026-12-21, REDO).

Joe reported a residual 4-10px vibration during long streams that stops when he
manually scrolls. Cause: virtualization rebuilds an off-screen user row as a
fresh element, discarding content-visibility's remembered size, so it falls back
to the flat contain-intrinsic-size estimate — a few px off from the real painted
height. scrollHeight dips, the browser clamps the pinned reader, and the chase
either creeps back at GLIDE_CREEP_VEL (0.25px/frame — a visible 0.3-0.7s wobble)
or strands the reader above the tail.

The first fix (tail-floor spacer + clamp-recovery snap + per-frame floor lift)
blanked Joe's screen and was rolled back on 2026-12-21: the per-frame lift
LATCHED transient rebuild spikes (scrollHeight jumping to 1300 during a
virtualization rebuild), and when the spike re-collapsed the floor stayed at the
spike height — the reader was held hundreds of px in blank space below the real
last message.

The redo keeps the spacer and the one-frame snap but gates the floor:

1. Clamp-recovery accumulator (ui.js, creep branch): while the raw tail is below
   the established floor (a collapse), pin the float accumulator to the clamped
   position — no creep overshoot. The moment the height recovers to the floor,
   snap to the tail in ONE frame instead of creeping 0.25px/frame.
2. Bottom spacer (ui.js, chase target): when scrollHeight collapses below
   floor+clientHeight, grow a spacer at the end of the scroller so scrollHeight
   never dips below the floor and the browser never clamps the reader up.
3. LARGE-DIP RESET (GLIDE_FLOOR_RESET_PX): when the REAL content collapses far
   below the floor (spike re-collapse, worklog settle shrink), drop the floor to
   the real tail so the spacer shrinks and the reader is never held in blank
   space. Small dips (Joe's 4-10px vibration) keep the floor.
4. SETTEE-GATED LIFT: the floor ratchets up ONLY when the chase converges on the
   live tail — a settled-tail observation. Transient spikes never converge (the
   reader is still below them), so they never latch.

All tests run the real extracted _smoothFollowBottom through node with a
synthetic 60Hz clock, so they fail on the pre-fix tree and pass only on the
fixed tree. Tests 3 and 4 use a browser-faithful clamping scrollTop setter (the
setter clamps to [0, scrollHeight - clientHeight], like a real DOM), so the
spike-latch and blank-stranding failures are reproduced exactly as Joe saw them.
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


# Shared harness prologue: synthetic 60Hz clock, mini-DOM on el, live-stream state.
# The chase re-arms requestAnimationFrame every frame, so we drive it by shifting
# callbacks off a queue and advancing the clock. step() is called with no ts, so
# dt falls back to 1/60 (the function's NaN guard).
_PROLOGUE = """
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{ pending.push(cb); return ++raf; };
global.cancelAnimationFrame=()=>{};
let now=0;
global.performance={ now:()=>now };
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=0; let _lastMessageClientHeight=0;
let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
let S={ session:{session_id:'sid'}, activeStreamId:'s1', busy:true };
let _loadSessionGeneration=1;
function _recentMessageWheelIntent(){ return false; }
function _recentMessageTouchScrollIntent(){ return false; }
function _recentMessageKeyScrollIntent(){ return false; }
const document={
  getElementById(id){ return id==='messages'?el:null; },
  createElement(){ return { style:{}, className:'', setAttribute(){}, parentNode:null }; }
};
function frame(){ const cb=pending.shift(); if(cb) cb(); now+=16; }
"""

# Browser-faithful clamping element: scrollHeight is a getter (real content +
# spacer), and the scrollTop setter clamps to [0, scrollHeight - clientHeight]
# exactly like a real DOM. Same pattern as tests/test_repro_worklog_settle_shrink.py.
_CLAMPED_EL = """
const el={
  _realH:__REALH__, clientHeight:300, _scrollTop:__TOP__,
  __smoothTailFloor:__FLOOR__, __smoothTailFloorSid:'sid', children:[],
  get scrollHeight(){ return this._realH + (this.__tailFloorSpacerH||0); },
  querySelector(sel){ return null; },
  appendChild:function(child){ child.parentNode=el; el.children.push(child); }
};
Object.defineProperty(el,'scrollTop',{
  get(){ return this._scrollTop; },
  set(v){ const maxTop=Math.max(0,this.scrollHeight-this.clientHeight);
          this._scrollTop=Math.max(0,Math.min(v,maxTop)); }
});
"""


def _clamped_el(real_h: int, top: int, floor: int) -> str:
    return (_CLAMPED_EL
            .replace("__REALH__", str(real_h))
            .replace("__TOP__", str(top))
            .replace("__FLOOR__", str(floor)))


@_node_tests
def test_clamp_recovery_pins_accumulator_while_clamped_and_snaps_on_recovery():
    """A pinned follower whose scrollHeight collapsed a few px (virtualized row
    losing its remembered size) must have the float accumulator PINNED to the
    clamped position while collapsed — no creep overshoot — and must snap to the
    tail in ONE frame when the height recovers, not creep 0.25px/frame."""
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
{_PROLOGUE}
{_glide_consts()}
{fn_src}
// Floor established at 700 (maxTop of the 1000px scroller), reader pinned at tail.
const el={{ scrollHeight:1000, clientHeight:300, scrollTop:700,
  __smoothTailFloor:700, __smoothTailFloorSid:'sid', children:[],
  querySelector(sel){{ return null; }} }};
el.appendChild=function(child){{ child.parentNode=el; el.children.push(child); }};
_smoothFollowBottom(el);   // arm the chase (accumulator seeded to scrollTop=700)

// Phase 1 — collapse: virtualization drops scrollHeight 1000 -> 992 and the
// browser clamps the pinned reader down to the new maxTop (692).
el.scrollHeight=992; el.scrollTop=692;
frame();
const posWhileClamped=el.__smoothFollowPos;
const topWhileClamped=el.scrollTop;

// Phase 2 — recovery: height comes back to 1000. The chase must snap to the tail
// (700) in this single frame.
el.scrollHeight=1000;
frame();
const topAfterRecovery=el.scrollTop;
console.log(JSON.stringify({{ posWhileClamped, topWhileClamped, topAfterRecovery }}));
"""
    m = _run_node(script)
    assert m["posWhileClamped"] == 692, (
        f"While collapsed (raw tail 692 < floor 700) the accumulator must be pinned "
        f"to the clamped position 692, got {m['posWhileClamped']}. A creeping "
        f"accumulator overshoots the clamp and is the visible wobble."
    )
    assert m["topWhileClamped"] == 692, (
        f"Reader must hold the clamped position 692 during the collapse, "
        f"got {m['topWhileClamped']}."
    )
    assert m["topAfterRecovery"] == 700, (
        f"When scrollHeight recovers to the floor the chase must snap to the tail "
        f"(700) in one frame, got {m['topAfterRecovery']}. Creeping at 0.25px/frame "
        f"would leave it far short — the 0.3-0.7s wobble Joe reported."
    )


@_node_tests
def test_tail_floor_spacer_holds_scrollHeight_at_the_floor():
    """When scrollHeight collapses below floor+clientHeight, the bottom spacer must
    grow so the scroller's effective height never dips below the floor — the belt
    to the clamp-recovery accumulator's suspenders. The reader is never clamped up
    because the height the browser sees never drops."""
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
{_PROLOGUE}
{_glide_consts()}
{fn_src}
// scrollHeight is a getter: real content height + the spacer's grown height.
const el={{
  _realH:1000, clientHeight:300, scrollTop:700,
  __smoothTailFloor:700, __smoothTailFloorSid:'sid', children:[],
  querySelector(sel){{ return null; }},
  get scrollHeight(){{ return this._realH + (this.__tailFloorSpacerH||0); }},
  appendChild:function(child){{ child.parentNode=el; el.children.push(child); }}
}};
_smoothFollowBottom(el);   // arm

// Collapse the REAL content 1000 -> 992 (a few px, Joe's vibration magnitude).
el._realH=992;
frame();
const effectiveH=el.scrollHeight;          // must never dip below floor+clientHeight
const spacerH=el.__tailFloorSpacerH||0;
const spacerCreated=!!el.__tailFloorSpacer;
console.log(JSON.stringify({{ effectiveH, spacerH, spacerCreated, floorPlusClient:700+300 }}));
"""
    m = _run_node(script)
    assert m["spacerCreated"], (
        "A tail-floor spacer must be created when scrollHeight collapses below "
        f"floor+clientHeight: {m}"
    )
    assert m["spacerH"] == 8, (
        f"The spacer must grow by exactly the deficit (floor 700 + clientHeight 300 "
        f"- realH 992 = 8px), got {m['spacerH']}."
    )
    assert m["effectiveH"] >= m["floorPlusClient"], (
        f"The spacer must hold the scroller's effective height at or above "
        f"floor+clientHeight ({m['floorPlusClient']}) so the browser never clamps the "
        f"reader up; effective height was {m['effectiveH']}."
    )


@_node_tests
def test_transient_rebuild_spike_does_not_latch_the_tail_floor():
    """REDO guard 1 (the screen-blanking rollback): a transient rebuild spike —
    scrollHeight jumping 1000 -> 1300 while the reader is still below it — must
    NOT latch the tail floor at the spike height. When the spike re-collapses
    (1300 -> 992, below the floor), the floor stays at the established tail, the
    spacer fills only the small deficit, and the reader snaps back to the REAL
    tail in one frame — never held in blank space below the last message.

    On the rolled-back per-frame-lift code the floor latches at 1000 and the
    reader is stranded ~300px in blank space; on the pre-fix tree there is no
    snap and the reader creeps 0.25px/frame (Joe's wobble)."""
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
{_PROLOGUE}
{_glide_consts()}
{fn_src}
{_clamped_el(1000, 700, 700)}
_smoothFollowBottom(el);   // arm, reader pinned at tail 700
frame();                   // steady-state frame at the tail

// Transient rebuild spike: real content jumps 1000 -> 1300. The chase starts
// climbing toward the spike tail (1000) but never converges — the reader is
// still far below it.
el._realH=1300;
for(let i=0;i<5;i++) frame();
const floorAfterSpike=el.__smoothTailFloor;

// Virtualization re-collapses the spike BELOW the floor: 1300 -> 992. The
// browser clamps the pinned reader down to the new maxTop (692).
el._realH=992;
el.scrollTop=el.scrollTop;   // browser clamp on layout change
frame();
const topClamped=el.scrollTop;
const accWhileClamped=el.__smoothFollowPos;

// Height recovers to the established tail: 992 -> 1000. One-frame snap.
el._realH=1000;
frame();
const topRecovered=el.scrollTop;
const spacerH=el.__tailFloorSpacerH||0;
console.log(JSON.stringify({{ floorAfterSpike, topClamped, accWhileClamped, topRecovered, spacerH }}));
"""
    m = _run_node(script)
    assert m["floorAfterSpike"] <= 705, (
        f"The transient spike must NOT latch the tail floor at the spike height. "
        f"Floor after spike was {m['floorAfterSpike']} (established tail is 700); "
        f"latching at 1000 strands the reader in blank space when the spike "
        f"re-collapses — the screen-blanking rollback."
    )
    assert m["topClamped"] == 692, (
        f"While collapsed below the floor the reader must hold the clamped "
        f"position 692, got {m['topClamped']}."
    )
    assert m["accWhileClamped"] == 692, (
        f"While collapsed the float accumulator must be PINNED to the clamped "
        f"position 692, got {m['accWhileClamped']}. An accumulator that overshoots "
        f"the clamp (pre-fix: ~703) is the wobble source — every partial height "
        f"recovery jumps the reader to the clamped overshoot position."
    )
    assert m["topRecovered"] == 700, (
        f"When the height recovers the reader must snap to the REAL tail (700) in "
        f"one frame, got {m['topRecovered']}. A latched floor would hold it at the "
        f"spike height (blank space); a missing snap leaves it creeping at "
        f"0.25px/frame (Joe's wobble)."
    )
    assert m["spacerH"] <= 8, (
        f"The spacer must fill only the small deficit (floor 700 + clientHeight "
        f"300 - realH 1000 = 0 once recovered; 8px while collapsed), got "
        f"{m['spacerH']}. A latched floor would hold a ~300px spacer — blank space."
    )


@_node_tests
def test_large_collapse_resets_the_floor_to_real_content():
    """REDO guard 2 (large-dip reset): when the REAL content collapses FAR below
    the floor — a worklog settle shrinking the transcript, a spike re-collapsing
    for good — the floor was latched on a height the content no longer has. The
    floor must drop to the real tail, the spacer must shrink to nothing, and the
    reader must end at the REAL tail — never held in blank space.

    A few-px dip (Joe's 4-10px vibration) keeps the floor (test 1/2); a large
    dip (here 700 -> 500, a 200px drop) resets it."""
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
{_PROLOGUE}
{_glide_consts()}
{fn_src}
{_clamped_el(1000, 700, 700)}
_smoothFollowBottom(el);   // arm, floor established at 700, reader pinned at tail
frame();                   // steady-state frame

// Large collapse: real content 1000 -> 800. Real tail drops to 500 — a 200px
// drop, far below the GLIDE_FLOOR_RESET_PX threshold (60). The browser clamps
// the pinned reader down to the new maxTop (500).
el._realH=800;
el.scrollTop=el.scrollTop;   // browser clamp on layout change
frame();
const floorAfter=el.__smoothTailFloor;
const topAfter=el.scrollTop;
const spacerH=el.__tailFloorSpacerH||0;
console.log(JSON.stringify({{ floorAfter, topAfter, spacerH }}));
"""
    m = _run_node(script)
    assert m["floorAfter"] == 500, (
        f"The floor must reset to the real tail (500) after a large collapse, got "
        f"{m['floorAfter']}. Stuck at 700 the chase would hold the reader in blank "
        f"space below the real last message."
    )
    assert m["topAfter"] == 500, (
        f"The reader must end at the REAL tail (500), got {m['topAfter']}."
    )
    assert m["spacerH"] == 0, (
        f"The spacer must shrink to nothing once the floor resets to real content, "
        f"got {m['spacerH']}. A stuck floor would hold a 200px spacer — blank space."
    )


@_node_tests
def test_creep_reconciles_external_restore_and_preserves_rounding_fraction():
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    script = f"""
    {_PROLOGUE}
    {_glide_consts()}
    {fn_src}
    const el={{
      scrollHeight:1000, clientHeight:300, scrollTop:690,
      __smoothTailFloor:0, __smoothTailFloorSid:'sid', children:[],
      querySelector(sel){{ return null; }}
    }};
    _smoothFollowBottom(el);
    // An external bottom-relative restore moves the DOM position forward.
    el.scrollTop=695;
    frame();
    const afterRestore=el.scrollTop;
    // Simulate browser rounding of a fractional accumulator to an integer.
    el.__smoothFollowPos=695.25;
    el.scrollTop=695;
    frame();
    const afterRounding=el.scrollTop;
    console.log(JSON.stringify({{ afterRestore, afterRounding }}));
    """
    m = _run_node(script)
    assert m["afterRestore"] == 695.25, m
    assert m["afterRounding"] == 695.5, m