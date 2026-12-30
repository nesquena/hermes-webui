"""Behavioral regressions for prompt-start and streaming scroll transitions.

These tests execute the production JavaScript rather than only looking for
source strings. The full-render browser geometry check is in
``browser_full_render_scroll_guard.py``; each mutation control below proves the
behavioral assertion can detect the corresponding regression.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body as _extract_fn, node_config
from tests.test_issue9237_forced_skill_retry import (
    HARNESS as SEND_HARNESS,
    SEND_SRC,
    CURRENT_PANE_SRC,
    DRAFT_HELPERS_SRC,
    RECOVER_AND_RESTORE_SRC,
    DEFAULT_TITLE_SRC,
    EDITOR,
)

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _handoff_run(mutate_instant=False):
    """Execute the real prompt-start render decision and scroll wrappers."""
    scroll_after = _extract_fn(UI_JS, "_scrollAfterMessageRender")
    scroll_if = _extract_fn(UI_JS, "scrollIfPinned")
    settle = _extract_fn(UI_JS, "_settleMessageScrollToBottom")
    set_bottom = _extract_fn(UI_JS, "_setMessageScrollToBottom")
    if mutate_instant:
        old = "_settleMessageScrollToBottom(false)"
        assert old in scroll_if
        scroll_if = scroll_if.replace(old, "_settleMessageScrollToBottom(true, true)")
    script = f"""
const moves=[]; const writes=[];
let top=121392.75;
const el={{scrollHeight:122215,clientHeight:822,get scrollTop(){{return top;}},set scrollTop(v){{writes.push(v);top=v;}}}};
function $(id){{return id==='messages'?el:null;}}
const document={{getElementById(id){{return null;}}}};
const window={{_autoScrollFollow:true}};
const S={{busy:true,activeStreamId:null,session:{{session_id:'sid'}}}};
let _messageUserUnpinned=false; let _scrollPinned=true; let _nearBottomCount=0;
let _smoothFollowRAF=0;
let _bottomSettleToken=0; let _settleRAF=0; let _settleRO=null;
let _settleTimer=null; let _settleFinalTimer=null;
function cancelAnimationFrame(){{}}
function _recentNonMessageScrollIntent(){{return false;}}
function _moveMessages(target,opts){{moves.push({{target,opts}});if(opts.instant){{writes.push(target);top=target;}}}}
{scroll_after}
{scroll_if}
{settle}
{set_bottom}
_scrollAfterMessageRender(false,{{top:127677,bottom:0,scrollHeight:128499,pinned:true,userUnpinned:false}});
console.log(JSON.stringify({{moves,writes,top}}));
"""
    return _run_node(script)


@_node_tests
def test_busy_handoff_uses_streaming_follow_not_idle_snap():
    """busy=true/activeStreamId=null must use a chase, not a hard write."""
    result = _handoff_run()
    assert len(result["moves"]) == 1, result
    options = result["moves"][0]["opts"]
    assert options["instant"] is False, result
    assert options["chase"] is True, result
    assert result["writes"] == [], result


@_node_tests
def test_handoff_regression_detects_an_instant_snap_mutation():
    """The same harness must detect a mutation that forces an instant bottom."""
    result = _handoff_run(mutate_instant=True)
    assert result["moves"][0]["opts"]["instant"] is True, result
    assert result["writes"], result


def _send_scroll_run(mutate_instant=False):
    """Run the real send() VM harness and record its post-render scroll call."""
    send_src = SEND_SRC
    if mutate_instant:
        old = "_setMessageScrollToBottom(false)"
        assert old in send_src
        send_src = send_src.replace(old, "_setMessageScrollToBottom(true)")
    script = (
        SEND_HARNESS.replace("__STEPS__", json.dumps([{"type": "hello"}, {"send": True, "start": "ok"}]))
        .replace("__EDITOR__", json.dumps(EDITOR))
        .replace("__DEFAULT_TITLE__", DEFAULT_TITLE_SRC)
        .replace("__CURRENT_PANE__", CURRENT_PANE_SRC)
        .replace("__DRAFT_HELPERS__", DRAFT_HELPERS_SRC)
        .replace("__RECOVER_AND_RESTORE__", RECOVER_AND_RESTORE_SRC)
        .replace("__SEND__", send_src)
    )
    script = script.replace(
        "function renderMessages(){}",
        "function renderMessages(){rec('renderMessages',{busy:S.busy,activeStreamId:S.activeStreamId});}",
    )
    script = script.replace(
        "function setBusy(value){ S.busy = value; }",
        "function setBusy(value){ rec('setBusy',value); S.busy = value; }",
    )
    script = script.replace("function clearLiveToolCards(){}", "function clearLiveToolCards(){rec('clearLiveToolCards');}")
    script = script.replace(
        "async function send(){",
        """let _scrollPinned=true;
