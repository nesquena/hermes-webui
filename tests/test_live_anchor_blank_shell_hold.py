"""Regression tests for the live-anchor blank-shell hold (screen-erase recurrence).

At each paragraph->tool boundary and each Thinking-line display, the live-scene
rebuild in `renderLiveAnchorActivityScene` (compact_worklog path) sweeps the live
turn's scene rows and repaints them. When the incoming scene has no renderable
rows yet — the gap between a paragraph ending and the tool/Thinking row arriving
— the sweep collapses the live turn to a blank shell that the bottom-pinned
viewport lands on: the full-window blank flash Joe reported ("the screen blanks
and has to redraw UNNECESARILY" around paragraph ends / tool / Thinking lines).

Fix: when the scene has no rows, skip the rebuild (keep the previous scene rows
on screen) and hold the turn's current height as a min-height placeholder until
real rows arrive; drop the placeholder once they paint.

Node-harness pattern (extractFunc + mock DOM) shared with the sibling scroll
regression suites. Every behavioral test is designed to FAIL on the pre-fix code
and PASS only with the hold.
"""
import json
import pathlib
from tests._jsfn import node_config
import subprocess
import tempfile

import pytest

from tests._jsfn import function_body as _extract_js_function

ROOT = pathlib.Path(__file__).parent.parent
UI_JS_PATH = ROOT / "static" / "ui.js"
NODE, NODE_AVAILABLE = node_config()

pytestmark = pytest.mark.skipif(not NODE_AVAILABLE, reason="node not on PATH")


