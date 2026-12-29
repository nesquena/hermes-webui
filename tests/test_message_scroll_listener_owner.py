"""Regression for deferred writes from the native message-pane scroll listener."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import (
    _regex_can_start,
    _skip_block_comment,
    _skip_line_comment,
    _skip_regex,
    _skip_string,
    _skip_template,
    function_body,
    node_config,
)

ROOT = Path(__file__).resolve().parents[1]
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE, _node_available = node_config()
_node_tests = pytest.mark.skipif(not _node_available, reason="node not available")


def _scroll_listener_registration(src: str) -> str:
    """Extract the real scroll registration with a lexical brace walk."""
    anchor = "el.addEventListener('scroll',()=>{"
    start = src.index(anchor)
    brace = src.index("{", start)
    depth = 0
    i = brace
    while i < len(src):
        ch = src[i]
        nxt = src[i + 1] if i + 1 < len(src) else ""
        if ch in ("'", '"'):
            i = _skip_string(src, i, ch)
            continue
        if ch == "`":
            i = _skip_template(src, i)
            continue
        if ch == "/" and nxt == "/":
            i = _skip_line_comment(src, i)
            continue
        if ch == "/" and nxt == "*":
            i = _skip_block_comment(src, i)
            continue
        if ch == "/" and nxt not in ("/", "*") and _regex_can_start(src, i):
            i = _skip_regex(src, i)
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = src.index(");", i) + 2
                return src[start:end]
        i += 1
    raise AssertionError("scroll listener registration not found")


@_node_tests
def test_message_scroll_listener_rechecks_owner_before_deferred_writes():
    registration = _scroll_listener_registration(UI_JS)
    validator = function_body(UI_JS, "_scrollContentOwnerIsCurrent")
    template = r"""
const S = {session:{session_id:'sess'}};
let _loadSessionGeneration = 1;
let _messagesGeneration = 1;
let _messageScrollInputGeneration = 0;
let _messageJumpScrollGeneration = 0;
let currentMessagesElement = null;
let document = {getElementById(id){return id==='messages'?currentMessagesElement:null;}};
const el = {
  scrollHeight:1000, clientHeight:100, scrollTop:800,
  addEventListener(type, fn){if(type==='scroll') scrollHandler=fn;}
};
currentMessagesElement = el;
let scrollHandler = null;
let _scrollRaf = 0;
let rafQueue = [];
function requestAnimationFrame(cb){rafQueue.push(cb);return rafQueue.length;}
function cancelAnimationFrame(){}
const window = {_autoScrollFollow:true};
const performance = {now:()=>0};
let _messageJumpScrollOwner = null;
let _messageScrollInputTailGeneration = 0;
let _messageScrollInputTailConsumedGeneration = 0;
let _messageScrollInputTailHeight = null;
let _lastMessageClientHeight = 100;
let _lastMessageScrollHeight = 1000;
let _lastScrollTop = 900;
let _scrollbarDragActive = false;
let _readerScrollDir = 0;
let _readerScrollDirMs = 0;
let _nearBottomCount = 0;
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _messageExplicitDetach = false;
let _newMessageCueVisible = false;
let _messagesTruncated = false;
let cancelCalls = 0;
let setBottomCalls = 0;
let olderCalls = 0;
function _freshProgrammaticScrollActive(){return false;}
function _recentMessageWheelIntent(){return false;}
function _recentMessageTouchScrollIntent(){return false;}
function _recentMessageKeyScrollIntent(){return false;}
function _recentNonMessageScrollIntent(){return false;}
function _recentMessageScrollIntent(){return false;}
function _recentMessageRenderArtifactWindow(){return false;}
function _scheduleMessageVirtualizedRender(){}
function _markMessageVirtualScrollActive(){}
function _cancelBottomSettle(){cancelCalls++;}
function _setMessageScrollToBottom(){setBottomCalls++;}
function _clearNewMessageScrollCue(){}
function _syncScrollToBottomCue(){}
function _updateSessionStartJumpButton(){}
function _isSessionEndlessScrollEnabled(){return false;}
function _loadOlderMessages(){olderCalls++;}
function _scheduleDeferredOlderMessagesLoad(){olderCalls++;}
__VALIDATOR__
__REGISTRATION__
__SETUP__
scrollHandler();
const callback = rafQueue.shift();
__MUTATION__
if (callback) callback();
console.log(JSON.stringify({
  scenario:'__SCENARIO__',
  pinChanged:(_scrollPinned!==true || _messageUserUnpinned!==false),
  pinned:_scrollPinned,
  unpinned:_messageUserUnpinned,
  cancelCalls,
  setBottomCalls,
  olderCalls,
  callbackRan:!!callback
}));
"""
    mutations = {
        "session": "S.session.session_id='other';",
        "load": "_loadSessionGeneration=2;",
        "messages": "_messagesGeneration=2;",
        "container": "currentMessagesElement={scrollHeight:1000,clientHeight:100,scrollTop:800};",
        "input": "_messageScrollInputGeneration=1;",
        "jump": "_messageJumpScrollGeneration=1;",
    }
    setups = {
        "empty-session": "S.session.session_id='';",
        "null-load": "_loadSessionGeneration=null;",
        "no-document": "document=undefined;",
    }
    results = {}
    for scenario in ["control", *mutations, *setups]:
        mutation = mutations.get(scenario, "")
        setup = setups.get(scenario, "")
        script = (template.replace("__VALIDATOR__", validator)
                  .replace("__REGISTRATION__", registration)
                  .replace("__SETUP__", setup)
                  .replace("__MUTATION__", mutation)
                  .replace("__SCENARIO__", scenario))
        proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        results[scenario] = json.loads(proc.stdout.strip().splitlines()[-1])
    assert results["control"]["pinChanged"] is True, results["control"]
    assert results["control"]["cancelCalls"] == 1, results["control"]
    for scenario in [*mutations, *setups]:
        assert results[scenario]["pinChanged"] is False, (scenario, results[scenario])
        assert results[scenario]["cancelCalls"] == 0, (scenario, results[scenario])
        assert results[scenario]["olderCalls"] == 0, (scenario, results[scenario])
