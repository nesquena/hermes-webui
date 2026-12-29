"""Regression coverage for the BASIC composer flow — the things Joe exercises
every single turn, measured on the live WebUI:

    typing feedback  ->  Enter  ->  prompt displayed  ->  response scrolls up
                       smoothly  ->  bottom of content visible at the end.

Live measurements that motivated this module (heavy session, browser harness):

    typing input handler          median 0.10ms, max 0.90ms   (NOT the stall)
    Enter -> prompt text in DOM   ~23ms (optimistic renderMessages, no server wait)
    idle frame gaps (24 rows)     median 17ms, max 40ms, zero freezes

The periodic 3-4s typing stall Joe reports scales with the RENDERED transcript
(the worklog / anchor rebuild), not the input handler — the input handler is
sub-millisecond. The deterministic pieces of the flow are pinned here so a
regression in any of them fails loudly instead of surfacing as "it feels laggy".

Coverage:
  1. typing feedback: the #msg input listener is wired to refresh the send
     button, schedule the composer auto-resize, and persist the draft.
  2. Enter triggers send(): the composer keydown handler routes a plain Enter
     to send() with preventDefault.
  3. the typed prompt is displayed OPTIMISTICALLY (renderMessages) BEFORE the
     /api/chat/start round-trip, so Enter never waits on the server to show it.
  4. the response scroll GLIDES up (velocity-eased chase), it does not jump.
  5. the reader ends on the VISIBLE bottom (lands on the actual tail).
  6. the chase never YANKS the reader UP when they have scrolled past a
     collapsed scrollHeight target ("can't scroll down, it keeps pushing me up").
  7. the chase YIELDS to the reader's manual scrolling instead of fighting it.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")

NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_chase(setup: str, body: str) -> dict:
    """Run the real _smoothFollowBottom in a node sandbox and return its log.

    ``setup`` declares the mocked globals/collaborators; ``body`` runs after the
    chase function is defined. The chase function body itself is injected by the
    caller via the ``{fn_src}`` placeholder in ``body``.
    """
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    recheck_src = function_body(UI_JS, "_scheduleBottomRecheck")
    # The module-level Glide tuning constants _smoothFollowBottom reads. The
    # extracted function body does not include them, so the harness must declare
    # them — extracted from source so the values stay in sync with ui.js.
    glide_consts = "\n".join(re.findall(r"^(?:const GLIDE_[A-Z_]+|const READER_DIRECTION_WINDOW_MS|const PROGRAMMATIC_SCROLL_VALID_MS)=[\d.]+;", UI_JS, re.M))
    script = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{ pending.push(cb); return ++raf; }};
global.cancelAnimationFrame=()=>{{}};
let timers=[];
global.setTimeout=(cb,ms)=>{{ timers.push(cb); return timers.length; }};
global.clearTimeout=()=>{{}};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=null; let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0; let _bottomRecheckTimer=0;
// Manual-scroll-intent collaborators (the chase yields to these). Default: no
// recent intent, so the chase runs. Individual tests override them.
let _wheelIntent=false, _touchIntent=false, _keyIntent=false;
const _recentMessageWheelIntent=()=>_wheelIntent;
const _recentMessageTouchScrollIntent=()=>_touchIntent;
const _recentMessageKeyScrollIntent=()=>_keyIntent;
{glide_consts}
{setup}
const el={{ scrollHeight:1000, clientHeight:300, scrollTop:0 }};
// Match the browser identity required by deferred ownerless legacy rechecks.
const S={{session:{{session_id:'sid'}},activeStreamId:null,busy:false}};
let _loadSessionGeneration=1;
global.document={{getElementById:(id)=>id==='messages'?el:null}};
{fn_src}
{recheck_src}
{body}
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# ── 1. typing feedback ───────────────────────────────────────────────────────

def test_composer_input_handler_is_wired_for_typing_feedback():
    """Every keystroke must refresh the send button, schedule the composer
    auto-resize, and persist the draft. If any of these is dropped, typing
    feedback stalls or the send button goes stale."""
    start = BOOT_JS.find("$('msg').addEventListener('input'")
    assert start >= 0, "the #msg input listener must exist"
    # Slice the handler body (up to the next addEventListener on #msg).
    end = BOOT_JS.find("addEventListener", start + 10)
    handler = BOOT_JS[start : end if end > start else start + 1200]
    assert "updateSendBtn()" in handler, "keystroke must refresh the send button"
    assert "scheduleComposerAutoResize()" in handler, "keystroke must schedule the composer resize"
    assert "_saveComposerDraft" in handler, "keystroke must persist the draft"


# ── 2. Enter triggers send ───────────────────────────────────────────────────

def test_plain_enter_triggers_send_with_prevent_default():
    """A plain Enter (default send key) must preventDefault and call send().
    Without this the prompt never leaves the composer."""
    start = BOOT_JS.find("$('msg').addEventListener('keydown'")
    assert start >= 0, "the #msg keydown listener must exist"
    end = BOOT_JS.find("});", start)
    handler = BOOT_JS[start : end + 3]
    assert "e.key==='Enter'" in handler, "Enter must be handled"
    # The default (enter) mode path: plain Enter -> preventDefault + send().
    assert "e.preventDefault();send();" in handler or "e.preventDefault(); send();" in handler, (
        "plain Enter must preventDefault and call send()"
    )


# ── 3. prompt displayed optimistically before the server round-trip ──────────

def test_prompt_is_displayed_optimistically_before_chat_start():
    """Enter must show the typed prompt WITHOUT waiting for /api/chat/start.

    send() pushes the user message, flips the send button red, paints a
    provisional (yellow) user row, and calls renderMessages() in the optimistic
    pass, then awaits the POST. If the optimistic render were moved after the
    await (or dropped), the user would stare at an empty composer for the whole
    server round-trip — the 'long delay before it acts' symptom.

    The red-button flip must come BEFORE renderMessages(): renderMessages()
    reconciles every message in the session (measured 763ms cold at ~1000
    messages) even though only ~6 rows are in the DOM, so rendering first froze
    the screen 1.2-1.7s after Return.
    """
    optimistic = "S.messages.push(userMsg);"
    opt_idx = MESSAGES_JS.find(optimistic)
    assert opt_idx >= 0, (
        "the optimistic pass must push the user message and render it immediately"
    )
    window = MESSAGES_JS[opt_idx:opt_idx + 2400]
    assert "setBusy(true)" in window, (
        "the send button must be flipped red in the optimistic pass"
    )
    assert "_appendProvisionalUserRow(userMsg)" in window, (
        "a provisional user row must be painted immediately for instant feedback"
    )
    assert "renderMessages();" in window, (
        "the optimistic pass must still render the transcript"
    )
    # Feedback ordering: red button and provisional row BEFORE the expensive
    # whole-session reconciliation.
    assert window.find("setBusy(true)") < window.find("renderMessages();"), (
        "setBusy(true) must run before renderMessages() so the button turns "
        "red instantly instead of waiting on the full-session reconcile"
    )
    assert window.find("_appendProvisionalUserRow(userMsg)") < window.find("renderMessages();"), (
        "the provisional yellow row must be painted before renderMessages()"
    )
    assert "_stripProvisionalUserRows()" in window, (
        "leftover provisional rows must be stripped so the prompt is not shown twice"
    )
    start_idx = MESSAGES_JS.find("api('/api/chat/start'", opt_idx)
    assert start_idx >= 0, "/api/chat/start must be called after the optimistic pass"
    assert opt_idx < start_idx, (
        "the prompt must be rendered BEFORE the /api/chat/start round-trip, "
        "not after it"
    )


# ── 4. response scroll glides up, does not jump ──────────────────────────────

@_node_tests
def test_response_scroll_glides_up_not_jumps():
    """A large response block (~3200px) must scroll up as a velocity-eased
    GLIDE, not a single jump to the tail. 'the screen scrolls smoothly up'."""
    body = """