def _run_node(source: str) -> str:
    with tempfile.NamedTemporaryFile(
        "w", suffix=".cjs", encoding="utf-8", dir=ROOT, delete=False
    ) as script:
        script.write(source)
        script_path = pathlib.Path(script.name)
    try:
        result = subprocess.run(
            [NODE, str(script_path)], cwd=str(ROOT),
            capture_output=True, text=True, timeout=30,
        )
    finally:
        script_path.unlink(missing_ok=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


_STUBS = """
let rowsValue=[];
function _anchorSceneRowsForRendering(){ return rowsValue; }
function chatActivityMode(){ return 'compact_worklog'; }
function isSimplifiedToolCalling(){ return true; }
function _resetMismatchedLiveAssistantTurnForSession(){ return false; }
function _renderLiveAnchorActivitySceneTransparent(){ return true; }
const S={session:{session_id:'sid-1',pending_started_at:1},activeStreamId:'stream-1'};
const oldRowA={removed:false, getAttribute(k){return k==='data-anchor-scene-row'?'1':null;}, remove(){this.removed=true;}};
const oldRowB={removed:false, getAttribute(k){return k==='data-anchor-scene-row'?'1':null;}, remove(){this.removed=true;}};
// The live worklog group the second sweep (.tool-worklog-group[data-live-tool-call-group])
// removes on a gap when retainedGroup is null. Its scene rows (oldRowA/oldRowB) live in
// its list, so removing the group erases them. greptile P1 #4994217383: the old mock
// returned [] for this selector, so the sweep-erasure path was never exercised.
const worklogList={children:[oldRowA,oldRowB],innerHTML:'rows',querySelectorAll(){return [oldRowA,oldRowB];}};
const worklogGroup={dataset:{},classList:{add(){}},setAttribute(){},removed:false,
  getAttribute(k){return k==='data-live-tool-call-group'?'1':null;},
  remove(){this.removed=true;},querySelectorAll(){return [oldRowA,oldRowB];}};
const proseBubble={removed:false,hidden:false,dataset:{},
  classList:{add(){}}, setAttribute(){}, remove(){this.removed=true;}};
const blocks={
  querySelector(){ return null; },
  querySelectorAll(sel){
    if(sel.indexOf('data-anchor-scene-row')>=0||sel.indexOf('data-anchor-scene-owner')>=0) return [oldRowA,oldRowB];
    if(sel.indexOf('data-live-tool-call-group')>=0||sel.indexOf('tool-worklog-group')>=0||sel.indexOf('live-worklog')>=0) return [worklogGroup];
    if(sel.indexOf('data-live-assistant')>=0) return [proseBubble];
    return [];
  },
};
const turn={dataset:{},style:{},offsetHeight:500,isConnected:true,
  setAttribute(){}, querySelectorAll(){return [];}};
const el={scrollHeight:90453,clientHeight:427,_top:89577,
  get scrollTop(){return this._top;}, set scrollTop(v){this._top=v;},
  contains(t){return t===this;}, querySelector(){return null;}};
const msgInner={style:{},dataset:{}};
const emptyState={style:{display:''}};
function $(id){ if(id==='messages')return el; if(id==='msgInner')return msgInner;
  if(id==='emptyState')return emptyState; if(id==='liveAssistantTurn')return turn; return null; }
const CSS={escape(v){return v;}};
const callbacks=[];
function requestAnimationFrame(cb){callbacks.push(cb);}
function _captureMessageScrollSnapshot(){return {top:89577,bottom:427,scrollHeight:90453,pinned:true,userUnpinned:false,inputGeneration:0};}
function _prepareLiveAnchorScrollRebuildGuard(){return {readerAwayFromBottom:false, release(){}};}
function _assistantTurnBlocks(){return blocks;}
function _captureWorklogDetailDisclosureState(){return null;}
function _anchorSceneWorklogGroup(){return {classList:{add(){}},dataset:{}};}
function _renderAnchorSceneRowsIntoWorklog(){return true;}
function _toolWorklogListEl(){return {innerHTML:''};}
function _syncToolCallGroupSummary(){}
function _restoreWorklogDetailDisclosureState(){}
function _startActivityElapsedTimer(){}
function _dedupeLiveProcessedWorklogAnchors(){}
function _moveLiveRunStatusToTurnEnd(){}
function _restoreMessageScrollSnapshotSameFrame(){}
function _restoreLiveAnchorScrollSnapshotAfterRebuild(){}
function scrollIfPinned(){}
function _createAssistantTurn(){return turn;}
"""

_GAP_BODY = """
rowsValue=[];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:[]},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({
  rendered,
  oldRowRemoved:oldRowA.removed||oldRowB.removed,
  worklogGroupRemoved:worklogGroup.removed||false,
  placeholder:turn.dataset.anchorBlankPlaceholder||'',
  minHeight:turn.style.minHeight||'',
}));
"""

_FILL_BODY = """
rowsValue=[{toolName:'python3',status:'running'}];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:[{toolName:'python3'}]},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({
  rendered,
  oldRowRemoved:oldRowA.removed||oldRowB.removed,
  placeholder:turn.dataset.anchorBlankPlaceholder||'',
  minHeight:turn.style.minHeight||'',
  proseHidden:!!proseBubble.hidden,
}));
"""

_TWOPHASE_BODY = """
rowsValue=[];
const r1=renderLiveAnchorActivityScene('stream-1',{activity_rows:[]},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
const ph1=turn.dataset.anchorBlankPlaceholder||'';
const mh1=turn.style.minHeight||'';
const oldRemovedAfterGap=oldRowA.removed||oldRowB.removed;
rowsValue=[{toolName:'python3',status:'running'}];
const r2=renderLiveAnchorActivityScene('stream-1',{activity_rows:[{toolName:'python3'}]},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({r1,r2,ph1,mh1,oldRemovedAfterGap,
  ph2:turn.dataset.anchorBlankPlaceholder||'',mh2:turn.style.minHeight||'',
  oldRemoved:oldRowA.removed||oldRowB.removed,proseHidden:!!proseBubble.hidden}));
"""

_THINKING_BODY = """
rowsValue=[{role:'thinking',text:'reasoning about the problem',local_id:'t1'}];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:[{role:'thinking',text:'reasoning about the problem'}]},{sessionId:'sid-1'});
// Measure the footprint hold DURING the rebuild, before the rAF drain: this is the
// exact moment the bottom-pinned viewport would land on a collapsed shell when the
// Thinking line folds the prose into the worklog.
const phDuringRebuild=turn.dataset.anchorBlankPlaceholder||'';
const mhDuringRebuild=turn.style.minHeight||'';
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({
  rendered,
  phDuringRebuild,
  mhDuringRebuild,
  proseHidden:!!proseBubble.hidden,
}));
"""


_PENDING_STUBS = """
const sceneBody={__smdParser:{pending:'d'}};
const makeSceneNode=(body,rowId='')=>({hidden:false,dataset:{anchorRowId:rowId},classList:{add(){}},setAttribute(){},removeAttribute(){},
  getAttribute(k){return k==='data-anchor-row-id'?rowId:null;},
  querySelector(sel){return sel==='.msg-body'?body:null;}});
const completedSceneNode=makeSceneNode({});
const sceneProseNode=makeSceneNode(sceneBody,'live-prose:1');
const originalBlocksQuery=blocks.querySelectorAll;
blocks.querySelectorAll=function(sel){
  if(sel.indexOf('data-anchor-scene-prose')>=0) return [completedSceneNode,sceneProseNode];
  return originalBlocksQuery.call(this,sel);
};
"""

_PENDING_BODY = """
rowsValue=[{role:'prose',text:'Before command',status:'running',local_id:'live-prose:1'},{role:'tool',text:'tool',status:'running',local_id:'tool-1'}];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:rowsValue},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
const pendingResult={rendered,legacyHidden:!!proseBubble.hidden,sceneHidden:!!sceneProseNode.hidden,completedHidden:!!completedSceneNode.hidden,
  placeholder:turn.dataset.anchorBlankPlaceholder||'',minHeight:turn.style.minHeight||''};
sceneBody.__smdParser=null;
const renderedAgain=renderLiveAnchorActivityScene('stream-1',{activity_rows:rowsValue},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({pendingResult,releaseResult:{renderedAgain,legacyHidden:!!proseBubble.hidden,
  sceneHidden:!!sceneProseNode.hidden,completedHidden:!!completedSceneNode.hidden,placeholder:turn.dataset.anchorBlankPlaceholder||'',minHeight:turn.style.minHeight||''}}));
"""

_NORMAL_PENDING_BODY = """
rowsValue=[{role:'prose',text:'Before command',status:'running',local_id:'live-prose:1'}];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:rowsValue},{sessionId:'sid-1'});
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({rendered,legacyHidden:!!proseBubble.hidden,sceneHidden:!!sceneProseNode.hidden,
  completedHidden:!!completedSceneNode.hidden,placeholder:turn.dataset.anchorBlankPlaceholder||'',minHeight:turn.style.minHeight||''}));
"""


_SHRINK_BODY = """
el.scrollHeight=700; el.clientHeight=200; el._top=600;
let intrinsicHeight=100;
Object.defineProperty(turn,'offsetHeight',{get(){return this.style.minHeight?500:intrinsicHeight;}});
turn.style.minHeight='500px';
turn.parentNode={insertBefore(node){this.reserve=node;}};
document={createElement:()=>({style:{},dataset:{},setAttribute(){}}),getElementById(id){return $(id);}};
rowsValue=[{toolName:'python3',status:'running'}];
const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:[{toolName:'python3'}]},{sessionId:'sid-1'});
const during={placeholder:turn.dataset.anchorBlankPlaceholder||'',minHeight:turn.style.minHeight||''};
while(callbacks.length) callbacks.shift()();
console.log(JSON.stringify({rendered,during,placeholder:turn.dataset.anchorBlankPlaceholder||'',minHeight:turn.style.minHeight||'',reserveHeight:turn.parentNode.reserve?turn.parentNode.reserve.style.height:'',scrollTop:el.scrollTop}));
"""


def _blank_shell_harness(*, mode: str) -> str:
    js = UI_JS_PATH.read_text(encoding="utf-8")
    fn = _extract_js_function(js, "renderLiveAnchorActivityScene")
    body = {"gap": _GAP_BODY, "fill": _FILL_BODY, "twophase": _TWOPHASE_BODY, "thinking": _THINKING_BODY, "pending": _PENDING_BODY, "normal_pending": _NORMAL_PENDING_BODY, "burst": _BURST_BODY, "shrink": _SHRINK_BODY}[mode]
    stubs = _STUBS + (_PENDING_STUBS if mode in ("pending", "normal_pending") else "")
    if mode == "burst":
        stubs += _BURST_STUBS
    return fn + stubs + body


def test_gap_scene_keeps_previous_rows_and_holds_footprint():
    """rows=[] (paragraph ended, tool/Thinking row not yet arrived): the sweep is
    skipped, the previous scene rows stay on screen, and the turn holds its height
    as a placeholder. Neutering the early-return makes the sweep remove the rows AND
    the live worklog group that holds them (greptile P1 #4994217383)."""
    result = json.loads(_run_node(_blank_shell_harness(mode="gap")))
    assert result == {
        "rendered": True,
        "oldRowRemoved": False,
        "worklogGroupRemoved": False,
        "placeholder": "1",
        "minHeight": "500px",
    }


def test_filled_scene_sweeps_old_rows_and_clears_placeholder():
    """rows present: the sweep removes the previous scene rows and the placeholder
    floor is dropped once the real rows paint (prose folds into the worklog)."""
    result = json.loads(_run_node(_blank_shell_harness(mode="fill")))
    assert result == {
        "rendered": True,
        "oldRowRemoved": True,
        "placeholder": "",
        "minHeight": "",
        "proseHidden": True,
    }


def test_gap_then_fill_holds_then_releases():
    """Two-phase: the gap call holds the footprint and keeps the rows; the follow-up
    filled call sweeps the old rows, clears the placeholder, and folds the prose."""
    result = json.loads(_run_node(_blank_shell_harness(mode="twophase")))
    assert result == {
        "r1": True, "r2": True,
        "ph1": "1", "mh1": "500px",
        "oldRemovedAfterGap": False,
        "ph2": "", "mh2": "",
        "oldRemoved": True,
        "proseHidden": True,
    }


def test_running_prose_folds_without_waiting_for_normal_parser_tail():
    """An ordinary running prose row folds while smd holds its usual last character."""
    result = json.loads(_run_node(_blank_shell_harness(mode="normal_pending")))
    assert result == {
        "rendered": True,
        "legacyHidden": True,
        "sceneHidden": False,
        "completedHidden": False,
        "placeholder": "",
        "minHeight": "",
    }


def test_handoff_prose_waits_for_parser_tail_before_folding_legacy_bubble():
    """A running incremental row can still have a pending parser tail. Keep the
    authoritative legacy bubble visible and hold the fold until that tail clears;
    otherwise the visible text loses its final character at the tool handoff."""
    result = json.loads(_run_node(_blank_shell_harness(mode="pending")))
    assert result == {
        "pendingResult": {
            "rendered": True,
            "legacyHidden": False,
            "sceneHidden": True,
            "completedHidden": False,
            "placeholder": "1",
            "minHeight": "500px",
        },
        "releaseResult": {
            "renderedAgain": True,
            "legacyHidden": True,
            "sceneHidden": False,
            "completedHidden": False,
            "placeholder": "",
            "minHeight": "",
        },
    }


def test_thinking_row_fold_holds_footprint_during_rebuild():
    """The Thinking-line display folds the prose bubble into the worklog on a NON-empty
    scene (rows=[thinking]). The footprint must be held DURING the rebuild — the moment
    the bottom-pinned viewport would otherwise land on a collapsed blank shell. Neutering
    the always-hold placeholder makes phDuringRebuild empty and the test fails."""
    result = json.loads(_run_node(_blank_shell_harness(mode="thinking")))
    assert result == {
        "rendered": True,
        "phDuringRebuild": "1",
        "mhDuringRebuild": "500px",
        "proseHidden": True,
    }


_BURST_STUBS = """
let burstSceneNodes=[oldRowA,oldRowB];
function burstMakeNode(row,index){
  return {removed:false,hidden:false,dataset:{},classList:{add(){}},setAttribute(){},removeAttribute(){},
    getAttribute(k){return k==='data-anchor-scene-row'?'1':null;},
    remove(){this.removed=true;}};
}
const originalBurstQuery=blocks.querySelectorAll;
blocks.querySelectorAll=function(sel){
  if(sel.indexOf('data-anchor-scene-row')>=0||sel.indexOf('data-anchor-scene-owner')>=0){
    return burstSceneNodes.filter(node=>!node.removed);
  }
  return originalBurstQuery.call(this,sel);
};
_renderAnchorSceneRowsIntoWorklog=function(group,sectionRows){
  burstSceneNodes=sectionRows.map((row,index)=>burstMakeNode(row,index));
  worklogGroup.removed=false;
  return true;
};
function burstVisibleRows(){
  return burstSceneNodes.filter(node=>!node.removed&&!node.hidden).length+(proseBubble.hidden?0:1);
}
function burstSnapshot(label){
  return {label,visible:burstVisibleRows(),sceneRows:burstSceneNodes.filter(node=>!node.removed).length,
    proseHidden:!!proseBubble.hidden,placeholder:turn.dataset.anchorBlankPlaceholder||'',
    minHeight:turn.style.minHeight||''};
}
"""


_BURST_BODY = """
function burstRender(rows,label){
  rowsValue=rows;
  const rendered=renderLiveAnchorActivityScene('stream-1',{activity_rows:rows},{sessionId:'sid-1'});
  const during=burstSnapshot(label+'_during');
  while(callbacks.length) callbacks.shift()();
  const after=burstSnapshot(label+'_after');
  return {rendered,during,after};
}
const paragraph=burstRender([{role:'prose',text:'off-screen paragraph',status:'running',local_id:'prose-1'}],'paragraph');
const gap=burstRender([], 'gap');
const tool1=burstRender([{role:'tool',text:'first',status:'running',local_id:'tool-1'}],'tool1');
const tool2=burstRender([{role:'tool',text:'second',status:'running',local_id:'tool-2'}],'tool2');
const tool3=burstRender([{role:'tool',text:'third',status:'running',local_id:'tool-3'}],'tool3');
const snapshots=[paragraph,gap,tool1,tool2,tool3];
let blankFrames=0;
for(const phase of snapshots){
  for(const key of ['during','after']){
    if(phase[key].visible===0) blankFrames++;
  }
}
console.log(JSON.stringify({paragraph,gap,tool1,tool2,tool3,blankFrames}));
"""


def test_offscreen_paragraph_toolcall_burst_never_has_zero_visible_rows():
    """Paragraph -> empty tool gap -> three close tool rows must never expose
    a zero-visible-row live scene, including during the rebuild itself.
    """
    result = json.loads(_run_node(_blank_shell_harness(mode="burst")))
    assert result["blankFrames"] == 0, result
    gap = result["gap"]
    assert gap["during"]["visible"] > 0, result
    assert gap["after"]["visible"] > 0, result
    assert gap["during"]["placeholder"] == "1", result
    assert gap["during"]["minHeight"] == "500px", result
    for phase in ("tool1", "tool2", "tool3"):
        assert result[phase]["after"]["visible"] > 0, result


def test_shorter_rows_transfer_shrink_to_offscreen_reserve():
    """A 500px old footprint with a 100px replacement keeps scrollTop stable
    by moving 400px into an off-screen sibling reserve, not a visible floor."""
    result = json.loads(_run_node(_blank_shell_harness(mode="shrink")))
    assert result == {
        "rendered": True,
        "during": {"placeholder": "1", "minHeight": "500px"},
        "placeholder": "1",
        "minHeight": "",
        "reserveHeight": "400px",
        "scrollTop": 600,
    }, result