let _messageUserUnpinned=false;
function _appendProvisionalUserRow(){rec('appendProvisional');}
function _yieldToPaint(){return Promise.resolve();}
function _stripProvisionalUserRows(){rec('stripProvisional');}
function _setMessageScrollToBottom(value){rec('scrollBottom',value);}
function _captureMessageScrollSnapshot(){return {pinned:true,userUnpinned:false};}
function _prepareLiveAnchorScrollRebuildGuard(){return {release:null};}
async function send(){""",
        1,
    )
    return _run_node(script)


@_node_tests
def test_optimistic_send_uses_smooth_follow_after_busy_handoff():
    """The optimistic render is busy with no stream ID and must glide."""
    result = _send_scroll_run()
    render = next(c for c in result["calls"] if c["name"] == "renderMessages")
    assert render["args"][0]["busy"] is True, result
    assert render["args"][0]["activeStreamId"] is None, result
    scroll = [c["args"][0] for c in result["calls"] if c["name"] == "scrollBottom"]
    assert scroll == [False], result


@_node_tests
def test_optimistic_send_regression_detects_instant_snap_mutation():
    result = _send_scroll_run(mutate_instant=True)
    scroll = [c["args"][0] for c in result["calls"] if c["name"] == "scrollBottom"]
    assert scroll == [True], result


def _tail_floor_run(mutate_detached_spacer=False):
    """Execute the real tail-follower with an attached/detached spacer wipe."""
    fn_src = _extract_fn(UI_JS, "_smoothFollowBottom")
    if mutate_detached_spacer:
        old = "const _spacerHNow2=_spacerAttached?_spacerHNow:0;"
        assert old in fn_src
        fn_src = fn_src.replace(old, "const _spacerHNow2=_spacerHNow;")
    constants = "\n".join(
        re.findall(r"^(?:const GLIDE_[A-Z_]+|const READER_DIRECTION_WINDOW_MS)\s*=\s*[\d.]+;", UI_JS, re.M)
    )
    script = f"""
let pending=[]; let raf=0;
global.requestAnimationFrame=(cb)=>{{pending.push(cb);return ++raf;}};
global.cancelAnimationFrame=()=>{{}};
let now=0; global.performance={{now:()=>now}};
let _messageUserUnpinned=false; let _scrollPinned=true;
let _lastScrollTop=0; let _lastMessageClientHeight=0;
let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
let S={{session:{{session_id:'sid'}},activeStreamId:'s1',busy:true}};
let _loadSessionGeneration=1;
function _recentMessageWheelIntent(){{return false;}}
function _recentMessageTouchScrollIntent(){{return false;}}
function _recentMessageKeyScrollIntent(){{return false;}}
const document={{
  getElementById(id){{return id==='messages'?el:null;}},
  createElement(){{return {{style:{{}},className:'',setAttribute(){{}},parentNode:null}};}}
}};
function frame(){{const cb=pending.shift();if(cb)cb();now+=16;}}
{constants}
{fn_src}
const spacer={{style:{{height:'40px'}},parentNode:null}};
const el={{
  _realH:960,clientHeight:300,_scrollTop:700,__spacerAttached:true,
  __smoothTailFloor:700,__smoothTailFloorSid:'sid',__tailFloorSpacerH:40,__tailFloorSpacer:spacer,children:[],
  get scrollHeight(){{return this._realH+(this.__spacerAttached?this.__tailFloorSpacerH:0);}},
  querySelector(sel){{return sel==='.messages-inner'?el:null;}},
  appendChild(child){{child.parentNode=el;this.__spacerAttached=true;this.children.push(child);}}
}};
Object.defineProperty(el,'scrollTop',{{get(){{return this._scrollTop;}},set(v){{const maxTop=Math.max(0,this.scrollHeight-this.clientHeight);this._scrollTop=Math.max(0,Math.min(v,maxTop));}}}});
_smoothFollowBottom(el);
el.__spacerAttached=false;spacer.parentNode=null;el._scrollTop=660;
const detachedBeforeFrame=!el.__spacerAttached;
frame();
const afterWipe={{floor:el.__smoothTailFloor,spacerH:el.__tailFloorSpacerH||0,attached:el.__spacerAttached,detachedBeforeFrame,top:el.scrollTop}};
frame();
const afterRecovery={{floor:el.__smoothTailFloor,spacerH:el.__tailFloorSpacerH||0,attached:el.__spacerAttached,top:el.scrollTop}};
console.log(JSON.stringify({{afterWipe,afterRecovery}}));
"""
    return _run_node(script)


@_node_tests
def test_detached_tail_spacer_is_not_subtracted_from_real_tail():
    result = _tail_floor_run()
    assert result["afterWipe"]["floor"] == 700, result
    assert result["afterWipe"]["spacerH"] == 40, result
    assert result["afterWipe"]["detachedBeforeFrame"] is True, result
    assert result["afterRecovery"]["top"] == 700, result
    assert result["afterRecovery"]["spacerH"] == 40, result


@_node_tests
def test_tail_spacer_regression_detects_detached_spacer_mutation():
    result = _tail_floor_run(mutate_detached_spacer=True)
    wipe = result["afterWipe"]
    assert wipe["spacerH"] != 40, result
