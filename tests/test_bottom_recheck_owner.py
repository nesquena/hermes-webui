"""Regression for Greptile PR #9701 root 5077899943.

The bottom recheck is a delayed callback. It must not act after the transcript
ownership changes, and the session reset must cancel the pending callback.
"""
import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


@_node_tests
def test_bottom_recheck_cannot_scroll_after_chat_switch():
    recheck_src = function_body(UI_JS, "_scheduleBottomRecheck")
    reset_src = function_body(UI_JS, "_resetScrollDirectionTracker")
    script = r"""
let nextTimer=0;
const timers=new Map();
global.setTimeout=(cb,ms)=>{ const id=++nextTimer; timers.set(id,{cb,ms}); return id; };
global.clearTimeout=(id)=>{ timers.delete(id); };
global.window={_autoScrollFollow:true};
let _bottomRecheckTimer=0;
let _deferredOlderMessagesTimer=0;
let _messageUserUnpinned=false, _scrollPinned=true, _smoothFollowRAF=0;
let _smoothFollowVel=0, _smoothFollowAccel=0;
let calls=[];
function _smoothFollowBottom(target, fixedTarget) { calls.push({target,fixedTarget}); }
const S={session:{session_id:'chat-a'}};
let currentEl=null;
global.document={getElementById:(id)=>id==='messages'?currentEl:null};
const oldEl={scrollHeight:300,clientHeight:100,scrollTop:0};
const newEl={scrollHeight:300,clientHeight:100,scrollTop:0};
currentEl=oldEl;
// Collaborators needed by the real session-reset function.
function _cancelMessageJumpScroll() {}
function _clearNewMessageScrollCue() {}
let _lastScrollTop=null, _lastMessageClientHeight=null, _lastMessageScrollHeight=null;
let _messageScrollInputTailHeight=null, _messageScrollInputTailConsumedGeneration=0, _messageScrollInputTailGeneration=0;
let _nearBottomCount=0, _touchStartY=null, _readerScrollDir=0, _readerScrollDirMs=-Infinity, _watchLastTop=null;
let _messageTouchScrollActive=false, _lastMessageTouchScrollIntentMs=-Infinity;
let _lastMessageWheelIntentMs=-Infinity, _lastMessageScrollIntentMs=-Infinity, _lastMessageKeyScrollIntentMs=-Infinity;
__RECHECK_SRC__
__RESET_SRC__
function drainTimers() {
  const pending=[...timers.values()];
  timers.clear();
  pending.forEach((timer)=>timer.cb());
}
_scheduleBottomRecheck(oldEl);
const scheduled=timers.size;
_resetScrollDirectionTracker();
const afterReset=timers.size;
// Simulate loadSession switching to another chat, including replacing the DOM owner.
S.session.session_id='chat-b';
currentEl=newEl;
drainTimers();
const staleCalls=calls.length;
// Positive control: a fresh recheck for the current owner must still run.
timers.clear();
_bottomRecheckTimer=0;
calls=[];
_scheduleBottomRecheck(newEl);
drainTimers();
const controlCalls=calls.length;
console.log(JSON.stringify({scheduled,afterReset,staleCalls,controlCalls}));
""".replace("__RECHECK_SRC__", recheck_src).replace("__RESET_SRC__", reset_src)
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["scheduled"] == 1, out
    assert out["afterReset"] == 0, f"session reset left a stale recheck timer: {out}"
    assert out["staleCalls"] == 0, f"old recheck ran after chat switch: {out}"
    assert out["controlCalls"] == 1, f"current-owner recheck did not run: {out}"