_smoothFollowBottom(el);
// Grow the transcript by a big response block: target jumps far below.
el.scrollHeight=4200;  // target = 4200-300 = 3900, gap from 0 is 3900px
let maxDelta=0, prev=el.scrollTop, steps=0;
while(pending.length && steps<2000){
  const cb=pending.shift(); cb(); steps++;
  const delta=el.scrollTop-prev;
  if(delta>maxDelta) maxDelta=delta;
  prev=el.scrollTop;
}
const target=el.scrollHeight-el.clientHeight;
console.log(JSON.stringify({maxDelta, reached:el.scrollTop>=target-1, scrollTop:el.scrollTop, target, steps}));
"""
    out = _run_chase("", body)
    assert out["reached"], f"chase must reach the tail: {out}"
    # maxVel=2000 px/s at ~60Hz => ~33px/frame; 100px is a generous glide bound.
    # A jump would show maxDelta in the thousands (the whole gap in one frame).
    assert out["maxDelta"] <= 100, (
        f"the scroll must glide (<=100px/frame), not jump; max per-frame delta={out['maxDelta']}"
    )
    assert out["steps"] > 5, f"a 3900px gap must take many frames to glide: {out}"


# ── 5. bottom of content visible at the end of the scroll ────────────────────

@_node_tests
def test_reader_ends_on_visible_bottom():
    """Advance the fake clock through the stop window, then exercise the real
    delayed recheck after the virtualized rows grow the transcript."""
    body = """
