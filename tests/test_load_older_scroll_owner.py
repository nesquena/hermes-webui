"""Real-JS regressions for _loadOlderMessages scroll ownership.

The production function is extracted and run with a controllable API response.
These tests exercise state changes at the await/render boundaries rather than
checking for a particular guard string.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

ROOT = Path(__file__).resolve().parents[1]
NODE, NODE_AVAILABLE = node_config()
LOAD_OLDER = function_body(
    (ROOT / "static" / "sessions.js").read_text(encoding="utf-8"),
    "_loadOlderMessages",
)


def _run(mode: str) -> dict:
    if not NODE_AVAILABLE:
        pytest.skip("node is required for the history-load scroll harness")
    source = (r"""
const assert = require('assert');
const mode = MODE;
let _loadingOlder = false;
let _messagesTruncated = true;
let _oldestIdx = 1;
let _loadSessionGeneration = 1;
let _messagesGeneration = 0;
let _loadingSessionId = null;
let _scrollPinned = true;
let _messageUserUnpinned = false;
let _programmaticScroll = false;
let _programmaticScrollSetAt = 0;
let _messageScrollInputGeneration = 0;
let _messageJumpScrollGeneration = 0;
let _messageRenderWindowSize = 30;
const _INITIAL_MSG_LIMIT = 30;
const _msgLimitMax = 30;
const MESSAGE_RENDER_WINDOW_DEFAULT = 30;
const performance = {now(){return 1000;}};
const window = {};
let currentContainer = {scrollHeight:1000,clientHeight:200,scrollTop:100,isConnected:true};
const document = {getElementById(id){return id === 'messages' ? currentContainer : null;}};
function $(id){return id === 'messages' ? currentContainer : null;}
const S = {session:{session_id:'a'},messages:[{role:'user',content:'current'}],busy:false,activeStreamId:null};
let resolveApi;
function api(){return new Promise(resolve => {resolveApi = resolve;});}
function _syncToolCallsForLoadedMessages(){}
function _advanceVisibleBaselineForServerKnownRows(){}
function _currentMessageRenderWindowSize(){return 30;}
function _messageIsRenderable(m){return !!m.role;}
function msgContent(m){return String((m && m.content) || '');}
function _captureMessageViewportAnchor(){return null;}
function _restoreMessageViewportAnchor(){return false;}
function _messageVirtualPrependedHeightDelta(){return 200;}
let renderCount = 0;
const deferredRaf = mode === 'deferred-reader';
const raf = [];
function renderMessages(){
  renderCount++;
  // Model the old render behavior that made the final unpin necessary.
  _scrollPinned = true;
  _messageUserUnpinned = false;
  currentContainer.scrollHeight = 1200;
  if(mode === 'render-reader'){
    _messageScrollInputGeneration++;
    _scrollPinned = true;
    _messageUserUnpinned = false;
  }
  if(mode === 'replace-container'){
    currentContainer = {scrollHeight:1200,clientHeight:200,scrollTop:100,isConnected:true};
  }
  if(mode === 'replace-transcript'){
    S.messages = [{role:'assistant',content:'replacement'}];
    _messagesGeneration++;
  }
}
function requestAnimationFrame(cb){
  if(deferredRaf){raf.push(cb);return raf.length;}
  cb();return 1;
}
""" + LOAD_OLDER + r"""
(async () => {
  const pending = _loadOlderMessages();
  if(mode === 'reader'){
    // A reader returns to the tail while the older-page request is in flight.
    _messageScrollInputGeneration++;
    _scrollPinned = true;
    _messageUserUnpinned = false;
  }
  if(mode === 'reload'){
    // Same session ID, but a new session load owns the view now.
    _loadSessionGeneration = 2;
  }
  resolveApi({session:{
    messages:[{role:'assistant',content:'older'}],
    _messages_offset:0,
    _messages_truncated:false,
    tool_calls:[]
  }});
  await pending;
  if(mode === 'deferred-reader'){
    // A new reader action arrives before the queued cleanup frame.
    _messageScrollInputGeneration++;
    _scrollPinned = false;
    _messageUserUnpinned = true;
    _programmaticScroll = true;
    while(raf.length) raf.shift()();
  }
  console.log(JSON.stringify({
    pinned:_scrollPinned,
    programmaticScroll:_programmaticScroll,
    unpinned:_messageUserUnpinned,
    messages:S.messages.length,
    top:currentContainer.scrollTop,
    renderCount:renderCount,
    loadGeneration:_loadSessionGeneration,
    inputGeneration:_messageScrollInputGeneration,
    messagesGeneration:_messagesGeneration
  }));
})().catch(error => {console.error(error.stack || error);process.exit(1);});
""").replace("MODE", json.dumps(mode))
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_normal_history_load_preserves_reader_and_intentional_unpin():
    result = _run("normal")
    assert result["messages"] == 2, result
    assert result["top"] == 300, result
    assert result["pinned"] is False, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_new_reader_intent_during_await_wins_over_history_restore():
    result = _run("reader")
    assert result["messages"] == 2, result
    assert result["pinned"] is True, result
    assert result["top"] == 100, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_same_session_reload_aborts_stale_history_continuation():
    result = _run("reload")
    assert result["messages"] == 1, result
    assert result["renderCount"] == 0, result
    assert result["pinned"] is True, result
    assert result["top"] == 100, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_reader_intent_during_render_wins_over_final_unpin():
    result = _run("render-reader")
    assert result["pinned"] is True, result
    assert result["top"] == 100, result


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_replaced_container_and_transcript_are_not_overwritten():
    container = _run("replace-container")
    assert container["pinned"] is True, container
    assert container["top"] == 100, container
    transcript = _run("replace-transcript")
    assert transcript["messages"] == 1, transcript
    assert transcript["pinned"] is True, transcript
    assert transcript["top"] == 100, transcript


@pytest.mark.skipif(not NODE_AVAILABLE, reason="node not available")
def test_deferred_cleanup_does_not_clear_new_reader_latch():
    result = _run("deferred-reader")
    assert result["top"] == 300, result
    assert result["pinned"] is False, result
    assert result["unpinned"] is True, result
    assert result["programmaticScroll"] is True, result
