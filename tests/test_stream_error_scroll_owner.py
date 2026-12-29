"""Real-JS regressions for SSE error recovery scroll ownership."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_PATH = ROOT / "static" / "messages.js"
MESSAGES_SOURCE = MESSAGES_PATH.read_text(encoding="utf-8")
UI_SOURCE = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
HANDLE_ERROR = function_body(MESSAGES_SOURCE, "_handleStreamError")
SCROLL_OWNER_VALIDATOR = function_body(UI_SOURCE, "_scrollContentOwnerIsCurrent")
NODE, NODE_AVAILABLE = node_config()


def _run(mode: str) -> dict:
    if not NODE_AVAILABLE:
        pytest.skip("node is required for the SSE error scroll harness")
    source = (r"""
const assert = require('assert');
const mode = MODE;
let activeSid = 's1';
let streamId = 'st1';
let _loadSessionGeneration = 1;
let _messagesGeneration = 1;
let _messageScrollInputGeneration = 0;
let _messageJumpScrollGeneration = 0;
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _streamFinalized = false;
let _persistTimer = null;
let assistantText = true;
let nearBottom = true;
let container = {isConnected:true};
const document = {getElementById(id){return id === 'messages' ? container : null;}};
let S = {session:{session_id:'s1'},activeStreamId:'st1',messages:[{role:'assistant',content:'live'}]};
let scrollCalls = 0;
let renderCount = 0;
const source = {__streamScrollOwner:{sessionId:'s1',loadGeneration:1,streamId:'st1',source:null}};
source.__streamScrollOwner.source = source;
function _isActiveSession(){return true;}
function _closeSource(){}
function _clearStreamEndRecovery(){}
function _cancelThrottledSnapshotTimer(){}
function _clearAnchorProseIncrementalNode(){}
function _cancelAnimationFramePendingStreamRender(){}
function _streamFadeCleanupReduceMotionListener(){}
function finalizeThinkingCard(){}
function _clearOwnerInflightState(){}
function _clearApprovalForOwner(){}
function _clearClarifyForOwner(){}
function _flushReasoningToAnchor(){}
function _applyToAnchor(){}
function clearLiveToolCards(){}
function removeThinking(){}
function _ensureSingleTerminalStreamErrorMarker(){}
function _attachProjectedAnchorSceneToLastAssistant(){}
function _markSessionViewed(){}
function _setActivePaneIdleIfOwner(){}
function _dispatchExtensionTurnLifecycle(){}
function trackBackgroundError(){}
function _isMessagePaneNearBottom(){return nearBottom;}
function _isMessageReaderUnpinned(){return _messageUserUnpinned;}
function renderMessages(){
  renderCount++;
  if(mode === 'reader-render'){
    _messageScrollInputGeneration++;
    _messageUserUnpinned = true;
    nearBottom = false;
  }
  if(mode === 'container-render'){
    container = {isConnected:true};
  }
  if(mode === 'transcript-render'){
    S.messages = [{role:'assistant',content:'replacement'}];
    _messagesGeneration++;
  }
}
let moveOwner = null;
function _moveMessages(target,opts){scrollCalls++;moveOwner=opts.owner;}
""" + SCROLL_OWNER_VALIDATOR + HANDLE_ERROR + r"""
if(mode === 'stale-load'){_loadSessionGeneration = 2;}
_handleStreamError(source);
console.log(JSON.stringify({
  scrollCalls:scrollCalls,
  renderCount:renderCount,
  pinned:_scrollPinned,
  unpinned:_messageUserUnpinned,
  messages:S.messages.length,
  containerCurrent:document.getElementById('messages') === container,
  moveOwnerSession:moveOwner ? moveOwner.sessionId : null,
  moveOwnerStream:moveOwner ? moveOwner.streamId : null,
  moveOwnerMessagesGeneration:moveOwner ? moveOwner.messagesGeneration : null,
  moveOwnerContainerCurrent:moveOwner ? document.getElementById('messages') === moveOwner.container : false
}));
""").replace("MODE", json.dumps(mode))
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_wire_sse_attaches_the_stream_scroll_owner():
    assert "source.__streamScrollOwner" in MESSAGES_SOURCE
    assert "sessionId: activeSid" in MESSAGES_SOURCE
    assert "loadGeneration:" in MESSAGES_SOURCE
    assert "streamId," in MESSAGES_SOURCE


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_current_follower_still_gets_recovery_refollow():
    result = _run("normal")
    assert result["scrollCalls"] == 1, result
    assert result["renderCount"] == 1, result
    assert result["moveOwnerSession"] == "s1", result
    assert result["moveOwnerStream"] == "st1", result
    assert result["moveOwnerMessagesGeneration"] == 1, result
    assert result["moveOwnerContainerCurrent"] is True, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_stale_load_generation_does_not_refollow():
    result = _run("stale-load")
    assert result["scrollCalls"] == 0, result
    assert result["renderCount"] == 1, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_reader_change_during_recovery_render_wins():
    result = _run("reader-render")
    assert result["scrollCalls"] == 0, result
    assert result["unpinned"] is True, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_replaced_container_and_transcript_do_not_get_stale_refollow():
    container = _run("container-render")
    assert container["scrollCalls"] == 0, container
    transcript = _run("transcript-render")
    assert transcript["scrollCalls"] == 0, transcript
    assert transcript["messages"] == 1, transcript
