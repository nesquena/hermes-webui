"""Regression for #9622: a live stream's anchor registry must outlive the backstop.

attachLiveStream() arms a creation-time backstop so the shadow registry in
``window._liveAnchorRegistries`` self-expires even when an external teardown
(sidebar ``cancelSessionStream()``) bypasses the in-closure SSE handlers. Before
the fix it deleted the registry unconditionally after 10 minutes, so a turn that
ran longer lost its registry mid-stream and new live tool rows stopped painting
through the anchor scene. The backstop is now liveness-fenced: it re-arms while
the stream is still live (the active stream, or still owning its INFLIGHT
entry) and deletes once the stream is terminal, externally cancelled or no
longer owned. A closure merely detached by closeLiveStream() (session switch or
reattach; its dispose() sets _streamFinalized) does not count as ended. The
identity check still ends a closure's chain once the map entry is deleted or
replaced. A reattach reuses the registry, so only the newest attach owns it:
an older closure's backstop chain stops, and its explicit cleanups (e.g. the
120 s give-up cleanup after failed reconnect probes) no longer delete the
registry from under the reattached stream.

The node harness reuses the #5720 attachLiveStream harness (stubs, fake DOM,
FakeEventSource) up to its attach step and swaps in a timer stub that registers
every timeout, including the backstop the #5720 harness drops. Registry timers
are tagged by the scheduling helper and stream owner, not by their delay.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_issue5720_reasoning_owner import _NODE_SCENE as _ISSUE5720_SCENE


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
_HARNESS_MARKER = "\nconst attachStart="


def _harness_prefix() -> str:
    assert _ISSUE5720_SCENE.count(_HARNESS_MARKER) == 1, (
        "the #5720 harness no longer has a single attach marker; update the "
        "#9622 harness split point"
    )
    return _ISSUE5720_SCENE.split(_HARNESS_MARKER, 1)[0]


def _run_backstop_scene(case: str, **flags: str) -> dict:
    assert NODE, "node is required for the #9622 backstop regression"
    env = os.environ.copy()
    # Always the repo's own sources: the harness evaluates code sliced from
    # these files, so an inherited value must never redirect it.
    env["ISSUE5720_UI_JS"] = str(ROOT / "static" / "ui.js")
    env["ISSUE5720_MESSAGES_JS"] = str(ROOT / "static" / "messages.js")
    env["ISSUE5720_ANCHORS_JS"] = str(ROOT / "static" / "assistant_turn_anchors.js")
    env["ISSUE5720_ACTIVITY_MODE"] = "transparent_stream"
    env["ISSUE9622_CASE"] = case
    for key, value in flags.items():
        env[f"ISSUE9622_{key.upper()}"] = value
    result = subprocess.run(
        [NODE, "-e", _harness_prefix() + _BACKSTOP_SCENE],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload.pop("console_warnings") == [], "harness render path warned"
    return payload


def _assert_kept_and_rearmed(step: dict, *, chains: int = 1) -> None:
    assert step["same_registry"] is True, step
    assert step["backstops"] == chains, step
    assert step["rearmed"] == chains, step
    assert step["projected_tools"] is not None, step


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_active_stream_keeps_registry_and_tool_rows_past_backstop():
    result = _run_backstop_scene("active")

    assert result["initial"]["backstops"] == 1
    assert result["initial"]["painted_tools"] == ["tool-1"]

    _assert_kept_and_rearmed(result["after_first_fire"])
    # A tool that arrives after the first backstop tick still projects from the
    # window registry and paints through the anchor scene, not the fallback.
    after_tool2 = result["after_tool_2"]
    assert after_tool2["projected_tools"] == ["tool-1", "tool-2"]
    assert after_tool2["painted_tools"] == ["tool-1", "tool-2"]
    assert after_tool2["fallback_tools"] == []

    _assert_kept_and_rearmed(result["after_second_fire"])
    after_tool3 = result["after_tool_3"]
    assert after_tool3["painted_tools"] == ["tool-1", "tool-2", "tool-3"]
    assert after_tool3["fallback_tools"] == []


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_background_stream_still_owning_inflight_keeps_registry():
    """Switching away detaches the closure (dispose() sets _streamFinalized)
    while the stream keeps running and still owns INFLIGHT['sid-1']."""
    result = _run_backstop_scene("background")

    before = result["before_fire"]
    assert before["active_stream_id"] == "stream-2"
    assert before["inflight_stream_id"] == "stream-1"
    _assert_kept_and_rearmed(result["after_first_fire"])
    assert result["after_first_fire"]["projected_tools"] == ["tool-1"]
    _assert_kept_and_rearmed(result["after_second_fire"])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_external_cancel_lets_backstop_delete_without_rearming():
    result = _run_backstop_scene("external_cancel")

    before = result["before_fire"]
    assert before["active_stream_id"] is None
    assert before["inflight_stream_id"] is None
    assert before["same_registry"] is True
    after = result["after_first_fire"]
    assert after["has_entry"] is False
    assert after["backstops"] == 0
    assert after["rearmed"] == 0
    assert after["projected_tools"] is None


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("stale_inflight", [False, True])
def test_terminal_stream_backstop_deletes_without_rearming(stale_inflight):
    """After `done`, the creation backstop deletes even if an INFLIGHT entry
    still names the finished stream: the terminal flags are authoritative."""
    result = _run_backstop_scene(
        "terminal", stale_inflight="1" if stale_inflight else "0"
    )

    before = result["before_fire"]
    assert before["same_registry"] is True
    # done's own explicit cleanup is pending next to the creation backstop.
    assert before["backstops"] == 2
    assert before["inflight_stream_id"] == ("stream-1" if stale_inflight else None)
    # Fire only the creation-time backstop so the explicit terminal cleanup
    # cannot mask what the backstop itself decides.
    after_creation = result["after_creation_backstop"]
    assert after_creation["has_entry"] is False
    assert after_creation["rearmed"] == 0
    after_all = result["after_all_backstops"]
    assert after_all["has_entry"] is False
    assert after_all["backstops"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("live", [True, False])
def test_backstop_ignores_replaced_registry_entry(live):
    result = _run_backstop_scene("identity", live="1" if live else "0")

    before = result["before_fire"]
    assert before["entry_is_replacement"] is True
    assert before["backstops"] == 1
    after = result["after_first_fire"]
    assert after["entry_is_replacement"] is True
    assert after["backstops"] == 0
    assert after["rearmed"] == 0


def _assert_cleanup_keeps_replacement(result: dict) -> None:
    assert result["before_cleanup"]["entry_is_replacement"] is True
    assert result["before_cleanup"]["explicit_cleanups"] == 1
    assert result["after_cleanup"]["entry_is_replacement"] is True, (
        "explicit cleanup removed a replacement registry"
    )
    assert result["after_cleanup"]["explicit_cleanups"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_explicit_cleanup_ignores_replaced_registry_entry():
    _assert_cleanup_keeps_replacement(_run_backstop_scene("cleanup_identity"))


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cleanup_identity_guard_negative_control():
    result = _run_backstop_scene("cleanup_identity", remove_cleanup_identity="1")
    with pytest.raises(AssertionError, match="explicit cleanup removed a replacement"):
        _assert_cleanup_keeps_replacement(result)


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("ending", ["external_cancel", "terminal"])
def test_one_session_cleanup_keeps_other_inflight_registry_and_projection(ending):
    result = _run_backstop_scene("two_inflight", ending=ending)
    before = result["before_first_cleanup"]
    assert before["inflight"] == {"sid-1": "stream-1", "sid-2": "stream-2"}
    assert before["registries"] == ["stream-1", "stream-2"]
    assert before["second_tools"] == ["second-tool-1"]
    after = result["after_first_cleanup"]
    assert after["registries"] == ["stream-2"]
    assert after["same_second_registry"] is True
    assert after["inflight"] == {"sid-2": "stream-2"}
    assert after["second_backstops"] == before["second_backstops"] == 1
    assert after["second_tools"] == ["second-tool-1"]
    assert result["after_second_tool"]["second_tools"] == ["second-tool-1", "second-tool-2"]


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_reconnected_stream_keeps_one_backstop_chain_and_stops_once_stream_ends():
    """A reconnect reuses the registry, so both closures arm a backstop. Only
    the newest attach owns the chain: the superseded closure's tick stops
    without re-arming (so it is not kept alive for the rest of the stream),
    the owner keeps the registry while live, and nothing re-arms once the
    stream ends."""
    result = _run_backstop_scene("reconnect")

    reattached = result["after_reattach"]
    assert reattached["same_registry"] is True
    assert reattached["backstops"] == 2
    _assert_kept_and_rearmed(result["after_first_fire"], chains=1)
    after_tool2 = result["after_tool_2"]
    assert after_tool2["projected_tools"] == ["tool-1", "tool-2"]
    assert after_tool2["fallback_tools"] == []

    after_done = result["after_done"]
    assert after_done["active_stream_id"] is None
    assert after_done["inflight_stream_id"] is None
    after_end = result["after_end_fire"]
    assert after_end["has_entry"] is False
    assert after_end["backstops"] == 0
    assert after_end["rearmed"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_active_stream_leg_alone_keeps_registry_without_inflight_entry():
    """S.activeStreamId naming the stream is enough on its own: with the
    session's INFLIGHT entry absent the registry is still kept and re-armed."""
    result = _run_backstop_scene("active_without_inflight")

    before = result["before_fire"]
    assert before["active_stream_id"] == "stream-1"
    assert before["inflight_stream_id"] is None
    _assert_kept_and_rearmed(result["after_first_fire"])
    assert result["after_first_fire"]["projected_tools"] == ["tool-1"]
    _assert_kept_and_rearmed(result["after_second_fire"])


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_inflight_entry_naming_another_stream_does_not_keep_registry():
    """Only an INFLIGHT entry that names this stream counts as live; the
    session's entry for a newer stream must not keep the old registry."""
    result = _run_backstop_scene("inflight_other_stream")

    before = result["before_fire"]
    assert before["same_registry"] is True
    assert before["active_stream_id"] == "stream-1b"
    assert before["inflight_stream_id"] == "stream-1b"
    after = result["after_first_fire"]
    assert after["has_entry"] is False
    assert after["backstops"] == 0
    assert after["rearmed"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_reattach_takes_owner_token_from_first_attach():
    """The first attach never sees `done`, so if it kept the owner token after
    a reattach its chain would read a stale INFLIGHT entry naming the stream
    as live and re-arm forever. The newest attach owns the chain and is
    terminal, so its backstop deletes. Only the two backstop chains are fired:
    done's explicit cleanup shares their 600000 ms delay and would otherwise
    delete the entry first and hide the backstop's decision."""
    result = _run_backstop_scene("reconnect_done_stale_inflight")

    after_done = result["after_done"]
    assert after_done["same_registry"] is True
    assert after_done["active_stream_id"] is None
    assert after_done["inflight_stream_id"] == "stream-1"
    assert after_done["done_cleanups"] == 1
    assert after_done["chain_timers"] == 2
    after = result["after_chain_fire"]
    assert after["has_entry"] is False
    assert after["chain_timers"] == 0
    assert after["rearmed"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_superseded_attach_give_up_cleanup_keeps_reattached_stream_registry():
    """An attach that gives up after failed reconnect probes schedules a 120 s
    cleanup. When the session reattaches to the same, still-running stream
    inside that window, the reattach reuses the registry, so the older
    closure's cleanup must not delete it: later tool rows keep painting
    through the anchor scene. The newest attach's own cleanup still deletes
    once the stream ends."""
    result = _run_backstop_scene("give_up_reattach")

    gave_up = result["after_give_up"]
    assert gave_up["give_up_cleanups"] == 1
    assert gave_up["same_registry"] is True
    assert gave_up["active_stream_id"] is None
    reattached = result["after_reattach"]
    assert reattached["same_registry"] is True
    assert reattached["active_stream_id"] == "stream-1"
    assert reattached["inflight_stream_id"] == "stream-1"
    assert reattached["give_up_cleanups"] == 1

    after_cleanup = result["after_give_up_cleanup"]
    assert after_cleanup["give_up_cleanups"] == 0
    assert after_cleanup["same_registry"] is True, after_cleanup
    after_tool2 = result["after_tool_2"]
    assert after_tool2["projected_tools"] == ["tool-1", "tool-2"]
    assert after_tool2["painted_tools"] == ["tool-1", "tool-2"]
    assert after_tool2["fallback_tools"] == []

    after_done = result["after_done"]
    assert after_done["same_registry"] is True
    assert after_done["done_cleanups"] == 1
    assert result["after_done_cleanup"]["has_entry"] is False
    after_end = result["after_end_fire"]
    assert after_end["has_entry"] is False
    assert after_end["backstops"] == 0
    assert after_end["rearmed"] == 0


_BACKSTOP_SCENE = r"""
const allTimers=new Map();
let nextTimerId=1000000;
global.setTimeout=(fn,ms)=>{ const id=nextTimerId++; allTimers.set(id,{fn,ms:Number(ms)||0}); return id; };
global.clearTimeout=id=>{ allTimers.delete(id); };
global._registryTestTimeout=(kind,streamId,sessionId,fn,ms)=>{
  const id=setTimeout(fn,ms);
  Object.assign(allTimers.get(id),{kind,streamId,sessionId});
  return id;
};

// Extra ui.js helpers so live tool rows paint through the anchor scene.
for(const name of [
  '_anchorSceneToolRowLogicalKey','_anchorSceneToolCallFromRow','_transparentToolStatus',
  '_anchorSceneMergeToolRows',
]) eval(extractFunc(uiSrc,name));
document.documentElement={lang:'en'};
global.buildToolCard=tc=>{
  const el=new FakeElement('div');
  el.className='tool-card';
  el.textContent=String(tc&&tc.name||'');
  return el;
};
global._syncTransparentEventTimestampVisibility=()=>{};
const fallbackToolCards=[];
global.appendLiveToolCard=tc=>{ fallbackToolCards.push(String(tc&&tc.tid||'')); };
global._maybeNotifyPersistentStateSaved=()=>{};

// Terminal-path stubs (same set the #5720 lifecycle cases use).
global.renderMessages=()=>{};
for(const name of ['renderSessionList','finalizeThinkingCard','clearLiveToolCards','setBusy','setComposerStatus','syncTopbar','loadDir','playNotificationSound','sendBrowserNotification','_markSessionViewed','clearInflightState','clearInflightStateStorage','saveInflightState','snapshotLiveTurnHtmlForSession','scrollToBottom','_clearStreamHidden','_clearStreamNotificationBackground','_syncCtxIndicator','removeThinking']) global[name]=()=>{};
global._activityStatusNode=()=>new FakeElement('div');
global._shouldForceCompletionNotification=()=>false;
global._isDocumentVisibleAndFocused=()=>true;
global._deferStreamErrorIfOffline=()=>false;
for(const name of ['clearInflight','_clearApprovalPendingForSession','_clearClarifyPendingForSession','stopApprovalPolling','hideApprovalCard','stopClarifyPolling','hideClarifyCard']) global[name]=()=>{};
global._approvalSessionId=null;
global._clarifySessionId=null;
global._completionNotificationPreviewText=()=>'';
global._carryForwardEphemeralTurnFields=(_,messages)=>messages;
global._filterRecoveryControlMessages=messages=>messages;
global._pendingTitleUpdates=new Map();
global._pendingTitleExpectedCurrent=new Map();
global._queueDrainSid=null;
global.localStorage={setItem:()=>{}};
global.api=async()=>null;
global.renderMd=text=>String(text);

const attachStart=messagesSrc.indexOf('function attachLiveStream(');
const attachEnd=messagesSrc.indexOf('\nfunction transcript(){',attachStart);
if(attachStart<0||attachEnd<0) throw new Error('attachLiveStream source boundary not found');
eval(extractFunc(messagesSrc,'_isSessionCurrentPane'));
eval(extractFunc(messagesSrc,'_isSessionActivelyViewed'));
eval(extractFunc(messagesSrc,'_dispatchExtensionTurnLifecycle'));
eval(extractFunc(messagesSrc,'closeLiveStream'));
let attachSource=messagesSrc.slice(attachStart,attachEnd);
if(process.env.ISSUE9622_REMOVE_CLEANUP_IDENTITY==='1'){
  const original=extractFunc(attachSource,'_scheduleAnchorRegistryCleanup');
  const guarded='if(_anchorRegistryMap.get(streamId)===_anchorRegistry) _anchorRegistryMap.delete(streamId);';
  if(original.split(guarded).length!==2) throw new Error('cleanup identity guard mutation boundary changed');
  attachSource=attachSource.replace(original,original.replace(guarded,'_anchorRegistryMap.delete(streamId);'));
}
// Instrument only timeout registration in the two real scheduling helpers.
// The callback objects, guards, delays and lifecycle decisions stay intact.
for(const [name,kind] of [['_scheduleAnchorRegistryCleanup','cleanup'],['_scheduleAnchorRegistryBackstop','backstop']]){
  const original=extractFunc(attachSource,name);
  if(original.split('setTimeout(').length!==2) throw new Error('expected one timeout registration in '+name);
  attachSource=attachSource.replace(original,original.replace('setTimeout(',"_registryTestTimeout('"+kind+"',streamId,activeSid,"));
}
eval(attachSource);

const MODE=window._chatActivityDisplayMode;
// Any render warning means a harness stub is missing and painting silently fell
// back; surface it instead of letting a fallback masquerade as a pass.
const consoleWarnings=[];
console.warn=(...args)=>{ consoleWarnings.push(args.map(String).join(' ')); };
let originalRegistry=null;
let replacementRegistry=null;
let giveUpCleanupIds=[];
function registryMap(){ return window._liveAnchorRegistries||null; }
function timerIds(kind,streamId=null){
  return Array.from(allTimers).filter(([,t])=>t.kind===kind&&(streamId===null||t.streamId===streamId)).map(([id])=>id);
}
// Legacy snapshot counts include both kinds of registry timer. Tests that
// exercise one lifecycle decision select its helper/owner or scheduling event.
function backstopIds(){ return timerIds('backstop').concat(timerIds('cleanup')); }
function newTimerIds(beforeIds,kind){ return timerIds(kind).filter(id=>!beforeIds.has(id)); }
async function flushAsync(){ await new Promise(resolve=>setImmediate(resolve)); }
// Run the short timers (reconnect probes, restore timer) one at a time until
// `done()` holds; never the backstop chain or a 120 s explicit cleanup.
async function drainShortTimers(done){
  for(let i=0;i<100&&!done();i++){
    const next=Array.from(allTimers).find(([,t])=>t.kind!=='backstop'&&t.kind!=='cleanup');
    if(!next) break;
    fireTimers([next[0]]);
    await flushAsync();
  }
}
function fireTimers(ids){
  for(const id of ids){
    const timer=allTimers.get(id);
    if(!timer) continue;
    allTimers.delete(id);
    timer.fn();
  }
}
function uniq(values){ return Array.from(new Set(values)); }
function projectedTools(){
  const scene=_projectLiveAnchorActivitySceneForStream('stream-1',MODE);
  if(!scene) return null;
  return uniq(scene.activity_rows.filter(row=>row&&row.role==='tool').map(row=>row.local_id));
}
function paintedTools(){
  return uniq(turn.querySelectorAll('[data-anchor-scene-row="1"][data-anchor-row-role="tool"]')
    .map(row=>row.getAttribute('data-anchor-local-id')));
}
function snapshot(previousIds){
  const map=registryMap();
  const entry=map?map.get('stream-1'):undefined;
  const ids=backstopIds();
  const inflight=INFLIGHT['sid-1'];
  return {
    has_entry:!!(map&&map.has('stream-1')),
    same_registry:!!originalRegistry&&entry===originalRegistry,
    entry_is_replacement:!!replacementRegistry&&entry===replacementRegistry,
    backstops:ids.length,
    rearmed:previousIds?ids.filter(id=>!previousIds.includes(id)).length:0,
    give_up_cleanups:giveUpCleanupIds.filter(id=>allTimers.has(id)).length,
    projected_tools:projectedTools(),
    painted_tools:paintedTools(),
    fallback_tools:fallbackToolCards.slice(),
    active_stream_id:S.activeStreamId,
    inflight_stream_id:inflight?(inflight.streamId||null):null,
  };
}
function fireAllBackstops(){
  const ids=backstopIds();
  fireTimers(ids);
  return snapshot(ids);
}
async function tool(source, tid){
  // A real run completes each tool before the next one starts; a still-pending
  // start with the same name would be merged into the next start.
  await source.emit('tool',{name:'terminal',tid,args:{command:'echo '+tid}});
  await source.emit('tool_complete',{name:'terminal',tid,args:{command:'echo '+tid},result:'ok'});
}
function doneEvent(source){
  return source.emit('done',{
    session:{session_id:'sid-1',messages:[{role:'user',content:'question'},{role:'assistant',content:'Final answer'}],active_stream_id:null},
    usage:{},
  });
}
async function settle(){ for(let i=0;i<10;i++) await Promise.resolve(); }

(async()=>{
  const CASE=process.env.ISSUE9622_CASE;
  const out={};
  attachLiveStream('sid-1','stream-1');
  originalRegistry=registryMap().get('stream-1');
  if(!originalRegistry) throw new Error('attachLiveStream did not register an anchor registry');
  const source=FakeEventSource.instances[0];
  await tool(source,'tool-1');
  out.initial=snapshot();

  if(CASE==='active'){
    out.after_first_fire=fireAllBackstops();
    await tool(source,'tool-2');
    out.after_tool_2=snapshot();
    out.after_second_fire=fireAllBackstops();
    await tool(source,'tool-3');
    out.after_tool_3=snapshot();
  }else if(CASE==='background'){
    // The user switched to another session that has its own live stream; this
    // stream keeps running server-side and still owns INFLIGHT['sid-1'].
    S.session={session_id:'sid-2'};
    S.activeStreamId='stream-2';
    closeLiveStream('sid-1','stream-1');
    out.before_fire=snapshot();
    out.after_first_fire=fireAllBackstops();
    out.after_second_fire=fireAllBackstops();
  }else if(CASE==='external_cancel'){
    // Mirror boot.js cancelSessionStream() for the active session.
    closeLiveStream('sid-1','stream-1');
    delete INFLIGHT['sid-1'];
    S.activeStreamId=null;
    out.before_fire=snapshot();
    out.after_first_fire=fireAllBackstops();
  }else if(CASE==='terminal'){
    const creationBackstop=backstopIds();
    if(creationBackstop.length!==1) throw new Error('expected one creation backstop');
    await doneEvent(source);
    await settle();
    if(process.env.ISSUE9622_STALE_INFLIGHT==='1'){
      INFLIGHT['sid-1']={messages:[],uploaded:[],toolCalls:[],streamId:'stream-1'};
    }
    out.before_fire=snapshot();
    const before=backstopIds();
    fireTimers(creationBackstop);
    out.after_creation_backstop=snapshot(before);
    out.after_all_backstops=fireAllBackstops();
  }else if(CASE==='identity'){
    replacementRegistry=window.HermesAssistantTurnAnchors.createAssistantTurnAnchorRegistry({
      session_id:'sid-1',stream_id:'stream-1',run_id:null,
    });
    registryMap().set('stream-1',replacementRegistry);
    if(process.env.ISSUE9622_LIVE!=='1'){
      closeLiveStream('sid-1','stream-1');
      delete INFLIGHT['sid-1'];
      S.activeStreamId=null;
    }
    out.before_fire=snapshot();
    out.after_first_fire=fireAllBackstops();
  }else if(CASE==='cleanup_identity'){
    await doneEvent(source);
    await settle();
    const cleanups=timerIds('cleanup','stream-1');
    if(cleanups.length!==1) throw new Error('terminal event did not schedule one explicit cleanup');
    replacementRegistry=window.HermesAssistantTurnAnchors.createAssistantTurnAnchorRegistry({
      session_id:'sid-1',stream_id:'stream-1',run_id:null,
    });
    registryMap().set('stream-1',replacementRegistry);
    out.before_cleanup=Object.assign(snapshot(),{explicit_cleanups:cleanups.length});
    fireTimers(cleanups);
    out.after_cleanup=Object.assign(snapshot(),{explicit_cleanups:timerIds('cleanup','stream-1').length});
  }else if(CASE==='two_inflight'){
    S.session={session_id:'sid-2',messages:[{role:'user',content:'second question'}]};
    S.activeStreamId='stream-2';
    attachLiveStream('sid-2','stream-2');
    const second=FakeEventSource.instances.at(-1);
    if(second===source) throw new Error('second session did not open its own transport');
    const secondRegistry=registryMap().get('stream-2');
    await tool(second,'second-tool-1');
    function concurrentSnapshot(){
      const scene=_projectLiveAnchorActivitySceneForStream('stream-2',MODE);
      return {
        inflight:Object.fromEntries(Object.entries(INFLIGHT).map(([sid,state])=>[sid,state.streamId])),
        registries:Array.from(registryMap().keys()).sort(),
        same_second_registry:registryMap().get('stream-2')===secondRegistry,
        second_backstops:timerIds('backstop','stream-2').length,
        second_tools:scene?uniq(scene.activity_rows.filter(row=>row&&row.role==='tool').map(row=>row.local_id)):null,
      };
    }
    out.before_first_cleanup=concurrentSnapshot();
    if(process.env.ISSUE9622_ENDING==='terminal'){
      await doneEvent(source);
      await settle();
      fireTimers(timerIds('cleanup','stream-1'));
    }else{
      closeLiveStream('sid-1','stream-1');
      delete INFLIGHT['sid-1'];
      fireTimers(timerIds('backstop','stream-1'));
    }
    out.after_first_cleanup=concurrentSnapshot();
    await tool(second,'second-tool-2');
    out.after_second_tool=concurrentSnapshot();
  }else if(CASE==='reconnect'){
    // Same reattach sequence as the #5720 reattach lifecycle case.
    S.session={session_id:'sid-2'};
    closeLiveStream('sid-1');
    S.session={session_id:'sid-1'};
    S.activeStreamId='stream-1';
    attachLiveStream('sid-1','stream-1',[],{reconnecting:true});
    await settle();
    out.after_reattach=snapshot();
    const reconnected=FakeEventSource.instances.at(-1);
    if(reconnected===source) throw new Error('reattach did not open a new EventSource');
    out.after_first_fire=fireAllBackstops();
    await tool(reconnected,'tool-2');
    out.after_tool_2=snapshot();
    await doneEvent(reconnected);
    await settle();
    out.after_done=snapshot();
    out.after_end_fire=fireAllBackstops();
  }else if(CASE==='active_without_inflight'){
    // Only the S.activeStreamId leg names this stream: no INFLIGHT entry.
    delete INFLIGHT['sid-1'];
    out.before_fire=snapshot();
    out.after_first_fire=fireAllBackstops();
    out.after_second_fire=fireAllBackstops();
  }else if(CASE==='inflight_other_stream'){
    // The session has moved on to a newer stream: S.activeStreamId and the
    // session's INFLIGHT entry both name stream-1b, not this stream.
    closeLiveStream('sid-1','stream-1');
    S.activeStreamId='stream-1b';
    INFLIGHT['sid-1']={messages:[],uploaded:[],toolCalls:[],streamId:'stream-1b'};
    out.before_fire=snapshot();
    out.after_first_fire=fireAllBackstops();
  }else if(CASE==='reconnect_done_stale_inflight'){
    // Reattach, finish on the new transport, then leave a stale INFLIGHT entry
    // naming the stream. The first attach never saw `done`.
    S.session={session_id:'sid-2'};
    closeLiveStream('sid-1');
    S.session={session_id:'sid-1'};
    S.activeStreamId='stream-1';
    attachLiveStream('sid-1','stream-1',[],{reconnecting:true});
    await settle();
    const reconnected=FakeEventSource.instances.at(-1);
    if(reconnected===source) throw new Error('reattach did not open a new EventSource');
    const beforeDone=new Set(allTimers.keys());
    await doneEvent(reconnected);
    await settle();
    INFLIGHT['sid-1']={messages:[],uploaded:[],toolCalls:[],streamId:'stream-1'};
    const doneCleanups=new Set(newTimerIds(beforeDone,'cleanup'));
    const chainIds=backstopIds().filter(id=>!doneCleanups.has(id));
    out.after_done=Object.assign(snapshot(),{done_cleanups:doneCleanups.size,chain_timers:chainIds.length});
    // Fire only the two creation backstop chains: done's explicit cleanup
    // shares their 600000 ms delay and would delete the entry first.
    const before=backstopIds();
    fireTimers(chainIds);
    out.after_chain_fire=Object.assign(snapshot(before),{
      chain_timers:backstopIds().filter(id=>!doneCleanups.has(id)).length,
    });
  }else if(CASE==='give_up_reattach'){
    // The transport errors and every status probe fails, so this attach gives
    // up: it schedules its 120 s explicit cleanup and surfaces the error.
    await source.emit('error',{});
    await drainShortTimers(()=>timerIds('cleanup').length>0);
    giveUpCleanupIds=timerIds('cleanup');
    out.after_give_up=snapshot();
    // Within that window the session reattaches to the same, still-running
    // stream; the new attach reuses the registry.
    S.session={session_id:'sid-1'};
    S.activeStreamId='stream-1';
    attachLiveStream('sid-1','stream-1',[],{reconnecting:true});
    await settle();
    const reconnected=FakeEventSource.instances.at(-1);
    if(reconnected===source) throw new Error('reattach did not open a new EventSource');
    out.after_reattach=snapshot();
    fireTimers(giveUpCleanupIds);
    out.after_give_up_cleanup=snapshot();
    await tool(reconnected,'tool-2');
    out.after_tool_2=snapshot();
    const beforeDone=new Set(allTimers.keys());
    await doneEvent(reconnected);
    await settle();
    const doneCleanups=newTimerIds(beforeDone,'cleanup');
    out.after_done=Object.assign(snapshot(),{done_cleanups:doneCleanups.length});
    // The newest attach's own explicit cleanup still deletes the entry.
    fireTimers(doneCleanups);
    out.after_done_cleanup=snapshot();
    out.after_end_fire=fireAllBackstops();
  }else{
    throw new Error('unknown case '+CASE);
  }
  out.console_warnings=consoleWarnings;
  process.stdout.write(JSON.stringify(out));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
