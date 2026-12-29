"""Regression tests for the synchronous Glide content-append entry point."""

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
    appendScrollContent(target,node,{follow:true});
    const pinned={scrollTop:scroller.scrollTop,moves:moves.slice(),children:target.children.length};
    _scrollPinned=false; _messageUserUnpinned=true; scroller.scrollTop=400;
    appendScrollContent(target,node,{follow:true});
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
    function t(value){return value;}
    function _steerFailureMessageKey(value){return value;}
    function _steerFallbackIsDeadRun(value){return false;}
    let _scrollPinned=true, _messageUserUnpinned=false, _nearBottomCount=0;
    const apiCalls=[], legacyCalls=[];
    function appendScrollContent(target,node,opts){apiCalls.push({target,node,opts});target.appendChild(node);}
    function _smoothFollowBottom(){legacyCalls.push('chase');}
    function scrollToBottom(){legacyCalls.push('bottom');}
    """ + recovery + r"""
    _showSteerRecovery('message',false,'fallback');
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
    appendScrollContent(target,{}, {follow:true,instant:true});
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
