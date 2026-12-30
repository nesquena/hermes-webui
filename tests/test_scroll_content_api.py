"""Regression tests for the synchronous Glide content-append entry point."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
UI_JS = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _run_node(source: str) -> dict:
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


@_node_tests
def test_append_scroll_content_delegates_follow_to_glide_and_preserves_unpinned():
    api = function_body(UI_JS, "appendScrollContent")
    # Movement belongs to the existing Glide core; this API must not poke scrollTop.
    assert not re.search(r"\bscrollTop\s*=", api), "content API must delegate movement to _moveMessages"
    src = r"""
    const scroller={scrollHeight:1000,clientHeight:100,scrollTop:900};
    const target={children:[],appendChild(node){this.children.push(node);scroller.scrollHeight+=100;}};
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const owner={sessionId:'sess',loadGeneration:1};
    let _scrollPinned=true, _messageUserUnpinned=false;
    let _lastScrollTop=0, _lastMessageClientHeight=0, _nearBottomCount=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    const performance={now(){return 1234;}};
    const moves=[];
    function _moveMessages(target,opts){moves.push({target,opts});}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    """ + api + r"""
    const node={id:'row'};
    appendScrollContent(target,node,{follow:true,owner});
    const pinned={scrollTop:scroller.scrollTop,moves:moves.slice(),children:target.children.length};
    _scrollPinned=false; _messageUserUnpinned=true; scroller.scrollTop=400;
    appendScrollContent(target,node,{follow:true,owner});
    const unpinned={scrollTop:scroller.scrollTop,moves:moves.length,children:target.children.length};
    console.log(JSON.stringify({pinned,unpinned}));
    """
    result = _run_node(src)
    pinned = result["pinned"]
    assert pinned["children"] == 1, "the content node must be appended synchronously"
    assert len(pinned["moves"]) == 1, "a pinned follower must delegate the new-tail move to Glide"
    assert pinned["moves"][0]["target"] == 1000, "the delegated target must use fresh post-append geometry"
    assert pinned["moves"][0]["opts"]["asBottom"] is True
    assert pinned["moves"][0]["opts"]["chase"] is True
    assert pinned["moves"][0]["opts"]["pin"] is False, "following must not re-pin or clear reader intent"
    unpinned = result["unpinned"]
    assert unpinned["children"] == 2, "unpinned content must still be appended"
    assert unpinned["scrollTop"] == 400, "an unpinned reader must keep their position"
    assert unpinned["moves"] == 1, "an unpinned reader must not be pulled toward the tail"


@_node_tests
def test_restore_skips_snapshot_from_before_content_reveal():
    restore = function_body(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    src = r"""
    const el={scrollTop:100,scrollHeight:1000,clientHeight:100};
    const document={getElementById(id){return id==='messages'?el:null;}};
    function $(id){return document.getElementById(id);}
    let _lastScrollTop=100,_lastMessageClientHeight=100;
    let _messageUserUnpinned=true,_scrollPinned=false,_nearBottomCount=0;
    function _messageScrollSnapshotInputChanged(){return false;}
    function _messageScrollContentGenerationChanged(){return true;}
    function _restorePinnedMessageScrollSnapshot(){return false;}
    function _restoreMessageViewportAnchor(){el.scrollTop=50;return true;}
    function _remountMessageViewportAnchor(){return false;}
    const snapshot={pinned:false,userUnpinned:true,anchor:{}};
    """ + restore + r"""
    _restoreMessageScrollSnapshotSameFrame(snapshot);
    console.log(JSON.stringify({top:el.scrollTop,last:_lastScrollTop}));
    """
    result = _run_node(src)
    assert result["top"] == 100, "a stale pre-reveal snapshot must not undo the current viewport"
    assert result["last"] == 100, result


@_node_tests
def test_append_scroll_content_reveal_corrects_only_partial_edge():
    api = function_body(UI_JS, "appendScrollContent")
    src = r"""
    const scroller={scrollHeight:1000,clientHeight:100,scrollTop:800,
      getBoundingClientRect(){return {top:0,bottom:100};},
      contains(){return true;}};
    const target={isConnected:true,appendChild(node){}};
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const owner={sessionId:'sess',loadGeneration:1};
    let _scrollPinned=false, _messageUserUnpinned=true;
    const moves=[];
    function _moveMessages(target,opts){moves.push({target,opts});scroller.scrollTop=target;}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    """ + api + r"""
    const partial={getBoundingClientRect(){return {top:80,bottom:140};}};
    appendScrollContent(target,partial,{follow:false,reveal:true,owner});
    const partialResult={top:scroller.scrollTop,moves:moves.slice()};
    moves.length=0; scroller.scrollTop=800;
    const offscreen={getBoundingClientRect(){return {top:200,bottom:260};}};
    appendScrollContent(target,offscreen,{follow:false,reveal:true,owner});
    const offscreenResult={top:scroller.scrollTop,moves:moves.length};
    console.log(JSON.stringify({partialResult,offscreenResult}));
    """
    result = _run_node(src)
    partial = result["partialResult"]
    assert partial["top"] == 840, "a partially visible row must receive only its minimal edge correction"
    assert len(partial["moves"]) == 1, partial
    opts = partial["moves"][0]["opts"]
    assert opts["asBottom"] is False
    assert opts["instant"] is True
    assert opts["pin"] is False, "reveal must not repin or clear reader intent"
    assert result["offscreenResult"] == {"top": 800, "moves": 0}, result


@_node_tests
def test_append_scroll_content_reveal_leaves_tall_row_position_unchanged():
    owner = function_body(UI_JS, "_scrollContentOwnerIsCurrent")
    move = function_body(UI_JS, "_moveMessages")
    api = function_body(UI_JS, "appendScrollContent")
    src = r"""
    let writes=0;
    const scroller={scrollHeight:2000,clientHeight:300,_top:1000,
      get scrollTop(){return this._top;},
      set scrollTop(value){this._top=value;writes++;},
      getBoundingClientRect(){return {top:0,bottom:300};},
      contains(){return true;}};
    const target={isConnected:true,appendChild(node){scroller.scrollHeight+=3000;}};
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    const window={_autoScrollFollow:true};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    let _scrollPinned=false, _messageUserUnpinned=true;
    let _messageScrollContentGeneration=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    let _lastScrollTop=1000, _lastMessageClientHeight=300, _nearBottomCount=0;
    let _smoothFollowRAF=0, _smoothFollowVel=0, _smoothFollowAccel=0;
    const performance={now(){return 1000;}};
    function requestAnimationFrame(cb){return 1;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    """ + owner + move + api + r"""
    const owner={sessionId:'sess',loadGeneration:1};
    const tall={getBoundingClientRect(){return {top:280,bottom:3280};}};
    appendScrollContent(target,tall,{follow:false,reveal:true,owner});
    console.log(JSON.stringify({top:scroller.scrollTop,writes,generation:_messageScrollContentGeneration}));
    """
    result = _run_node(src)
    assert result == {"top": 1000, "writes": 0, "generation": 0}, (
        "a row taller than the viewport cannot be fully revealed; preserve the reader position"
    )


@_node_tests
def test_reveal_generation_and_restore_use_real_ownership():
    owner = function_body(UI_JS, "_scrollContentOwnerIsCurrent")
    move = function_body(UI_JS, "_moveMessages")
    api = function_body(UI_JS, "appendScrollContent")
    capture = function_body(UI_JS, "_captureMessageScrollSnapshot")
    changed = function_body(UI_JS, "_messageScrollContentGenerationChanged")
    restore = function_body(UI_JS, "_restoreMessageScrollSnapshotSameFrame")
    src = r"""
    let writes=0;
    const scroller={scrollHeight:1000,clientHeight:100,_top:800,
      get scrollTop(){return this._top;},
      set scrollTop(value){this._top=value;writes++;},
      getBoundingClientRect(){return {top:0,bottom:100};},
      contains(){return true;}};
    const target={isConnected:true,appendChild(node){scroller.scrollHeight+=100;}};
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    function $(id){return document.getElementById(id);}
    const window={_autoScrollFollow:true};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    let _scrollPinned=false, _messageUserUnpinned=true;
    let _messageScrollContentGeneration=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    let _lastScrollTop=800, _lastMessageClientHeight=100, _nearBottomCount=0;
    let _smoothFollowRAF=0, _smoothFollowVel=0, _smoothFollowAccel=0;
    const performance={now(){return 1000;}};
    function requestAnimationFrame(cb){return 1;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    function _captureMessageViewportAnchor(){return {};}
    function _shouldFollowMessagesOnDomReplace(){return false;}
    function _messageScrollSnapshotInputChanged(){return false;}
    function _restorePinnedMessageScrollSnapshot(){return false;}
    function _restoreMessageViewportAnchor(anchor){scroller.scrollTop=snapshot.top;return true;}
    function _remountMessageViewportAnchor(){return false;}
    """ + owner + move + api + capture + changed + restore + r"""
    const owner={sessionId:'sess',loadGeneration:1};
    const snapshot=_captureMessageScrollSnapshot();
    const partial={getBoundingClientRect(){return {top:80,bottom:140};}};
    appendScrollContent(target,partial,{follow:false,reveal:true,owner});
    const revealedTop=scroller.scrollTop;
    const generation=_messageScrollContentGeneration;
    _restoreMessageScrollSnapshotSameFrame(snapshot);
    console.log(JSON.stringify({revealedTop,top:scroller.scrollTop,generation,
      changed:_messageScrollContentGenerationChanged(snapshot),writes}));
    """
    result = _run_node(src)
    assert result == {
        "revealedTop": 840, "top": 840, "generation": 1,
        "changed": True, "writes": 1,
    }, "the real generation increment must invalidate the pre-reveal restore"
    # Mutation control: removing the increment must make the stale restore win.
    mutation_api = api.replace("_messageScrollContentGeneration++;", "")
    mutation = _run_node(src.replace(api, mutation_api))
    assert mutation == {
        "revealedTop": 840, "top": 800, "generation": 0,
        "changed": False, "writes": 2,
    }, mutation


@_node_tests
def test_snap_to_tail_skips_pre_reveal_snapshot_with_real_guard():
    snap = function_body(MESSAGES_JS, "_snapToTailIfPinned")
    changed = function_body(UI_JS, "_messageScrollContentGenerationChanged")
    prefix = r"""
    let _messageScrollContentGeneration=1;
    const el={scrollTop:100,scrollHeight:1000,clientHeight:100,__smoothTailFloor:0};
    const document={getElementById(id){return id==='messages'?el:null;}};
    let _messageUserUnpinned=false,_scrollPinned=true,_nearBottomCount=0;
    let _lastScrollTop=100,_lastMessageClientHeight=100;
    let _smoothFollowRAF=0,_settleRAF=0,_smoothFollowVel=0,_smoothFollowAccel=0;
    const moves=[];
    function jumpToAbsolute(y,opts){moves.push({y,opts});el.scrollTop=y;}
    function cancelAnimationFrame(id){}
    function scrollToBottom(){}
    """
    suffix = r"""
    const snapshot={pinned:true,contentGeneration:0};
    _snapToTailIfPinned(snapshot);
    console.log(JSON.stringify({top:el.scrollTop,moves:moves.length}));
    """
    result = _run_node(prefix + changed + snap + suffix)
    assert result == {"top": 100, "moves": 0}, (
        "a pre-reveal pinned snapshot must not snap to the tail"
    )
    # Mutation control: removing the early return must make this test fail.
    unguarded = snap.replace(
        "_messageScrollContentGenerationChanged(snapshot))return;", "false)return;"
    )
    mutation = _run_node(prefix + changed + unguarded + suffix)
    assert mutation == {"top": 900, "moves": 1}, mutation


@_node_tests
def test_append_scroll_content_honors_auto_follow_off_without_repinning():
    api = function_body(UI_JS, "appendScrollContent")
    move = function_body(UI_JS, "_moveMessages")
    src = r"""
    let writes=0, chases=0;
    const scroller={scrollHeight:1000,clientHeight:100,_top:800,
      get scrollTop(){return this._top;},
      set scrollTop(value){this._top=value;writes++;}};
    const target={isConnected:true,children:[],appendChild(node){this.children.push(node);scroller.scrollHeight+=100;}};
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    const window={_autoScrollFollow:false};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const owner={sessionId:'sess',loadGeneration:1};
    let _scrollPinned=true, _messageUserUnpinned=false;
    let _lastScrollTop=800, _lastMessageClientHeight=100, _nearBottomCount=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    let _smoothFollowRAF=0, _smoothFollowVel=0, _smoothFollowAccel=0;
    let _lastMessageWheelIntentMs=-Infinity, _lastMessageScrollIntentMs=-Infinity;
    let _lastMessageKeyScrollIntentMs=-Infinity, _lastMessageTouchScrollIntentMs=-Infinity;
    let _messageTouchScrollActive=false, _scrollbarDragActive=false;
    const performance={now(){return 1000;}};
    const raf=[];
    function requestAnimationFrame(cb){raf.push(cb);return raf.length;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    function _smoothFollowBottom(){chases++;}
    """ + move + "\n" + api + r"""
    appendScrollContent(target,{id:'off'},{follow:true,owner});
    const off={top:scroller.scrollTop,writes,chases,children:target.children.length,pending:raf.length};
    window._autoScrollFollow=true;
    appendScrollContent(target,{id:'on'},{follow:true,owner});
    const on={top:scroller.scrollTop,writes,chases,children:target.children.length,pending:raf.length};
    console.log(JSON.stringify({off,on}));
    """
    result = _run_node(src)
    assert result["off"]["children"] == 1, "Auto-follow off must still append the recovery content"
    assert result["off"]["top"] == 800, result
    assert result["off"]["writes"] == 0, "Auto-follow off must not hard-snap the pinned reader"
    assert result["off"]["chases"] == 0, result
    assert result["off"]["pending"] == 0, "Auto-follow off must not schedule a follow retry"
    assert result["on"]["children"] == 2, "the positive control must also append"
    assert result["on"]["chases"] >= 1, "Auto-follow on must retain the Glide follow path"


@_node_tests
def test_steer_recovery_appends_through_scroll_content_api():
    commands = (REPO / "static" / "commands.js").read_text(encoding="utf-8")
    recovery = function_body(commands, "_showSteerRecovery")
    src = r"""
    const inner={node:null,querySelector(){return null;},appendChild(node){this.node=node;}};
    const scroller={};
    const document={
      getElementById(id){return id==='msgInner'?inner:id==='messages'?scroller:null;},
      createElement(tag){return {tag,children:[],appendChild(node){this.children.push(node);},addEventListener(){},remove(){}};}
    };
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const owner={sessionId:'sess',loadGeneration:1};
    function t(value){return value;}
    function _steerFailureMessageKey(value){return value;}
    function _steerFallbackIsDeadRun(value){return false;}
    let _scrollPinned=true, _messageUserUnpinned=false, _nearBottomCount=0;
    const apiCalls=[], legacyCalls=[];
    function appendScrollContent(target,node,opts){apiCalls.push({target,node,opts});target.appendChild(node);}
    function _smoothFollowBottom(){legacyCalls.push('chase');}
    function scrollToBottom(){legacyCalls.push('bottom');}
    """ + recovery + r"""
    _showSteerRecovery('message',false,'fallback',owner);
    console.log(JSON.stringify({apiCalls:apiCalls.length,legacyCalls:legacyCalls.length,appended:!!inner.node,follow:apiCalls[0]?.opts?.follow}));
    """
    result = _run_node(src)
    assert result["appended"] is True, "the recovery row must still be appended"
    assert result["apiCalls"] == 1, "the recovery row must use appendScrollContent"
    assert result["follow"] is True, "the recovery path must request tail following"
    assert result["legacyCalls"] == 0, "the caller must not invoke the old direct scroll paths"


@_node_tests
def test_deferred_glide_retry_preserves_new_reader_intent():
    move = function_body(UI_JS, "_moveMessages")
    api = function_body(UI_JS, "appendScrollContent")
    src = r"""
    const el={scrollHeight:1000,clientHeight:100,scrollTop:900};
    const target={appendChild(node){el.scrollHeight+=100;}};
    const document={getElementById(id){return id==='messages'?el:null;}};
    const window={_autoScrollFollow:true};
    const S={session:{session_id:'sess'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const owner={sessionId:'sess',loadGeneration:1};
    let _scrollPinned=true, _messageUserUnpinned=false;
    let _lastScrollTop=900, _lastMessageClientHeight=100, _nearBottomCount=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    let _smoothFollowRAF=0, _smoothFollowVel=0, _smoothFollowAccel=0;
    let _lastMessageWheelIntentMs=-Infinity, _lastMessageScrollIntentMs=-Infinity;
    let _lastMessageKeyScrollIntentMs=-Infinity, _lastMessageTouchScrollIntentMs=-Infinity;
    let _messageTouchScrollActive=false, _scrollbarDragActive=false;
    const performance={now(){return 1000;}};
    const raf=[];
    function requestAnimationFrame(cb){raf.push(cb);return raf.length;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    function _smoothFollowBottom(){throw new Error('instant path should not start a chase');}
    """ + move + "\n" + api + r"""
    appendScrollContent(target,{}, {follow:true,instant:true,owner});
    // A reader scrolls up after the immediate move but before the rAF retry.
    el.scrollTop=400; _scrollPinned=false; _messageUserUnpinned=true;
    const retry=raf.shift();
    if(retry) retry();
    console.log(JSON.stringify({top:el.scrollTop,pinned:_scrollPinned,unpinned:_messageUserUnpinned,pending:raf.length}));
    """
    result = _run_node(src)
    assert result["top"] == 400, "the deferred retry must not overwrite new reader position"
    assert result["pinned"] is False and result["unpinned"] is True
    assert result["pending"] == 0


@_node_tests
def test_deferred_glide_retry_rechecks_full_recovery_owner():
    move = function_body(UI_JS, "_moveMessages")
    validator = function_body(UI_JS, "_scrollContentOwnerIsCurrent")
    src = r"""
    let writes=0;
    const el={scrollHeight:1000,clientHeight:100,_top:900,
      get scrollTop(){return this._top;},
      set scrollTop(value){this._top=value;writes++;}};
    const document={getElementById(id){return id==='messages'?el:null;}};
    const window={_autoScrollFollow:true};
    let streamId='st1';
    let currentStreamId='st1';
    const S={session:{session_id:'sess'},messages:[{id:1}]};
    let _loadSessionGeneration=1,_messagesGeneration=1;
    let _messageScrollInputGeneration=0,_messageJumpScrollGeneration=0;
    let _scrollPinned=true,_messageUserUnpinned=false;
    let _lastScrollTop=900,_lastMessageClientHeight=100,_nearBottomCount=0;
    let _programmaticScroll=false,_programmaticScrollSetAt=0;
    let _smoothFollowRAF=0,_smoothFollowVel=0,_smoothFollowAccel=0;
    let _lastMessageWheelIntentMs=-Infinity,_lastMessageScrollIntentMs=-Infinity;
    let _lastMessageKeyScrollIntentMs=-Infinity,_lastMessageTouchScrollIntentMs=-Infinity;
    let _messageTouchScrollActive=false,_scrollbarDragActive=false;
    const performance={now(){return 1000;}};
    const raf=[];
    function requestAnimationFrame(cb){raf.push(cb);return raf.length;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    function _smoothFollowBottom(){throw new Error('instant path should not start a chase');}
    """ + validator + "\n" + move + r"""
    function scenario(invalidateReader,invalidateStream){
      writes=0; el._top=900; _scrollPinned=true; _messageUserUnpinned=false;
      _messageScrollInputGeneration=0; currentStreamId='st1'; raf.length=0;
      const owner={sessionId:'sess',loadGeneration:1,streamId:'st1',
        messagesGeneration:1,container:el,inputGeneration:0,jumpGeneration:0,
        messages:S.messages,messagesLength:S.messages.length,lastMessage:S.messages[0]};
      const ownerIsCurrent=()=>currentStreamId===owner.streamId && _scrollContentOwnerIsCurrent(owner);
      _moveMessages(900,{instant:true,asBottom:true,owner,ownerIsCurrent});
      const immediate=writes;
      if(invalidateReader) _messageScrollInputGeneration=1;
      if(invalidateStream) currentStreamId='other';
      const retry=raf.shift(); if(retry) retry();
      return {immediate:immediate,after:writes};
    }
    const staleReader=scenario(true,false), staleStream=scenario(false,true), valid=scenario(false,false);
    console.log(JSON.stringify({staleReader:staleReader,staleStream:staleStream,valid:valid}));
    """
    result = _run_node(src)
    for stale in ("staleReader", "staleStream"):
        assert result[stale]["immediate"] == 1, result
        assert result[stale]["after"] == 1, stale + " must suppress the deferred write"
    assert result["valid"]["immediate"] == 1, result
    assert result["valid"]["after"] == 2, "a current owner must retain the deferred retry"


@_node_tests
def test_append_scroll_content_rejects_stale_owner_and_detached_target():
    api = function_body(UI_JS, "appendScrollContent")
    src = r"""
    const S={session:{session_id:'a'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const scroller={scrollHeight:1000,clientHeight:100,scrollTop:900,contains(){return true;}};
    const makeTarget=()=>({isConnected:true,children:[],appendChild(node){this.children.push(node);}});
    const oldTarget=makeTarget(), newTarget=makeTarget(), detachedTarget=makeTarget();
    const document={getElementById(id){return id==='messages'?scroller:null;}};
    let _scrollPinned=false, _messageUserUnpinned=true;
    function _moveMessages(){}
    """ + api + r"""
    const owner={sessionId:'a',loadGeneration:1};
    appendScrollContent(oldTarget,{id:'valid'},{follow:false,owner});
    const valid=oldTarget.children.length;
    S.session.session_id='b'; _loadSessionGeneration=2;
    appendScrollContent(newTarget,{id:'switch'},{follow:false,owner});
    const afterSwitch=newTarget.children.length;
    S.session.session_id='a'; _loadSessionGeneration=3;
    appendScrollContent(newTarget,{id:'reload'},{follow:false,owner});
    const afterReload=newTarget.children.length;
    const currentOwner={sessionId:'a',loadGeneration:3};
    detachedTarget.isConnected=false;
    appendScrollContent(detachedTarget,{id:'detached'},{follow:false,owner:currentOwner});
    const afterDetached=detachedTarget.children.length;
    appendScrollContent(newTarget,{id:'missing'},{follow:false});
    const afterMissing=newTarget.children.length;
    console.log(JSON.stringify({valid,afterSwitch,afterReload,afterDetached,afterMissing}));
    """
    result = _run_node(src)
    assert result == {
        "valid": 1,
        "afterSwitch": 0,
        "afterReload": 0,
        "afterDetached": 0,
        "afterMissing": 0,
    }, result


@_node_tests
def test_deferred_glide_retry_rejects_stale_load_generation():
    move = function_body(UI_JS, "_moveMessages")
    src = r"""
    const S={session:{session_id:'a'}};
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    const el={scrollHeight:1000,clientHeight:100,scrollTop:900};
    const document={getElementById(id){return id==='messages'?el:null;}};
    const window={_autoScrollFollow:true};
    let _scrollPinned=true, _messageUserUnpinned=false;
    let _lastScrollTop=900, _lastMessageClientHeight=100, _nearBottomCount=0;
    let _programmaticScroll=false, _programmaticScrollSetAt=0;
    let _smoothFollowRAF=0, _smoothFollowVel=0, _smoothFollowAccel=0;
    let _lastMessageWheelIntentMs=-Infinity, _lastMessageScrollIntentMs=-Infinity;
    let _lastMessageKeyScrollIntentMs=-Infinity, _lastMessageTouchScrollIntentMs=-Infinity;
    let _messageTouchScrollActive=false, _scrollbarDragActive=false;
    const performance={now(){return 1000;}};
    const raf=[];
    function requestAnimationFrame(cb){raf.push(cb);return raf.length;}
    function cancelAnimationFrame(id){}
    function _deferClearProgrammaticScroll(){}
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    function _smoothFollowBottom(){throw new Error('instant path should not start a chase');}
    """ + move + r"""
    const owner={sessionId:'a',loadGeneration:1};
    _moveMessages(900,{instant:true,pin:true,asBottom:true,owner});
    const afterImmediate=el.scrollTop;
    _loadSessionGeneration=2;
    el.scrollHeight=2000;
    const retry=raf.shift();
    if(retry) retry();
    console.log(JSON.stringify({afterImmediate,afterRetry:el.scrollTop,pending:raf.length}));
    """
    result = _run_node(src)
    assert result["afterImmediate"] == 900, result
    assert result["afterRetry"] == 900, "a stale generation must not move the transcript"
    assert result["pending"] == 0, result


@_node_tests
def test_smooth_follow_chase_rejects_stale_owner():
    fn_src = function_body(UI_JS, "_smoothFollowBottom")
    consts = "\n".join(re.findall(r"^(?:const GLIDE_[A-Z_]+|const READER_DIRECTION_WINDOW_MS)=[\d.]+;", UI_JS, re.M))
    src = r"""
    let pending=[]; let raf=0;
    global.requestAnimationFrame=(cb)=>{pending.push(cb);return ++raf;};
    global.cancelAnimationFrame=()=>{};
    let now=0;
    global.performance={now:()=>now};
    global.window={_autoScrollFollow:true};
    let _messageUserUnpinned=false; let _scrollPinned=true;
    let _lastScrollTop=null; let _lastMessageClientHeight=100;
    let _smoothFollowRAF=0; let _smoothFollowVel=0; let _smoothFollowAccel=0;
    let _programmaticScroll=false; let _programmaticScrollSetAt=0;
    let _readerScrollDir=0; let _readerScrollDirMs=-Infinity;
    const S={session:{session_id:'a'},activeStreamId:'stream',busy:true};
    let currentStreamId='stream';
    let _loadSessionGeneration=1;
    function _scrollContentOwnerIsCurrent(owner){
      return !!(owner && S.session && S.session.session_id===owner.sessionId &&
        _loadSessionGeneration===owner.loadGeneration);
    }
    function _recentNonMessageScrollIntent(){return false;}
    function _recentMessageScrollIntent(){return false;}
    function _recentMessageTouchScrollIntent(){return false;}
    function _recentMessageWheelIntent(){return false;}
    function _recentMessageKeyScrollIntent(){return false;}
    const _msgInner={appendChild(c){c.parentNode=_msgInner;}};
    const el={scrollHeight:1000,clientHeight:300,scrollTop:0,querySelector:(s)=>(s==='.messages-inner'?_msgInner:null)};
    global.document={createElement:()=>({className:'',style:{},setAttribute(){},parentNode:null}),getElementById:(id)=>id==='messages'?el:null};
    """ + consts + "\n" + fn_src + r"""
    const owner={sessionId:'a',loadGeneration:1,streamId:'stream'};
    const ownerIsCurrent=()=>currentStreamId===owner.streamId && _scrollContentOwnerIsCurrent(owner);
    _smoothFollowBottom(el,null,false,owner,ownerIsCurrent);
    const initialTop=el.scrollTop;
    const scheduled=pending.length;
    currentStreamId='other';
    el.scrollHeight=2000;
    const cb=pending.shift();
    const hadCallback=typeof cb==='function';
    if(cb)cb();
    console.log(JSON.stringify({initialTop,afterRetry:el.scrollTop,scheduled,hadCallback,pending:pending.length,raf:_smoothFollowRAF}));
    """
    result = _run_node(src)
    assert result["scheduled"] > 0, "the stale-frame test must queue a real deferred chase: " + str(result)
    assert result["hadCallback"] is True, "the stale-frame test must execute a real callback: " + str(result)
    assert result["afterRetry"] == result["initialTop"], "a stale chase frame must not write"
    unchecked_src = src.replace(
        "const ownerIsCurrent=()=>currentStreamId===owner.streamId && _scrollContentOwnerIsCurrent(owner);",
        "const ownerIsCurrent=()=>true;",
    )
    assert unchecked_src != src, "mutation did not remove the stale-owner check"
    unchecked = _run_node(unchecked_src)
    assert unchecked["afterRetry"] != unchecked["initialTop"], "the stale-frame check must be capable of rejecting a write"
    move = function_body(UI_JS, "_moveMessages")
    assert "_smoothFollowBottom(el, null, false, owner, ownerIsCurrent)" in move
    assert "_smoothFollowBottom(el, y, !opts.asBottom, owner, ownerIsCurrent)" in move


def test_dom_replace_and_snapshot_restore_forward_scroll_owner():
    follow = function_body(UI_JS, "_followMessagesAfterDomReplace")
    restore = function_body(UI_JS, "_restorePinnedMessageScrollSnapshot")
    assert "_smoothFollowBottom(el, null, false, owner, ownerIsCurrent)" in follow
    assert "_smoothFollowBottom(el, target, null, owner, ownerIsCurrent)" in restore
