"""#9636: a stale stream attachment must not clear the live owner's state.

The bug: an older attachment of the same (session, stream) can still be inside
its reconnect/restore loop when a newer attachment takes over. Its late give-up
used to call ``_handleStreamError(source)``, and the only identity gate there
compares ``S.activeStreamId !== streamId``. Both attachments share the same
``streamId`` closure value, so the gate passes and the stale closure clears
INFLIGHT / ``S.activeStreamId`` / approval / clarify and renders the
``connection_lost`` marker while the new stream is still painting tool rows.

The fence stamps every EventSource with the attachment generation it was born
under, for the (session, stream) pair. A continuation whose generation is no
longer current may only close its own source and schedule expiry of its own
anchor registry; the current attachment keeps the normal cleanup path.

The behavioral checks run the real ``_handleStreamError`` (and the generation
helpers when present) from ``static/messages.js`` under Node with a synthetic
owner state, mirroring ``tests/test_outline_jump.py``.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = ROOT / "static" / "messages.js"
NODE = shutil.which("node")

DRIVER = r"""
const fs=require('fs');
const source=fs.readFileSync(process.argv[2],'utf8');
function extract(name){
  const re=new RegExp('function\\s+'+name+'\\s*\\(');
  const m=re.exec(source);
  if(!m) throw new Error('missing function '+name);
  let i=source.indexOf('{',m.index),depth=1;i++;
  while(depth&&i<source.length){if(source[i]==='{')depth++;else if(source[i]==='}')depth--;i++;}
  if(depth) throw new Error('unbalanced '+name);
  return source.slice(m.index,i);
}
const state={closed:[],anchor:[],renders:0,approval:0,clarify:0,inflightDeletes:0,markers:0,scrolls:0,errors:[]};
global.window=global;
global.S={session:{session_id:'s1'},messages:[],activeStreamId:'st1'};
global.activeSid='s1';
global.streamId='st1';
global.INFLIGHT={};
global._persistTimer=null;
global.assistantText='';
global._allSessions=[];
global._messageUserUnpinned=false;
global._isActiveSession=()=>!!(S.session&&S.session.session_id===activeSid);
global._clearStreamEndRecovery=()=>{};
global._cancelThrottledSnapshotTimer=()=>{};
global._clearAnchorProseIncrementalNode=()=>{};
global._cancelAnimationFramePendingStreamRender=()=>{};
global._streamFadeCleanupReduceMotionListener=()=>{};
global._clearOwnerInflightState=()=>{state.inflightDeletes++;delete INFLIGHT[activeSid];};
global._closeSource=(s)=>{state.closed.push(s&&s.id);if(s)s.closed=true;};
global._clearApprovalForOwner=()=>{state.approval++;};
global._clearClarifyForOwner=()=>{state.clarify++;};
global._flushReasoningToAnchor=()=>{};
global._applyToAnchor=(kind,payload)=>{state.anchor.push([kind,payload&&payload.status]);};
global.clearLiveToolCards=()=>{};
global.removeThinking=()=>{};
global._ensureSingleTerminalStreamErrorMarker=(messages)=>{state.markers++;messages.push({role:'assistant',content:'connection_lost'});};
global._attachProjectedAnchorSceneToLastAssistant=()=>{};
global.renderMessages=()=>{state.renders++;};
global._markSessionViewed=()=>{};
global._setActivePaneIdleIfOwner=()=>{};
global._dispatchExtensionTurnLifecycle=()=>{};
global.trackBackgroundError=()=>{};
global.scrollToBottom=()=>{state.scrolls++;};
global._isMessagePaneNearBottom=()=>true;
global._isMessageReaderUnpinned=()=>false;
global._scheduleAnchorRegistryCleanup=()=>{};

let hasHelper=false;
try{
  const helper=extract('_streamAttachmentIsCurrent');
  global._streamAttachmentIsCurrent=(0,eval)('('+helper+')');
  hasHelper=true;
}catch(_){
  // Base code has no generation helper: keep the legacy no-fence behavior so
  // the stale scenario fails on its assertions, not with a ReferenceError.
  global._streamAttachmentIsCurrent=()=>true;
}
try{
  const bail=extract('_bailOutOfStaleStreamAttachment');
  global._bailOutOfStaleStreamAttachment=(0,eval)('('+bail+')');
}catch(_){
  global._bailOutOfStaleStreamAttachment=()=>false;
}
global._handleStreamError=(0,eval)('('+extract('_handleStreamError')+')');