@_node_tests
def test_bottom_recheck_checks_session_and_dom_ownership():
    recheck_src = function_body(UI_JS, "_scheduleBottomRecheck")
    script = r"""
let nextTimer=0;
const timers=new Map();
global.setTimeout=(cb,ms)=>{ const id=++nextTimer; timers.set(id,{cb,ms}); return id; };
global.clearTimeout=(id)=>{ timers.delete(id); };
global.window={_autoScrollFollow:true};
let _bottomRecheckTimer=0;
let _messageUserUnpinned=false, _scrollPinned=true, _smoothFollowRAF=0;
let _smoothFollowVel=0, _smoothFollowAccel=0;
let calls=[];
function _smoothFollowBottom(target, fixedTarget) { calls.push({target,fixedTarget}); }
const S={session:{session_id:'chat-a'}};
let currentEl=null;
global.document={getElementById:(id)=>id==='messages'?currentEl:null};
const oldEl={scrollHeight:300,clientHeight:100,scrollTop:0};
const newEl={scrollHeight:300,clientHeight:100,scrollTop:0};
__RECHECK_SRC__
function drainTimers() {
  const pending=[...timers.values()];
  timers.clear();
  pending.forEach((timer)=>timer.cb());
}
function resetScenario() {
  timers.clear();
  _bottomRecheckTimer=0;
  calls=[];
}
// Session changed, but the DOM element is the same object.
currentEl=oldEl;
_scheduleBottomRecheck(oldEl);
S.session.session_id='chat-b';
drainTimers();
const sessionCalls=calls.length;
// DOM owner replaced, but the session is unchanged.
resetScenario();
S.session.session_id='chat-a';
currentEl=oldEl;
_scheduleBottomRecheck(oldEl);
currentEl=newEl;
drainTimers();
const domCalls=calls.length;
// Positive control: current session and current DOM owner.
resetScenario();
currentEl=newEl;
_scheduleBottomRecheck(newEl);
drainTimers();
const controlCalls=calls.length;
// Unknown identity must not authorize a delayed chase, even for legacy calls.
resetScenario();
S.session.session_id='';
currentEl=oldEl;
_scheduleBottomRecheck(oldEl);
drainTimers();
const emptySessionCalls=calls.length;
resetScenario();
S.session.session_id='chat-a';
currentEl=null;
_scheduleBottomRecheck(oldEl);
drainTimers();
const missingDomCalls=calls.length;
resetScenario();
S.session.session_id='chat-a';
currentEl=oldEl;
const incompleteOwner={sessionId:'',loadGeneration:null};
_scheduleBottomRecheck(oldEl,incompleteOwner,()=>true);
drainTimers();
const incompleteOwnerCalls=calls.length;
console.log(JSON.stringify({sessionCalls,domCalls,controlCalls,emptySessionCalls,missingDomCalls,incompleteOwnerCalls}));
""".replace("__RECHECK_SRC__", recheck_src)
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["sessionCalls"] == 0, f"recheck ran after session change: {out}"
    assert out["domCalls"] == 0, f"recheck ran after DOM owner replacement: {out}"
    assert out["controlCalls"] == 1, f"current-owner recheck did not run: {out}"
    for key in ("emptySessionCalls", "missingDomCalls", "incompleteOwnerCalls"):
        assert out[key] == 0, f"unknown owner identity authorized a delayed chase: {key}: {out}"


@_node_tests
def test_bottom_recheck_rechecks_full_owner_and_forwards_validator():
    recheck_src = function_body(UI_JS, "_scheduleBottomRecheck")
    script = r"""
    let nextTimer=0;
    const timers=new Map();
    global.setTimeout=(cb,ms)=>{const id=++nextTimer;timers.set(id,{cb,ms});return id;};
    global.clearTimeout=(id)=>{timers.delete(id);};
    global.window={_autoScrollFollow:true};
    let _bottomRecheckTimer=0;
    let _messageUserUnpinned=false,_scrollPinned=true,_smoothFollowRAF=0;
    let _smoothFollowVel=0,_smoothFollowAccel=0;
    let calls=[];
    function _smoothFollowBottom(el,fixedTarget,stopOnConverge,owner,validateOwner){
      calls.push({owner,validateOwner});
    }
    function _scrollContentOwnerIsCurrent(owner){return true;}
    const S={session:{session_id:'chat-a'},messages:[{id:1}]};
    let _loadSessionGeneration=1,_messagesGeneration=1;
    let currentStreamId='st1';
    let currentEl=null;
    global.document={getElementById:(id)=>id==='messages'?currentEl:null};
    const el={scrollHeight:300,clientHeight:100,scrollTop:0};
    __RECHECK_SRC__
    function drainTimers(){
      const pending=[...timers.values()];
      timers.clear();
      pending.forEach((timer)=>timer.cb());
    }
    function scenario(invalidate){
      timers.clear(); _bottomRecheckTimer=0; calls=[];
      currentStreamId='st1'; _loadSessionGeneration=1; _messagesGeneration=1;
      S.messages=[{id:1}]; currentEl=el;
      const owner={sessionId:'chat-a',loadGeneration:1,streamId:'st1',
        messagesGeneration:1,messages:S.messages,messagesLength:1,lastMessage:S.messages[0]};
      const validateOwner=()=>currentStreamId===owner.streamId &&
        _loadSessionGeneration===owner.loadGeneration &&
        _messagesGeneration===owner.messagesGeneration && S.messages===owner.messages;
      _scheduleBottomRecheck(el,owner,validateOwner);
      if(invalidate==='stream') currentStreamId='other';
      if(invalidate==='load') _loadSessionGeneration=2;
      if(invalidate==='transcript'){S.messages=[{id:2}];_messagesGeneration=2;}
      drainTimers();
      return {calls:calls.length,forwarded:!!(calls[0]&&calls[0].validateOwner===validateOwner)};
    }
    const staleStream=scenario('stream'),staleLoad=scenario('load');
    const staleTranscript=scenario('transcript'),control=scenario('none');
    console.log(JSON.stringify({staleStream,staleLoad,staleTranscript,control}));
    """.replace("__RECHECK_SRC__", recheck_src)
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    for stale in ("staleStream", "staleLoad", "staleTranscript"):
        assert out[stale]["calls"] == 0, f"stale {stale} recheck restarted a chase: {out}"
    assert out["control"]["calls"] == 1, f"current-owner recheck did not run: {out}"
    assert out["control"]["forwarded"] is True, "the chase did not receive the full owner validator"