let now=1000;
global.performance={now:()=>now};
_smoothFollowBottom(el);
el.scrollHeight=4200;  // real tail = 3900
let steps=0;
while(pending.length && steps<2000){
  now += 16;
  const cb=pending.shift(); cb(); steps++;
}
const stopped=_smoothFollowRAF===0;
const recheckQueued=timers.length>0;
// Layout settles further only after the chase has stopped and queued its recheck.
el.scrollHeight=5000;  // real bottom now 4700
const fired=timers.splice(0);
fired.forEach(cb=>cb());
steps=0;
while(pending.length && steps<2000){ now += 16; const cb=pending.shift(); cb(); steps++; }
const actualBottom=el.scrollHeight-el.clientHeight;
console.log(JSON.stringify({landedOnActual:el.scrollTop>=actualBottom-1, scrollTop:el.scrollTop, actualBottom, stopped, recheckQueued}));
"""
    out = _run_chase("", body)
    assert out["stopped"], f"the chase must stop after the fake 500ms guard opens: {out}"
    assert out["recheckQueued"], f"the stopped chase must queue a bottom recheck: {out}"
    assert out["landedOnActual"], (
        f"the reader must end on the visible bottom: {out}"
    )


# ── 6. chase never yanks the reader UP past a collapsed target ───────────────

@_node_tests
def test_chase_never_yanks_reader_up_past_collapsed_target():
    """'I can't scroll down, it keeps pushing me up.'

    When the reader has scrolled DOWN past a collapsed scrollHeight target
    (target small because virtualized rows haven't laid out, reader position
    large), the convergence branch must NOT write scrollTop back up to the
    collapsed target. It only writes when moving down.
    """
    setup = ""
    body = """
el.scrollHeight=3200; el.clientHeight=300; el.scrollTop=3000;
// target = 3200-300 = 2900, which is ABOVE the reader's 3000. diff=-100.
_smoothFollowBottom(el);
let steps=0, minYank=el.scrollTop;
while(pending.length && steps<500){ const cb=pending.shift(); cb(); steps++; if(el.scrollTop<minYank) minYank=el.scrollTop; }
console.log(JSON.stringify({scrollTop:el.scrollTop, minYank, startedAt:3000, neverYankedUp:minYank>=3000}));
"""
    out = _run_chase(setup, body)
    assert out["neverYankedUp"], (
        f"the chase must never pull the reader up to a collapsed target; "
        f"min scrollTop reached {out['minYank']} (started at 3000): {out}"
    )


# ── 7. chase yields to the reader's manual scrolling ─────────────────────────

@_node_tests
def test_chase_yields_to_manual_scrolling():
    """When the reader is actively scrolling the message pane (wheel/touch/key),
    the chase must yield instead of overriding their scrollTop every frame —
    otherwise they cannot read while a response streams."""
    setup = "_wheelIntent=true;"  # reader just scrolled manually
    body = """
_smoothFollowBottom(el);  // target=700, reader at 0
let steps=0;
while(pending.length && steps<500){ const cb=pending.shift(); cb(); steps++; }
console.log(JSON.stringify({scrollTop:el.scrollTop, moved:el.scrollTop>0}));
"""
    out = _run_chase(setup, body)
    assert not out["moved"], (
        f"the chase must yield to manual scrolling and not move the reader; "
        f"scrollTop={out['scrollTop']}"
    )


@_node_tests
def test_active_chase_refreshes_programmatic_latch_after_initial_window():
    """Once the chase is running, its own writes must remain programmatic.

    The initial _moveMessages latch expires after 150 ms, but a long chase can
    still be moving the viewport. Without refreshing that ownership on each
    write, the scroll listener can treat those writes as reader scrolling and
    schedule a virtualized rebuild at exactly the off-screen toolcall boundary.
    """
    setup = f"""
    let now=0;
    global.performance={{now:()=>now}};
    let _programmaticScroll=true;
    let _programmaticScrollSetAt=0;
    {function_body(UI_JS, "_freshProgrammaticScrollActive")}
    """
    body = """
    _smoothFollowBottom(el);
    let steps=0;
    while(pending.length && steps<20){
      now += 16;
      const cb=pending.shift(); cb(); steps++;
    }
    const freshAfterExpiry=_freshProgrammaticScrollActive();
    console.log(JSON.stringify({now, steps, freshAfterExpiry, moved:el.scrollTop>0, scrollTop:el.scrollTop}));
    """
    out = _run_chase(setup, body)
    assert out["moved"], f"the chase harness must actually move the viewport: {out}"
    assert out["freshAfterExpiry"], (
        "An active chase must refresh the programmatic-scroll latch on every "
        f"viewport write; after {out['now']} ms it was stale: {out}"
    )