function reset(){
  state.closed.length=0;state.anchor.length=0;state.renders=0;state.approval=0;state.clarify=0;
  state.inflightDeletes=0;state.markers=0;state.scrolls=0;state.errors.length=0;
  S.session={session_id:'s1'};S.messages=[];S.activeStreamId='st1';
  INFLIGHT={s1:{toolCalls:[{id:'call-live'}]}};
  _persistTimer=null;assistantText='';
  delete window._streamAttachmentGenerations;
}
function scenario(kind){
  reset();
  const oldSource={id:'old',readyState:1};
  const newSource={id:'new',readyState:1};
  // The newer attachment took over the same (session, stream) pair.
  window._streamAttachmentGenerations=new Map([['s1\u0000st1',2]]);
  oldSource._attachGeneration=1;
  newSource._attachGeneration=2;
  try{ _handleStreamError(kind==='stale'?oldSource:newSource); }
  catch(e){ state.errors.push(String(e&&e.stack||e)); }
  return {
    scenario:kind,
    error:state.errors[0]||null,
    inflight:!!INFLIGHT.s1,
    activeStreamId:S.activeStreamId,
    closed:state.closed.slice(),
    oldClosed:!!oldSource.closed,
    newClosed:!!newSource.closed,
    approval:state.approval,
    clarify:state.clarify,
    inflightDeletes:state.inflightDeletes,
    anchor:state.anchor.map(x=>x.join(':')),
    renders:state.renders,
    markers:state.markers,
    messages:S.messages.length,
    scrolls:state.scrolls,
  };
}
const out={hasHelper,stale:scenario('stale'),current:scenario('current')};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    if NODE is None:
        pytest.skip("node required")
    driver = tmp_path_factory.mktemp("issue9636") / "driver.js"
    driver.write_text(DRIVER, encoding="utf-8")
    result = subprocess.run(
        [NODE, str(driver), str(MESSAGES_JS)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"node driver failed: {result.stderr}"
    return json.loads(result.stdout)


def _function_body(name: str) -> str:
    src = MESSAGES_JS.read_text(encoding="utf-8")
    marker = f"function {name}("
    start = src.find(marker)
    assert start >= 0, f"function not found: {name}"
    brace = src.find("{", start)
    assert brace >= 0, f"body not found: {name}"
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"unbalanced body: {name}"
    return src[brace + 1 : i - 1]


def _event_body(event_name: str) -> str:
    src = MESSAGES_JS.read_text(encoding="utf-8")
    marker = f"source.addEventListener('{event_name}'"
    start = src.find(marker)
    assert start >= 0, f"event not found: {event_name}"
    brace = src.find("{", start)
    assert brace >= 0, f"body not found: {event_name}"
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"unbalanced body: {event_name}"
    return src[brace + 1 : i - 1]


def test_stale_attachment_give_up_keeps_live_owner_state(harness):
    """(a) A superseded attachment's late give-up must not touch owner state."""
    stale = harness["stale"]
    assert stale["error"] is None
    assert stale["inflight"] is True, "stale give-up deleted the live INFLIGHT owner"
    assert stale["activeStreamId"] == "st1", "stale give-up cleared S.activeStreamId"
    assert stale["oldClosed"] is True, "stale source was not closed"
    assert stale["newClosed"] is False, "stale give-up closed the newer attachment"
    assert stale["closed"] == ["old"]
    assert stale["approval"] == 0, "stale give-up cleared the live approval card"
    assert stale["clarify"] == 0, "stale give-up cleared the live clarify card"
    assert stale["inflightDeletes"] == 0
    assert stale["anchor"] == [], "stale give-up projected a connection_lost anchor"
    assert stale["renders"] == 0, "stale give-up re-rendered the transcript"
    assert stale["messages"] == 0, "stale give-up wrote an error marker"
    assert stale["scrolls"] == 0


def test_current_attachment_still_cleans_up_normally(harness):
    """(b) Negative control: the current attachment keeps full error cleanup."""
    current = harness["current"]
    assert current["error"] is None
    assert current["inflight"] is False
    assert current["activeStreamId"] is None
    assert current["newClosed"] is True
    assert current["oldClosed"] is False
    assert current["closed"] == ["new"]
    assert current["approval"] == 1
    assert current["clarify"] == 1
    assert current["inflightDeletes"] == 1
    assert "error:connection_lost" in current["anchor"]
    assert current["renders"] == 1
    assert current["markers"] == 1
    assert current["messages"] == 1


def test_wire_sse_stamps_every_event_source_at_birth():
    """Every source (initial attach and both reconnect branches) carries a generation."""
    wire_body = _function_body("_wireSSE")
    assert "_registerStreamAttachment(source);" in wire_body
    register_body = _function_body("_registerStreamAttachment")
    assert "window._streamAttachmentGenerations" in register_body
    assert "generations.set(key,generation)" in register_body
    assert "source._attachGeneration=generation" in register_body


def test_probe_and_restore_timer_fence_stale_attachment():
    """The queued probe and the 8s restore timer check attachment ownership."""
    error_body = _event_body("error")
    assert error_body.count("_bailOutOfStaleStreamAttachment(source)") >= 3
