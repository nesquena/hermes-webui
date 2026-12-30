"""Regression coverage for the prompt-start pinned scroll collapse.

The live transition is a pinned reader at the old tail, followed by a busy
optimistic render with activeStreamId still null. The full transcript wipe can
make the browser clamp scrollTop without a JavaScript write; the post-render
path must treat that handoff as streaming and must not replace the chase with
an instant snap.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body as _extract_fn, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _compact(source: str) -> str:
    return re.sub(r"\s+", "", source)


@_node_tests
def test_busy_handoff_uses_streaming_follow_not_idle_snap():
    """busy=true/activeStreamId=null is a prompt-start handoff, not idle."""
    fn_src = _extract_fn(UI_JS, "_scrollAfterMessageRender")
    script = f"""
const calls=[]; const writes=[];
const el={{scrollTop:121392.75,scrollHeight:122215,clientHeight:822}};
function $(id){{return id==='messages'?el:null;}}
const document={{getElementById:id=>id==='messages'?el:null}};
const S={{busy:true,activeStreamId:null}};
let _messageUserUnpinned=false; let _scrollPinned=true; let _nearBottomCount=0;
let _lastScrollTop=0; let _lastMessageClientHeight=0;
function scrollIfPinned(){{calls.push('scrollIfPinned');}}
function _restoreMessageScrollSnapshot(){{calls.push('restore');}}
function _maybeShowNewMessageScrollCue(){{}}
function _settleMessageScrollToBottom(){{calls.push('settle');}}
function scrollToBottom(){{calls.push('scrollToBottom');}}
function _smoothFollowBottom(){{calls.push('smooth');}}
{fn_src}
_scrollAfterMessageRender(false,{{top:127677,bottom:0,scrollHeight:128499,pinned:true,userUnpinned:false}});
console.log(JSON.stringify({{calls,writes,top:el.scrollTop}}));
"""
    # Capture the real setter without depending on a DOM implementation.
    script = script.replace(
        "const el={scrollTop:121392.75,scrollHeight:122215,clientHeight:822};",
        "let top=121392.75; const el={get scrollTop(){return top;},set scrollTop(v){writes.push(v);top=v;},scrollHeight:122215,clientHeight:822};",
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["calls"] == ["scrollIfPinned"], result
    assert result["writes"] == [], result


def test_full_render_arms_height_guard_before_pinned_wipe():
    """The full wipe must use the existing msgInner height guard while streaming."""
    body = _compact(_extract_fn(UI_JS, "renderMessages"))
    guard = "const_fullRenderScrollGuard="
    assert guard in body, "full render does not arm a pinned streaming height guard"
    assert body.index(guard) < body.index("inner.innerHTML=''"), "guard must be armed before the wipe"
    assert "_releaseFullRenderScrollGuard" in body, "the temporary height guard must be released"
    assert "requestAnimationFrame" in body, "release must be deferred to the existing frame boundary"


def test_optimistic_send_does_not_force_instant_bottom_snap():
    """The optimistic send must use the smooth follow/chase API, not a hard snap."""
    body = _extract_fn(MESSAGES_JS, "send")
    assert "_setMessageScrollToBottom(true)" not in body
    assert "_setMessageScrollToBottom(false)" in body


@_node_tests
def test_detached_tail_spacer_is_not_subtracted_from_real_tail():
    """A wipe detaches the spacer; its recorded height is not real content."""
    fn_src = _extract_fn(UI_JS, "_smoothFollowBottom")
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
// The render wipe detaches the 40px spacer and the browser clamps to 660.
el.__spacerAttached=false;spacer.parentNode=null;el._scrollTop=660;
frame();
const afterWipe={{floor:el.__smoothTailFloor,spacerH:el.__tailFloorSpacerH||0,attached:el.__spacerAttached,top:el.scrollTop}};
frame();
const afterRecovery={{floor:el.__smoothTailFloor,spacerH:el.__tailFloorSpacerH||0,attached:el.__spacerAttached,top:el.scrollTop}};
console.log(JSON.stringify({{afterWipe,afterRecovery}}));
"""
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["afterWipe"]["floor"] == 700, result
    assert result["afterWipe"]["spacerH"] == 40, result
    assert result["afterRecovery"]["top"] == 700, result
