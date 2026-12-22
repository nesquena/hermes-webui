"""#8894: a late metadata response must not re-add the previous stream's prompt
as a ghost row, roll back S.activeStreamId, or clobber a newer in-tab send.

Drives the real `loadSession`, `_ensureMessagesLoaded`, and merge helpers from
`static/sessions.js` together with the real pending-prompt producer from
`static/ui.js` inside Node VM (matching `test_issue8701_stale_inflight_other_stream.py`).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

_OLD_PROMPT = "running prompt"
_NEW_PROMPT = "JUST SENT"

_UI_PRODUCER = (
    "_pendingCurrentTailUserMessage",
    "_messageTimestampSeconds",
    "_activeTurnTokenMatches",
    "_pendingActiveTurnUserMessage",
    "getPendingSessionMessage",
    "_isContextCompactionMessage",
    "_isContextCompactionText",
    "msgContent",
    "_displayOnlyIndexState",
    "_markDisplayOnlyRow",
    "_displayOnlyRawIndices",
    "_displayOnlyCountBefore",
    "_displayOnlyRowAt",
    "_messageSessionIndexForRawIdx",
    "_messageSessionIndexBase",
)

_SESSIONS_OPTIONAL = (
    "_inflightHasVisibleLiveState",
    "_serverLiveSnapshotInflight",
    "_selectLiveRecoveryInflight",
    "_notifyRunJournalSideEffectRecoveryTruncation",
    "_renderRuntimeJournalAnchorActivityScene",
    "_projectInflightMessagesForActivityBursts",
    "_ensureInflightLiveAssistantMessage",
    "_prepareRunningLiveTail",
    "_dropCurrentTurnAssistantMessages",
    "_inflightTurnOwnerStart",
    "_inflightNamesOtherStream",
    "_captureLoadMetadataLiveState",
    "_reconcileStaleMetadataSession",
    "_snapshotLiveTurnBeforeMsgs",
    "_hasOpenLiveStream",
    "_detectPostMsgsSupersede",
    "_inflightHasLiveOrPendingPrompt",
    "_appendOptimisticUserTail",
    "_stripStalePendingFieldsOnSupersede",
    "_mergeSupersededInflightTail",
    "_applySupersededStream",
    "_reconcileInflightTailAfterMsgs",
    "_reconcileEndedInflightAfterMsgs",
    "_reconcileIdleAfterMsgsLoad",
    "_reconcileIdleLoadFailure",
)

_STUBS = """
const assert=require('assert');
var S={session:{session_id:'s1'},messages:[],busy:true,activeStreamId:null};
let _oldestIdx=0; let _loadingOlder=false; let _yoloEnabled=false; let reads=0;
let _loadingSessionId='s1'; let _loadSessionGeneration=0; let _pendingCarryForwardSnapshot=null;
let _sameSessionForceReloadHint=null; let _messagesTruncated=false; let _msgLimitMax=500;
const _MSG_LIMIT_MAX=500;
var INFLIGHT={}; var LIVE_STREAMS={}; var window={};
var document={getElementById:()=>null};
var localStorage={getItem:()=>null,setItem:()=>{},removeItem:()=>{}};
const attachCalls=[];
function $(){return null;}
function _messageReloadLimitForSession(){return 30;}
function _clearSameSessionForceReloadHint(){}
function clearLiveToolCards(){}
function _syncToolCallsForLoadedMessages(){}
function _isSessionActivelyViewedForList(){return true;}
function _setSessionViewedCount(){}
function _captureSameSessionForceReloadHint(){}
function _rearmActiveSessionStream(){}
function stopApprovalPolling(){}
function hideApprovalCard(){}
function _updateYoloPill(){}
function _resolveSessionModelForDisplaySoon(){}
function _acknowledgeSessionVisit(){}
function _setActiveSessionUrl(){}
function _isMessagingSession(){return false;}
function _hideHandoffHint(){}
function _deferWorkspaceRefreshForSession(){}
function _normalizeInflightReplayCursorForReattach(){}
function clearInflightState(){}
function syncTopbar(){}
function renderMessages(){}
function renderSessionList(){}
function ensureLiveWorklogShell(){}
function startApprovalPolling(){}
function setComposerStatus(){}
function setStatus(){}
function updateSendBtn(){}
function updateQueueBadge(){}
function setBusy(value){S.busy=value;}
function showToast(){}
function _handleComposerDraftPostFailure(){}
function _clearDeferredActiveSessionExternalRefresh(){}
function attachLiveStream(sid,streamId,uploaded,opts){
  attachCalls.push({sid,streamId,uploaded:Array.isArray(uploaded)?uploaded.slice():[],reconnecting:!!(opts&&opts.reconnecting)});
}
"""


def _function_source(src: str, name: str) -> str:
    marker = "function " + name + "("
    plain = src.find(marker)
    if plain == -1:
        return ""
    async_at = src.find("async " + marker)
    start = async_at if async_at != -1 and async_at < plain else plain
    brace = src.index("{", start)
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"unterminated function {name}")


def _const_source(src: str, name: str) -> str:
    marker = "const " + name + "="
    if marker not in src:
        return ""
    start = src.index(marker)
    return src[start : src.index(";", start) + 1]


def _prelude() -> str:
    start = SESSIONS_JS.index("function _messageComparableText")
    helpers = SESSIONS_JS[start : SESSIONS_JS.index("// Load older messages", start)]
    parts = [_STUBS, _const_source(UI_JS, "_PENDING_ACTIVE_TURN_TS_EPSILON")]
    parts += [_function_source(UI_JS, n) for n in _UI_PRODUCER]
    if "function _messageSessionIndexBase(" not in UI_JS:
        parts.append("function _messageSessionIndexBase(){return _oldestIdx;}")
    parts.append(helpers)
    parts += [_function_source(SESSIONS_JS, n) for n in _SESSIONS_OPTIONAL if ("function " + n + "(") not in helpers]
    parts += [_function_source(SESSIONS_JS, "loadSession"), _function_source(SESSIONS_JS, "_ensureMessagesLoaded")]
    parts.append(
        "const view=(rows)=>rows.map(m=>m?({role:m.role,content:String(m.content),"
        "live:!!m._live,displayOnly:!!m._displayOnlyRow}):null);"
    )
    return "\n".join(parts)


def _node(script: str) -> dict:
    done = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, check=False, cwd=ROOT, timeout=60)
    assert done.returncode == 0, done.stderr or done.stdout
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "variant", ["absent-replaced", "replaced", "replaced-same-stream-id", "stream-reassigned"]
)
def test_late_metadata_drops_ghost_prompt_and_keeps_active_stream(variant):
    """All 4 #8894 variants: late metadata naming stream-1 arrives after this tab
    moved to stream-2. Must NOT re-add 'running prompt' or roll back activeStreamId."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const VARIANT={json.dumps(variant)};
const metadataSession={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
const sentSession={{...metadataSession,active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:NEW,messages:[{{role:'user',content:'history',_ts:10}},
    {{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMetadata=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(resolve=>{{
    deliverMetadata=()=>resolve({{session:JSON.parse(JSON.stringify(metadataSession))}});
  }});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(sentSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(metadataSession));
S.activeStreamId='stream-1';
if(VARIANT!=='absent-replaced'){{
  INFLIGHT.s1={{streamId:'stream-0',toolCalls:[],messages:[{{role:'user',content:'stale prompt',_ts:50,_pending:true}},
    {{role:'assistant',content:'stale partial',_live:true}}]}};
}}
const atStart=INFLIGHT.s1;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.session={{...sentSession}};
  S.messages=[{{role:'user',content:NEW,_ts:199.9,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}];
  S.busy=true;
  S.activeStreamId='stream-2';
  if(VARIANT==='stream-reassigned'){{
    INFLIGHT.s1.streamId='stream-2';
    INFLIGHT.s1.messages=S.messages.slice();
  }}else{{
    INFLIGHT.s1={{streamId:VARIANT==='replaced-same-stream-id'?'stream-0':'stream-2',
      messages:S.messages.slice(),toolCalls:[]}};
  }}
  const sent=INFLIGHT.s1;
  assert.equal(sent===atStart,VARIANT==='stream-reassigned');
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({{
    sameEntry:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    busy:S.busy,
    rows:view(S.messages),
    cachedRows:view(INFLIGHT.s1.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["sameEntry"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    # Note: _dropCurrentTurnAssistantMessages() intentionally drops a trailing
    # persisted assistant row when a _live assistant row is merged before the
    # new user prompt is persisted (pre-existing behavior outside #8894).
    assert contents == ["history", _NEW_PROMPT, "new partial answer"], out["rows"]
    cached_contents = [r["content"] for r in out["cachedRows"]]
    assert _OLD_PROMPT not in cached_contents, out["cachedRows"]
    assert cached_contents.count(_NEW_PROMPT) == 1, out["cachedRows"]


def test_real_send_shape_with_unchanged_stale_pending_user_message_drops_ghost():
    """Real send() does not overwrite S.session.pending_user_message from stream-1
    while moving S.activeStreamId and S.session.active_stream_id to stream-2."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const metadataSession={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:NEW,tool_calls:[],last_usage:{{}},message_count:2,
  messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMetadata=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(resolve=>{{
    deliverMetadata=()=>resolve({{session:JSON.parse(JSON.stringify(metadataSession))}});
  }});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(metadataSession));
S.activeStreamId='stream-1';
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  // Real send() leaves S.session.pending_user_message / pending_started_at at stream-1's values.
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  S.messages=[{{role:'user',content:NEW,_ts:199.9,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}];
  INFLIGHT.s1={{streamId:'stream-2',messages:S.messages.slice(),toolCalls:[]}};
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert [r["content"] for r in out["rows"]] == ["history", _NEW_PROMPT, "new partial answer"], out["rows"]


def test_stale_idle_metadata_keeps_new_stream_and_inflight():
    """Late metadata saying active_stream_id=null must not delete INFLIGHT or clear
    S.busy/S.activeStreamId when an in-tab send started stream-2 from an idle session."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const idleMeta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...idleMeta,active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:NEW,messages:[{{role:'user',content:'history',_ts:10}},
    {{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMetadata=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(resolve=>{{
    deliverMetadata=()=>resolve({{session:JSON.parse(JSON.stringify(idleMeta))}});
  }});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(idleMeta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  S.messages=[{{role:'user',content:NEW,_ts:199.9,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}];
  INFLIGHT.s1={{streamId:'stream-2',messages:S.messages.slice(),toolCalls:[]}};
  const sent=INFLIGHT.s1;
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    assert [r["content"] for r in out["rows"]] == ["history", _NEW_PROMPT, "new partial answer"], out["rows"]


@pytest.mark.parametrize("meta_stream", [None, "stream-1"], ids=["stale-idle", "stale-stream-1"])
@pytest.mark.parametrize("inflight_shape", ["minimal", "full-history", "already-persisted"])
def test_pre_start_optimistic_send_survives_late_metadata(meta_stream, inflight_shape):
    """A pre-/api/chat/start optimistic send (INFLIGHT without streamId, S.busy=true,
    S.activeStreamId=null) survives both stale idle and stale stream-1 metadata
    for both minimal and real send() full-history INFLIGHT arrays without duplication."""
    persisted_new = inflight_shape == "already-persisted"
    msgs = [
        {"role": "user", "content": "history", "_ts": 10},
        {"role": "assistant", "content": "historical answer", "_ts": 11},
    ]
    if persisted_new:
        msgs.append({"role": "user", "content": _NEW_PROMPT, "_ts": 199.9})
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const SHAPE={json.dumps(inflight_shape)};
const meta={{session_id:'s1',active_stream_id:{json.dumps(meta_stream)},pending_started_at:100,
  pending_user_message:{json.dumps(_OLD_PROMPT if meta_stream else None)},tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:{json.dumps(meta_stream)},tool_calls:[],last_usage:{{}},message_count:{len(msgs)},
  messages:{json.dumps(msgs)}}};
let deliverMetadata=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(resolve=>{{
    deliverMetadata=()=>resolve({{session:JSON.parse(JSON.stringify(meta))}});
  }});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId={json.dumps(meta_stream)};
S.busy={json.dumps(bool(meta_stream))};
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  // Pre-start send() sets S.busy=true, S.activeStreamId=null, INFLIGHT.s1 without streamId.
  S.busy=true;
  S.activeStreamId=null;
  const optUser={{role:'user',content:NEW,_ts:199.9,_pending:true}};
  S.messages=SHAPE==='minimal'
    ? [optUser]
    : [{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}},optUser];
  INFLIGHT.s1={{messages:S.messages.slice(),toolCalls:[]}};
  const sent=INFLIGHT.s1;
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] is None, out
    assert out["sessionActiveStreamId"] is None, out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert contents == ["history", "historical answer", _NEW_PROMPT], out["rows"]
    assert contents.count(_NEW_PROMPT) == 1, out["rows"]


def test_stale_runtime_journal_snapshot_does_not_overwrite_newer_inflight():
    """Late metadata carrying stream-1's runtime_journal_snapshot must not replace
    the newer stream-2 INFLIGHT entry."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2,
  runtime_journal_snapshot:{{stream_id:'stream-1',assistant_text:'old journal answer',reasoning_text:'',tool_calls:[],last_seq:5}}}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:NEW,tool_calls:[],last_usage:{{}},message_count:2,
  messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMetadata=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(resolve=>{{
    deliverMetadata=()=>resolve({{session:JSON.parse(JSON.stringify(meta))}});
  }});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session={{session_id:'s1',active_stream_id:'stream-1',pending_user_message:OLD,pending_started_at:100}};
S.activeStreamId='stream-1';
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  S.messages=[{{role:'user',content:NEW,_ts:199.9,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}];
  INFLIGHT.s1={{streamId:'stream-2',messages:S.messages.slice(),toolCalls:[]}};
  const sent=INFLIGHT.s1;
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    contents = [r["content"] for r in out["rows"]]
    assert "old journal answer" not in contents, out["rows"]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert _NEW_PROMPT in contents, out["rows"]


def test_send_during_ensure_messages_loaded_in_inflight_branch_keeps_new_turn():
    """Second await window (INFLIGHT branch): sending stream-2 while messages=1
    is in flight preserves JUST SENT, drops OLD ghost row, and keeps stream-2."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...meta,messages:[{{role:'user',content:'history',_ts:10}},
  {{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(resolve=>{{
    deliverMsgs=()=>resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  }});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},
  {{role:'assistant',content:'old partial',_live:true}}]}};
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  assert.equal(typeof deliverMsgs,'function');
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[{{role:'user',content:NEW,_ts:200,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}]}};
  const sent=INFLIGHT.s1;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert contents == ["history", _NEW_PROMPT, "new partial answer"], out["rows"]


def test_send_during_ensure_messages_loaded_in_idle_branch_keeps_turn_and_live_source():
    """Second await window (idle else branch): sending stream-2 while messages=1
    is in flight merges stream-2's tail, keeps S.activeStreamId/S.busy, skips
    stale pending merge, and does not tear down a non-CLOSED LIVE_STREAMS source."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...meta,messages:[{{role:'user',content:'history',_ts:10}},
  {{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(resolve=>{{
    deliverMsgs=()=>resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  }});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  assert.equal(typeof deliverMsgs,'function');
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[{{role:'user',content:NEW,_ts:200,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}]}};
  LIVE_STREAMS.s1={{streamId:'stream-2',source:{{readyState:0}}}};
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    attachCalls,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    assert out["attachCalls"] == [], out["attachCalls"]
    assert [r["content"] for r in out["rows"]] == ["history", _NEW_PROMPT, "new partial answer"], out["rows"]


def test_genuine_idle_reconcile_still_clears_stale_stream_and_inflight():
    """Preservation control: when the server reports active_stream_id=null and no
    new send happened mid-flight, loadSession still clears stale S.activeStreamId,
    S.busy, and INFLIGHT.s1."""
    script = (
        _prelude()
        + """
const meta={session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{},message_count:2};
const msgsSession={...meta,messages:[{role:'user',content:'history',_ts:10},
  {role:'assistant',content:'done answer',_ts:11}]};
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:JSON.parse(JSON.stringify(meta))});
  if(url.includes('messages=1')) return Promise.resolve({session:JSON.parse(JSON.stringify(msgsSession))});
  throw new Error('unexpected '+url);
}
S.session={session_id:'s1',active_stream_id:'stream-1'};
S.activeStreamId='stream-1';
S.busy=true;
INFLIGHT.s1={streamId:'stream-1',toolCalls:[],messages:[{role:'assistant',content:'stale',_live:true}]};
(async()=>{
  await loadSession('s1',{force:true});
  process.stdout.write(JSON.stringify({
    hasInflight:!!INFLIGHT.s1,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["hasInflight"] is False, out
    assert out["activeStreamId"] is None, out
    assert out["busy"] is False, out
    assert [r["content"] for r in out["rows"]] == ["history", "done answer"], out["rows"]


def test_server_turn_started_during_metadata_adopts_fresh_pending_prompt_once():
    """Preservation control: server_turn_started (stream-2, no INFLIGHT) arrives
    during messages=0; messages=1 returns stream-2 + 'server prompt'. The prompt
    is adopted and shown once with S.activeStreamId='stream-2'."""
    script = (
        _prelude()
        + """
const meta={session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:'old prompt',tool_calls:[],last_usage:{},message_count:2};
const msgsSession={session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'server prompt',tool_calls:[],last_usage:{},message_count:2,
  messages:[{role:'user',content:'history',_ts:10},{role:'assistant',content:'historical answer',_ts:11}]};
let deliverMetadata=null;
function api(url){
  if(url.includes('messages=0')) return new Promise(resolve=>{
    deliverMetadata=()=>resolve({session:JSON.parse(JSON.stringify(meta))});
  });
  if(url.includes('messages=1')) return Promise.resolve({session:JSON.parse(JSON.stringify(msgsSession))});
  throw new Error('unexpected '+url);
}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
(async()=>{
  const loading=loadSession('s1',{force:true});
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  deliverMetadata();
  await loading;
  process.stdout.write(JSON.stringify({
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    busy:S.busy,
    rows:view(S.messages),
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert "old prompt" not in contents, out["rows"]
    assert contents.count("server prompt") == 1, out["rows"]


def test_cross_session_switch_installs_target_session_normally():
    """Preservation control: switching s0 -> s1 installs s1 metadata normally."""
    script = (
        _prelude()
        + """
const meta={session_id:'s1',active_stream_id:'stream-s1',pending_started_at:300,
  pending_user_message:'s1 prompt',tool_calls:[],last_usage:{},message_count:1};
const msgsSession={...meta,messages:[{role:'user',content:'s1 hist',_ts:10}]};
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:JSON.parse(JSON.stringify(meta))});
  if(url.includes('messages=1')) return Promise.resolve({session:JSON.parse(JSON.stringify(msgsSession))});
  throw new Error('unexpected '+url);
}
S.session={session_id:'s0',active_stream_id:'stream-s0',pending_user_message:'s0 prompt'};
S.activeStreamId='stream-s0';
S.busy=true;
(async()=>{
  await loadSession('s1');
  process.stdout.write(JSON.stringify({
    sid:S.session.session_id,
    activeStreamId:S.activeStreamId,
    rows:view(S.messages),
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["sid"] == "s1", out
    assert out["activeStreamId"] == "stream-s1", out
    assert [r["content"] for r in out["rows"]] == ["s1 hist", "s1 prompt"], out["rows"]


def test_server_turn_started_during_idle_ensure_messages_loaded_keeps_fresh_pending_prompt():
    """When server_turn_started (stream-2, no INFLIGHT) lands during the idle branch's
    await _ensureMessagesLoaded, S.activeStreamId/S.busy stay on stream-2 and the other
    tab's fresh pending_user_message is merged instead of being skipped."""
    script = (
        _prelude()
        + """
const meta={session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{},message_count:2};
const msgsSession={session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'other tab prompt',tool_calls:[],last_usage:{},message_count:2,
  messages:[{role:'user',content:'history',_ts:10},{role:'assistant',content:'historical answer',_ts:11}]};
let deliverMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:JSON.parse(JSON.stringify(meta))});
  if(url.includes('messages=1')) return new Promise(resolve=>{
    deliverMsgs=()=>resolve({session:JSON.parse(JSON.stringify(msgsSession))});
  });
  throw new Error('unexpected '+url);
}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{
  const loading=loadSession('s1',{force:true});
  await new Promise(r=>setImmediate(r));
  assert.equal(typeof deliverMsgs,'function');
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    busy:S.busy,
    rows:view(S.messages),
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert contents.count("other tab prompt") == 1, out["rows"]


def test_superseding_send_during_failed_messages_load_does_not_leak_old_inflight():
    """If messages=1 rejects while a superseding send establishes stream-2 in the
    INFLIGHT branch, stream-1's inflightMessages must not leak into S.messages."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
let failMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise((_,reject)=>{{
    failMsgs=()=>reject(new Error('network blip'));
  }});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},
  {{role:'assistant',content:'old partial',_live:true}}]}};
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  assert.equal(typeof failMsgs,'function');
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  S.busy=true;
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[{{role:'user',content:NEW,_ts:200,_pending:true}},
    {{role:'assistant',content:'new partial answer',_live:true}}]}};
  const sent=INFLIGHT.s1;
  failMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert "old partial" not in contents, out["rows"]
    assert contents == [_NEW_PROMPT, "new partial answer"], out["rows"]


@pytest.mark.parametrize(
    "scenario",
    [
        "meta-stale-msgs-stale",
        "inflight-msgs-window",
        "idle-msgs-window",
        "prestart-then-poststart",
        "inflight-msgs-rejected",
    ],
)
def test_post_start_send_without_live_assistant_row_keeps_prompt(scenario):
    """Real send() does not add a _live assistant row until the first SSE chunk.
    Confirm all 5 pre-first-token await/failure windows keep JUST SENT exactly once
    and drop the prior stream's ghost prompt."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const NEW={json.dumps(_NEW_PROMPT)};
const SCENARIO={json.dumps(scenario)};
const baseHist=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}];
const meta=SCENARIO==='idle-msgs-window'
  ? {{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}}
  : {{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession=(SCENARIO==='inflight-msgs-window')
  ? {{...meta,active_stream_id:'stream-2',pending_started_at:200,pending_user_message:NEW,messages:baseHist}}
  : {{...meta,messages:baseHist}};
let deliverMeta=null, deliverMsgs=null, failMsgs=null;
function api(url){{
  if(url.includes('messages=0')){{
    if(SCENARIO==='meta-stale-msgs-stale'||SCENARIO==='prestart-then-poststart'){{
      return new Promise(r=>{{deliverMeta=()=>r({{session:JSON.parse(JSON.stringify(meta))}});}});
    }}
    return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  }}
  if(url.includes('messages=1')){{
    if(SCENARIO==='inflight-msgs-rejected'){{
      return new Promise((_,rej)=>{{failMsgs=()=>rej(new Error('network down'));}});
    }}
    return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  }}
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=meta.active_stream_id;
S.busy=!!meta.active_stream_id;
if(SCENARIO==='inflight-msgs-window'||SCENARIO==='inflight-msgs-rejected'){{
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},
    {{role:'assistant',content:'old partial',_live:true}}]}};
}}
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  const userRow={{role:'user',content:NEW,_ts:200,_pending:true}};
  if(SCENARIO==='meta-stale-msgs-stale'){{
    S.activeStreamId='stream-2';
    S.session.active_stream_id='stream-2';
    S.busy=true;
    INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[...baseHist,userRow]}};
    deliverMeta();
    await new Promise(r=>setImmediate(r));
    deliverMsgs();
  }}else if(SCENARIO==='prestart-then-poststart'){{
    S.busy=true;
    S.activeStreamId=null;
    INFLIGHT.s1={{messages:[...baseHist,userRow],toolCalls:[]}};
    deliverMeta();
    await new Promise(r=>setImmediate(r));
    S.activeStreamId='stream-2';
    S.session.active_stream_id='stream-2';
    INFLIGHT.s1.streamId='stream-2';
    deliverMsgs();
  }}else if(SCENARIO==='inflight-msgs-rejected'){{
    await new Promise(r=>setImmediate(r));
    S.activeStreamId='stream-2';
    S.session.active_stream_id='stream-2';
    S.busy=true;
    INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[...baseHist,userRow]}};
    failMsgs();
  }}else{{
    await new Promise(r=>setImmediate(r));
    S.activeStreamId='stream-2';
    S.session.active_stream_id='stream-2';
    S.busy=true;
    INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[...baseHist,userRow]}};
    deliverMsgs();
  }}
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert "old partial" not in contents, out["rows"]
    assert contents.count(_NEW_PROMPT) == 1, out["rows"]
    if scenario == "inflight-msgs-rejected":
        assert contents == [_NEW_PROMPT], out["rows"]
    else:
        assert contents == ["history", "historical answer", _NEW_PROMPT], out["rows"]


@pytest.mark.parametrize("msgs_fresh", [True, False], ids=["fresh-msgs", "stale-msgs"])
def test_server_turn_started_during_inflight_msgs_load_neutralizes_stale_inflight(msgs_fresh):
    """server_turn_started advances S.activeStreamId to stream-2 while
    INFLIGHT.s1 still holds stream-1 rows. Must NOT merge OLD/old partial onto stream-2."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const FRESH={json.dumps(msgs_fresh)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,pending_attachments:['old.png'],tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession=FRESH
  ? {{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
     pending_user_message:'NEW SERVER',pending_attachments:['new.png'],tool_calls:[],last_usage:{{}},message_count:2,
     messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}}
  : {{...meta,messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
INFLIGHT.s1={{streamId:'stream-1',toolCalls:[{{name:'old_tool',tid:'t1'}}],
  messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},{{role:'assistant',content:'old partial',_live:true}}]}};
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  // server_turn_started updates S.busy/S.activeStreamId/S.session.active_stream_id only.
  S.busy=true;
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    pendingMsg:S.session.pending_user_message||null,
    pendingAtt:S.session.pending_attachments||null,
    inflightStreamId:INFLIGHT.s1?INFLIGHT.s1.streamId:null,
    attachCalls,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    assert out["inflightStreamId"] == "stream-2", out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert "old partial" not in contents, out["rows"]
    if msgs_fresh:
        assert out["pendingMsg"] == "NEW SERVER", out
        assert out["pendingAtt"] == ["new.png"], out
        assert contents.count("NEW SERVER") == 1, out["rows"]
        assert out["attachCalls"] and out["attachCalls"][0]["uploaded"] == ["new.png"], out["attachCalls"]
    else:
        assert out["pendingMsg"] is None, out
        assert out["pendingAtt"] is None, out


@pytest.mark.parametrize("msgs_fresh", [True, False], ids=["fresh-msgs", "stale-msgs"])
def test_server_turn_started_during_idle_branch_after_stream1_meta_replaces_or_strips_stale_pending(msgs_fresh):
    """Meta named stream-1 (no INFLIGHT -> idle branch), then
    server_turn_started advances to stream-2 during messages=1."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const FRESH={json.dumps(msgs_fresh)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,pending_attachments:['old.png'],tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession=FRESH
  ? {{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
     pending_user_message:'NEW SERVER',pending_attachments:['new.png'],tool_calls:[],last_usage:{{}},message_count:2,
     messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}}
  : {{...meta,messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  S.busy=true;
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id,
    pendingMsg:S.session.pending_user_message||null,
    pendingStarted:S.session.pending_started_at||null,
    pendingAtt:S.session.pending_attachments||null,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["sessionActiveStreamId"] == "stream-2", out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    if msgs_fresh:
        assert out["pendingMsg"] == "NEW SERVER", out
        assert out["pendingStarted"] == 200, out
        assert out["pendingAtt"] == ["new.png"], out
        assert contents.count("NEW SERVER") == 1, out["rows"]
    else:
        assert out["pendingMsg"] is None, out
        assert out["pendingStarted"] is None, out
        assert out["pendingAtt"] is None, out


def test_optimistic_user_tail_does_not_duplicate_earlier_non_pending_prompt():
    """When INFLIGHT ends with [PREV (non-pending), NEW (_pending)] and
    messages=1 returns [PREV, 'server replied'], PREV must NOT be duplicated after the reply."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...meta,messages:[{{role:'user',content:'PREV',_ts:10}},
  {{role:'assistant',content:'server replied',_ts:11}}]}};
let deliverMeta=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(r=>{{deliverMeta=()=>r({{session:JSON.parse(JSON.stringify(meta))}});}});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.busy=true;
  S.activeStreamId=null;
  INFLIGHT.s1={{toolCalls:[],messages:[{{role:'user',content:'PREV',_ts:10}},
    {{role:'user',content:NEW,_ts:20,_pending:true}}]}};
  deliverMeta();
  await loading;
  process.stdout.write(JSON.stringify({{rows:view(S.messages)}}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["PREV", "server replied", _NEW_PROMPT], out["rows"]


def test_metadata_staleness_detects_inflight_stream_advance_even_if_active_stream_id_null():
    """If INFLIGHT[sid] advances to stream-2 while S.activeStreamId is still null
    and meta names null, loadSession must not delete INFLIGHT.s1 or clear S.busy."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...meta,messages:[{{role:'user',content:'history',_ts:10}},
  {{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMeta=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(r=>{{deliverMeta=()=>r({{session:JSON.parse(JSON.stringify(meta))}});}});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.busy=true;
  S.activeStreamId=null;
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[{{role:'user',content:NEW,_ts:20,_pending:true}}]}};
  const sent=INFLIGHT.s1;
  deliverMeta();
  await loading;
  process.stdout.write(JSON.stringify({{
    kept:INFLIGHT.s1===sent,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["kept"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert out["busy"] is True, out
    assert [r["content"] for r in out["rows"]] == ["history", "historical answer", _NEW_PROMPT], out["rows"]


def _server_turn_started_fn() -> str:
    msg_js = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    prep = _function_source(msg_js, "_prepareServerInitiatedInflight")
    idx = msg_js.index("addEventListener('server_turn_started',")
    end = msg_js.index("es.onerror =", idx)
    chunk = msg_js[idx:end]
    cb_start = chunk.index("{")
    cb_end = chunk.rindex("});")
    return prep + "\nfunction fireServerTurnStarted(e,sid)" + chunk[cb_start : cb_end + 1]


def _attach_server_initiated_stream_fn() -> str:
    msg_js = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    return (
        _function_source(msg_js, "_prepareServerInitiatedInflight")
        + "\n"
        + _function_source(msg_js, "_attachServerInitiatedStream")
    )


def _real_attach_live_stream_harness() -> str:
    msg_js = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
    a_start = msg_js.index("function attachLiveStream(")
    a_end = msg_js.index("\nfunction transcript(", a_start)
    attach_src = msg_js[a_start:a_end]
    return (
        """
var _STREAM_WAS_HIDDEN={};
var _STREAM_NOTIFICATION_BACKGROUND={};
var _desktopBackgroundedForNotifications=false;
var createdSources=[];
var location={href:'http://localhost/'};
document.hidden=false;
document.baseURI='http://localhost/';
document.querySelector=()=>null;
document.querySelectorAll=()=>[];
document.createElement=()=>({setAttribute(){},classList:{add(){},remove(){}},appendChild(){},querySelector:()=>null});
window.requestAnimationFrame=()=>1;
class EventSource{
  constructor(url){this.url=url;this.readyState=1;this.listeners={};createdSources.push(this);}
  addEventListener(type,cb){(this.listeners[type]=this.listeners[type]||[]).push(cb);}
  close(){this.readyState=2;}
  emit(type,data){for(const cb of (this.listeners[type]||[])) cb({data:JSON.stringify(data)});}
}
EventSource.CONNECTING=0;EventSource.OPEN=1;EventSource.CLOSED=2;
function requestAnimationFrame(){return 1;}
function cancelAnimationFrame(){}
function _bindStreamHiddenTracker(){}
function closeOtherLiveStreams(){}
function closeLiveStream(){}
function _suspendSessionStreamForLiveChat(){}
function _resumeSessionStreamAfterLiveChat(){}
function _completeAutomaticCompressionOnLiveProgress(){}
function _apiUrl(p){return p;}
function _runJournalReplayFloorForInflight(){return 0;}
function _runJournalReplayEventIdForInflight(){return '';}
function _persistInflightState(){}
function saveInflightState(){}
function _resetStreamScrollFollow(){}
function resetTurnWorkspaceMutations(){}
function showLiveRunStatus(){}
function _isSessionCurrentPane(sid){return !!(S.session&&S.session.session_id===sid);}
function startClarifyPolling(){}
function appendThinking(){}
function _liveThinkingPlacement(){return null;}
function _dispatchExtensionTurnLifecycle(){}
function _scheduleAnchorRegistryCleanup(){}
function _extractInlineThinkingFromContent(raw,existing){return {content:String(raw||''),reasoning:String(existing||'')};}
"""
        + attach_src
    )


def _realistic_attach_stub() -> str:
    return """
function attachLiveStream(sid,streamId,uploaded,opts){
  const reconnecting=!!(opts&&opts.reconnecting);
  attachCalls.push({sid,streamId,uploaded:Array.isArray(uploaded)?uploaded.slice():[],reconnecting});
  if(!INFLIGHT[sid]) INFLIGHT[sid]={messages:[...S.messages],uploaded:Array.isArray(uploaded)?uploaded.slice():[],toolCalls:[]};
  else if(Array.isArray(uploaded)&&uploaded.length) INFLIGHT[sid].uploaded=uploaded.slice();
  INFLIGHT[sid].streamId=streamId;
  LIVE_STREAMS[sid]={streamId,source:{readyState:1}};
}
function _isSessionCurrentPane(sid){return !!(S.session&&S.session.session_id===sid);}
function startClarifyPolling(){}
function watchInflightSession(){}
"""


@pytest.mark.parametrize("had_reattach", [True, False], ids=["with-reattach", "no-reattach"])
def test_real_server_turn_started_during_inflight_msgs_load_drops_old_stream_state(had_reattach):
    """Real server_turn_started clears stale stream-1 INFLIGHT before attachLiveStream,
    marks _serverTurnStarted, drops OLD/old partial/old_tool, merges NEW SERVER once,
    and avoids duplicate reconnect attachLiveStream calls."""
    script = (
        _prelude()
        + _realistic_attach_stub()
        + _server_turn_started_fn()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,pending_attachments:['old.png'],tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'NEW SERVER',pending_attachments:['new.png'],tool_calls:[],last_usage:{{}},message_count:2,
  messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
INFLIGHT.s1={{streamId:'stream-1',reattach:{json.dumps(had_reattach)},
  toolCalls:[{{name:'old_tool',tid:'t1'}}],
  messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},{{role:'assistant',content:'old partial',_live:true}}]}};
const replayedTools=[];
function appendLiveToolCard(tc,opts){{replayedTools.push({{tc,opts}});}}
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  fireServerTurnStarted({{data:JSON.stringify({{stream_id:'stream-2',pending_started_at:200}})}},'s1');
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    attachCalls,
    replayedTools,
    pendingMsg:S.session.pending_user_message||null,
    pendingAtt:S.session.pending_attachments||null,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["pendingMsg"] == "NEW SERVER", out
    assert out["pendingAtt"] == ["new.png"], out
    assert out["replayedTools"] == [], out["replayedTools"]
    assert len(out["attachCalls"]) == 1 and out["attachCalls"][0]["uploaded"] == [], out["attachCalls"]
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert "old partial" not in contents, out["rows"]
    assert contents.count("NEW SERVER") == 1, out["rows"]


def test_real_server_turn_started_during_idle_msgs_load_keeps_new_server_prompt():
    """Real server_turn_started creates INFLIGHT[sid] via attachLiveStream in
    the idle branch; loadSession must NOT treat it as a local prompt and drop NEW SERVER."""
    script = (
        _prelude()
        + _realistic_attach_stub()
        + _server_turn_started_fn()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,pending_attachments:['old.png'],tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'NEW SERVER',pending_attachments:['new.png'],tool_calls:[],last_usage:{{}},message_count:2,
  messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  fireServerTurnStarted({{data:JSON.stringify({{stream_id:'stream-2',pending_started_at:200}})}},'s1');
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    rows:view(S.messages),
    pendingMsg:S.session.pending_user_message||null,
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["pendingMsg"] == "NEW SERVER", out
    contents = [r["content"] for r in out["rows"]]
    assert _OLD_PROMPT not in contents, out["rows"]
    assert contents.count("NEW SERVER") == 1, out["rows"]


def test_keep_stale_until_loaded_does_not_duplicate_non_pending_prev_row():
    """Under keepStaleUntilLoaded, attachLiveStream copies S.messages ending in
    non-pending PREV; when messages=1 returns [PREV, 'server replied'], PREV must
    NOT be duplicated after the reply."""
    script = (
        _prelude()
        + _realistic_attach_stub()
        + _server_turn_started_fn()
        + """
const meta={session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{},message_count:1};
const msgsSession={session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'NEW SERVER',tool_calls:[],last_usage:{},message_count:2,
  messages:[{role:'user',content:'PREV',_ts:10},{role:'assistant',content:'server replied',_ts:11}]};
let deliverMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:JSON.parse(JSON.stringify(meta))});
  if(url.includes('messages=1')) return new Promise(r=>{deliverMsgs=()=>r({session:JSON.parse(JSON.stringify(msgsSession))});});
  throw new Error('unexpected '+url);
}
S.session=JSON.parse(JSON.stringify(meta));
S.messages=[{role:'user',content:'PREV',_ts:10}];
S.activeStreamId=null;
S.busy=false;
(async()=>{
  const loading=loadSession('s1',{force:true,keepStaleUntilLoaded:true});
  await new Promise(r=>setImmediate(r));
  fireServerTurnStarted({data:JSON.stringify({stream_id:'stream-2',pending_started_at:200})},'s1');
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({rows:view(S.messages)}));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["PREV", "server replied", "NEW SERVER"], out["rows"]


@pytest.mark.parametrize("branch", ["idle", "inflight"])
@pytest.mark.parametrize("att_mode", ["empty-array", "omitted"])
def test_msgs_pending_snapshot_clears_explicit_null_and_omitted_stale_fields(branch, att_mode):
    """When messages=1 returns stream-2 with null/empty/omitted pending fields,
    stale stream-1 pending_user_message, pending_started_at, pending_attachments,
    and pending_user_source must be cleared."""
    script = (
        _prelude()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const BRANCH={json.dumps(branch)};
const ATT_MODE={json.dumps(att_mode)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:OLD,pending_attachments:['old.png'],pending_user_source:'delegation_wakeup',
  tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:null,
  pending_user_message:null,tool_calls:[],last_usage:{{}},message_count:2,
  messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}]}};
if(ATT_MODE==='empty-array') msgsSession.pending_attachments=[];
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
if(BRANCH==='inflight'){{
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:OLD,_ts:100,_pending:true}},
    {{role:'assistant',content:'old partial',_live:true}}]}};
}}
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  S.busy=true;
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    pendingMsg:S.session.pending_user_message||null,
    pendingStarted:S.session.pending_started_at||null,
    pendingAtt:S.session.pending_attachments||null,
    pendingSrc:S.session.pending_user_source||null,
    hasSnapshot:Object.prototype.hasOwnProperty.call(S.session,'_msgsPendingSnapshot'),
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["pendingMsg"] is None, out
    assert out["pendingStarted"] is None, out
    assert out["pendingAtt"] is None, out
    assert out["pendingSrc"] is None, out
    assert out["hasSnapshot"] is False, out
    assert _OLD_PROMPT not in [r["content"] for r in out["rows"]], out["rows"]


@pytest.mark.parametrize("mode", ["post-start", "pre-start"])
def test_idle_branch_messages_rejection_preserves_mid_await_send(mode):
    """When idle-branch messages=1 rejects after a post-start or pre-start send
    began mid-await, loadSession must NOT overwrite #msgInner with an error message
    and must keep S.busy=true and JUST SENT visible."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const MODE={json.dumps(mode)};
const msgInner={{innerHTML:'initial'}};
$=function(id){{return id==='msgInner'?msgInner:null;}};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
let failMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise((_,rej)=>{{failMsgs=()=>rej(new Error('network down'));}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  S.busy=true;
  S.activeStreamId=MODE==='post-start'?'stream-2':null;
  if(MODE==='post-start') S.session.active_stream_id='stream-2';
  INFLIGHT.s1={{streamId:MODE==='post-start'?'stream-2':undefined,toolCalls:[],
    messages:[{{role:'user',content:NEW,_ts:200,_pending:true}}]}};
  failMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    innerHTML:msgInner.innerHTML,
    loadingSessionId:_loadingSessionId,
    activeStreamId:S.activeStreamId,
    busy:S.busy,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert "Failed to load messages" not in out["innerHTML"], out
    assert out["loadingSessionId"] is None, out
    assert out["busy"] is True, out
    assert out["activeStreamId"] == ("stream-2" if mode == "post-start" else None), out
    assert [r["content"] for r in out["rows"]] == [_NEW_PROMPT], out["rows"]


def test_pending_user_already_persisted_and_answered_is_not_duplicated():
    """When messages=1 already contains the just-sent prompt AND its reply
    ([PREV, NEW, replied]), _appendOptimisticUserTail must not append NEW a second time."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:3}};
const msgsSession={{...meta,messages:[
  {{role:'user',content:'PREV',_ts:10}},
  {{role:'user',content:NEW,_ts:20}},
  {{role:'assistant',content:'replied',_ts:21}},
]}};
let deliverMeta=null;
function api(url){{
  if(url.includes('messages=0')) return new Promise(r=>{{deliverMeta=()=>r({{session:JSON.parse(JSON.stringify(meta))}});}});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  S.busy=true;
  S.activeStreamId=null;
  INFLIGHT.s1={{toolCalls:[],messages:[{{role:'user',content:'PREV',_ts:10}},
    {{role:'user',content:NEW,_ts:20,_pending:true}}]}};
  deliverMeta();
  await loading;
  process.stdout.write(JSON.stringify({{rows:view(S.messages)}}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["PREV", _NEW_PROMPT, "replied"], out["rows"]


@pytest.mark.parametrize(
    "branch,recovered,empty_sid",
    [
        ("inflight", False, False),
        ("idle", False, False),
        ("inflight", True, False),
        ("inflight", False, True),
    ],
    ids=["inflight", "idle", "inflight-recovered", "inflight-empty-streamId"],
)
def test_keep_stale_until_loaded_with_server_turn_started_preserves_final_answer(branch, recovered, empty_sid):
    """Under keepStaleUntilLoaded:true, S.messages still holds stream-1's _live
    partial row. When server_turn_started attaches stream-2, it must strip copied
    _live/_pending rows so stream-1's finalized answer is NOT erased."""
    script = (
        _prelude()
        + _realistic_attach_stub()
        + _server_turn_started_fn()
        + f"""
const OLD={json.dumps(_OLD_PROMPT)};
const BRANCH={json.dumps(branch)};
const RECOVERED={json.dumps(recovered)};
const EMPTY_SID={json.dumps(empty_sid)};
const meta=BRANCH==='idle'
  ? {{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}}
  : {{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,pending_user_message:OLD,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'NEW SERVER',tool_calls:[],last_usage:{{}},message_count:3,
  messages:[{{role:'user',content:OLD,_ts:100}},{{role:'assistant',content:'stream-1 final answer',_ts:110}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId=meta.active_stream_id;
S.messages=[{{role:'user',content:OLD,_ts:100,_pending:true}},{{role:'assistant',content:'old partial',_live:true}}];
if(BRANCH==='inflight'){{
  INFLIGHT.s1={{streamId:EMPTY_SID?'':'stream-1',toolCalls:[{{name:'old_tool',tid:'t1'}}],messages:S.messages.slice()}};
}}
(async()=>{{
  const loading=loadSession('s1',{{force:true,keepStaleUntilLoaded:true}});
  await new Promise(r=>setImmediate(r));
  fireServerTurnStarted({{data:JSON.stringify({{stream_id:'stream-2',pending_started_at:200,recovered:RECOVERED}})}},'s1');
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    activeStreamId:S.activeStreamId,
    inflightHasLive:!!(INFLIGHT.s1&&Array.isArray(INFLIGHT.s1.messages)&&INFLIGHT.s1.messages.some(m=>m&&m._live)),
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["activeStreamId"] == "stream-2", out
    assert out["inflightHasLive"] is False, out
    contents = [r["content"] for r in out["rows"]]
    assert "old partial" not in contents, out["rows"]
    assert "stream-1 final answer" in contents, out["rows"]
    assert contents.count("NEW SERVER") == 1, out["rows"]


@pytest.mark.parametrize(
    "r_ts,u_ts",
    [(20, None), (None, 200), (1000, 1015)],
    ids=["u-missing-ts", "r-missing-ts", "clock-skew-15s"],
)
def test_append_optimistic_user_tail_dedups_missing_ts_and_clock_skew(r_ts, u_ts):
    """Missing timestamp on either side or <=60s client clock skew must not
    duplicate an already-persisted + answered _pending user prompt."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const base=[{{role:'user',content:'PREV',_ts:10}},{{role:'user',content:NEW,
  ...({json.dumps(r_ts)}!==null?{{_ts:{json.dumps(r_ts)}}}:{{}})}},{{role:'assistant',content:'replied',_ts:21}}];
const inf={{messages:[{{role:'user',content:'PREV',_ts:10}},{{role:'user',content:NEW,_pending:true,
  ...({json.dumps(u_ts)}!==null?{{_ts:{json.dumps(u_ts)}}}:{{}})}}]}};
const merged=_appendOptimisticUserTail(base,inf);
process.stdout.write(JSON.stringify({{rows:view(merged)}}));
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["PREV", _NEW_PROMPT, "replied"], out["rows"]


def test_append_optimistic_user_tail_dedups_two_consecutive_pending_rows():
    """Two consecutive _pending user rows both persisted and answered must not be duplicated."""
    script = (
        _prelude()
        + """
const base=[{role:'user',content:'PREV',_ts:10},{role:'user',content:'U1',_ts:20},
  {role:'assistant',content:'A1',_ts:21},{role:'user',content:'U2',_ts:30},{role:'assistant',content:'A2',_ts:31}];
const inf={messages:[{role:'user',content:'PREV',_ts:10},
  {role:'user',content:'U1',_ts:20,_pending:true},{role:'user',content:'U2',_ts:30,_pending:true}]};
const merged=_appendOptimisticUserTail(base,inf);
process.stdout.write(JSON.stringify({rows:view(merged)}));
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["PREV", "U1", "A1", "U2", "A2"], out["rows"]


def test_append_optimistic_user_tail_keeps_genuine_repeat_prompt_after_60s():
    """A genuine repeat prompt sent >60s after an answered identical prompt is kept."""
    script = (
        _prelude()
        + """
const base=[{role:'user',content:'continue',_ts:10},{role:'assistant',content:'old reply',_ts:11}];
const inf={messages:[{role:'user',content:'continue',_ts:200,_pending:true}]};
const merged=_appendOptimisticUserTail(base,inf);
process.stdout.write(JSON.stringify({rows:view(merged)}));
"""
    )
    out = _node(script)
    assert [r["content"] for r in out["rows"]] == ["continue", "old reply", "continue"], out["rows"]


def test_idle_branch_rejection_with_keep_stale_preserves_loaded_history():
    """Under keepStaleUntilLoaded:true, idle-branch rejection after a mid-await
    send keeps both already-loaded history rows and the new optimistic prompt."""
    script = (
        _prelude()
        + f"""
const NEW={json.dumps(_NEW_PROMPT)};
const msgInner={{innerHTML:'initial'}};
$=function(id){{return id==='msgInner'?msgInner:null;}};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
let failMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise((_,rej)=>{{failMsgs=()=>rej(new Error('network down'));}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));
S.messages=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}];
S.activeStreamId=null;
S.busy=false;
(async()=>{{
  const loading=loadSession('s1',{{force:true,keepStaleUntilLoaded:true}});
  await new Promise(r=>setImmediate(r));
  S.busy=true;
  S.activeStreamId='stream-2';
  S.session.active_stream_id='stream-2';
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],
    messages:[...S.messages,{{role:'user',content:NEW,_ts:200,_pending:true}}]}};
  failMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    innerHTML:msgInner.innerHTML,
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert "Failed to load messages" not in out["innerHTML"], out
    assert out["busy"] is True, out
    assert out["activeStreamId"] == "stream-2", out
    assert [r["content"] for r in out["rows"]] == ["history", "historical answer", _NEW_PROMPT], out["rows"]


@pytest.mark.parametrize("ending", ["start-rejected", "finished"])
def test_reload_survives_newer_turn_that_ends_before_messages_answer(ending):
    """When a newer turn starts during metadata wait and ends (start-rejected or
    finished) before messages=1 lands, loadSession must settle cleanly to idle
    without throwing or leaving _loadingSessionId stuck."""
    script = (
        _prelude()
        + f"""
const ENDING={json.dumps(ending)};
const HIST=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}];
const META={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
let deliverMeta=null, deliverMsgs=null;
let yoloCalls=0;
function _fetchYoloState(){{yoloCalls+=1;}}
function api(url){{
  if(url.includes('messages=0')) return new Promise(res=>{{deliverMeta=()=>res({{session:{{...META}}}});}});
  if(url.includes('messages=1')) return new Promise(res=>{{deliverMsgs=()=>res({{session:{{...META,messages:HIST.map(m=>({{...m}}))}}}});}});
  return Promise.resolve({{}});
}}
const tick=()=>new Promise(r=>setImmediate(r));
const settle=async()=>{{for(let i=0;i<6;i++) await tick();}};
(async()=>{{
  S.session={{...META}};S.busy=false;S.messages=HIST.map(m=>({{...m}}));
  let err=null;
  const loading=loadSession('s1',{{force:true}}).catch(e=>{{err=String(e&&e.message||e);}});
  await settle();
  S.messages.push({{role:'user',content:'NEW',_ts:200,_pending:true}});S.busy=true;
  S.session.pending_started_at=200;
  INFLIGHT.s1={{messages:[...S.messages],uploaded:[],toolCalls:[]}};S.activeStreamId=null;
  deliverMeta();await settle();
  if(ENDING==='finished'){{
    if(!INFLIGHT.s1) INFLIGHT.s1={{messages:[...S.messages],uploaded:[],toolCalls:[]}};
    INFLIGHT.s1.streamId='stream-2';S.session={{...META,message_count:4}};
  }}
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  deliverMsgs();await settle();
  await loading;
  process.stdout.write(JSON.stringify({{
    err,
    loading:_loadingSessionId||null,
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    rows:view(S.messages),
    yoloCalls,
  }}));
}})();
"""
    )
    out = _node(script)
    assert out["err"] is None, out
    assert out["loading"] is None, out
    assert out["busy"] is False, out
    assert out["activeStreamId"] is None, out
    assert [r["content"] for r in out["rows"]] == ["history", "historical answer"], out
    assert out["yoloCalls"] >= 1, out


@pytest.mark.parametrize("msgs_reject", [False, True], ids=["msgs-ok", "msgs-rejected"])
def test_attached_running_turn_ending_during_messages_wait_settles_to_idle(msgs_reject):
    """When a reload starts on an attached running stream and that turn completes
    during messages=1 (success or rejection), loadSession must settle cleanly to
    idle, clear _loadingSessionId, run renderMessages/_fetchYoloState, and strip
    leftover _live/_pending rows on rejection."""
    script = (
        _prelude()
        + f"""
const REJECT={json.dumps(msgs_reject)};
const HIST=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'done reply',_ts:11}}];
const META={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:'running prompt',tool_calls:[],last_usage:{{}},message_count:2}};
let deliverMsgs=null;
let renderCalls=0, yoloCalls=0;
renderMessages=()=>{{renderCalls+=1;}};
function _fetchYoloState(){{yoloCalls+=1;}}
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:{{...META}}}});
  if(url.includes('messages=1')) return new Promise((res,rej)=>{{
    deliverMsgs=()=>REJECT?rej(new Error('network down')):res({{session:{{...META,active_stream_id:null,messages:HIST.map(m=>({{...m}}))}}}});
  }});
  throw new Error('unexpected '+url);
}}
(async()=>{{
  S.session={{...META}};S.busy=true;S.activeStreamId='stream-1';
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[{{name:'t1',tid:'1'}}],
    messages:[{{role:'user',content:'running prompt',_ts:100,_pending:true}},{{role:'assistant',content:'partial',_live:true}}]}};
  let err=null;
  const loading=loadSession('s1',{{force:true}}).catch(e=>{{err=String(e&&e.message||e);}});
  await new Promise(r=>setImmediate(r));
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    err,
    loading:_loadingSessionId||null,
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    sessionActiveStreamId:S.session.active_stream_id||null,
    pendingMsg:S.session.pending_user_message||null,
    rows:view(S.messages),
    renderCalls,
    yoloCalls,
  }}));
}})();
"""
    )
    out = _node(script)
    assert out["err"] is None, out
    assert out["loading"] is None, out
    assert out["busy"] is False, out
    assert out["activeStreamId"] is None, out
    assert out["sessionActiveStreamId"] is None, out
    assert out["pendingMsg"] is None, out
    assert out["renderCalls"] >= 1, out
    assert out["yoloCalls"] >= 1, out
    if msgs_reject:
        assert out["rows"] == [], out
    else:
        assert [r["content"] for r in out["rows"]] == ["history", "done reply"], out


def test_ended_inflight_with_concurrent_new_live_stream_stays_busy_and_reattaches():
    """If the original INFLIGHT[sid] vanishes while a newer live stream-3 starts
    for the same session without INFLIGHT[sid], loadSession must stay busy on
    stream-3, reattach, and clear _loadingSessionId."""
    script = (
        _prelude()
        + """
const HIST=[{role:'user',content:'history',_ts:10},{role:'assistant',content:'reply',_ts:11}];
const META={session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:'OLD',tool_calls:[],last_usage:{},message_count:2};
let deliverMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:{...META}});
  if(url.includes('messages=1')) return new Promise(res=>{
    deliverMsgs=()=>res({session:{...META,active_stream_id:'stream-3',pending_started_at:300,
      pending_user_message:'STREAM3',messages:HIST.map(m=>({...m}))}});
  });
  throw new Error('unexpected '+url);
}
(async()=>{
  S.session={...META};S.busy=true;S.activeStreamId='stream-1';
  INFLIGHT.s1={streamId:'stream-1',toolCalls:[],messages:[{role:'user',content:'OLD',_ts:100,_pending:true}]};
  let err=null;
  const loading=loadSession('s1',{force:true}).catch(e=>{err=String(e&&e.message||e);});
  await new Promise(r=>setImmediate(r));
  delete INFLIGHT.s1;
  S.busy=true;
  S.activeStreamId='stream-3';
  S.session.active_stream_id='stream-3';
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({
    err,
    loading:_loadingSessionId||null,
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    attachCalls,
    rows:view(S.messages),
  }));
})();
"""
    )
    out = _node(script)
    assert out["err"] is None, out
    assert out["loading"] is None, out
    assert out["busy"] is True, out
    assert out["activeStreamId"] == "stream-3", out
    assert [r["content"] for r in out["rows"]] == ["history", "reply", "STREAM3"], out
    assert any(
        c["streamId"] == "stream-3" and c["reconnecting"] is True for c in out["attachCalls"]
    ), out["attachCalls"]


@pytest.mark.parametrize("msgs_reject", [False, True], ids=["msgs-ok", "msgs-rejected"])
def test_ended_inflight_preserves_synced_session_tool_calls(msgs_reject):
    """When INFLIGHT[sid] vanishes before messages=1 finishes, a successful fetch
    must preserve fallback S.toolCalls populated by _syncToolCallsForLoadedMessages
    while a failed fetch clears S.toolCalls."""
    script = (
        _prelude()
        + f"""
const REJECT={json.dumps(msgs_reject)};
const TC=[{{name:'bash',tid:'tc-1',summary:'echo hi'}}];
const HIST=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'done',_ts:11}}];
const META={{session_id:'s1',active_stream_id:'stream-1',tool_calls:[],last_usage:{{}},message_count:2}};
let deliverMsgs=null, toolCallsAtRender=null;
_syncToolCallsForLoadedMessages=(msgs,sessionToolCalls)=>{{
  if(!S.busy&&!S.activeStreamId) S.toolCalls=Array.isArray(sessionToolCalls)?sessionToolCalls.slice():[];
}};
renderMessages=()=>{{toolCallsAtRender=Array.isArray(S.toolCalls)?S.toolCalls.slice():null;}};
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:{{...META}}}});
  if(url.includes('messages=1')) return new Promise((res,rej)=>{{
    deliverMsgs=()=>REJECT?rej(new Error('network down')):res({{session:{{...META,active_stream_id:null,tool_calls:TC,messages:HIST.map(m=>({{...m}}))}}}});
  }});
  throw new Error('unexpected '+url);
}}
(async()=>{{
  S.session={{...META}};S.busy=true;S.activeStreamId='stream-1';S.toolCalls=[];
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:'old',_ts:100,_pending:true}}]}};
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{toolCallsAtRender,finalToolCalls:S.toolCalls}}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    if msgs_reject:
        assert out["toolCallsAtRender"] == [], out
        assert out["finalToolCalls"] == [], out
    else:
        expected = [{"name": "bash", "tid": "tc-1", "summary": "echo hi"}]
        assert out["toolCallsAtRender"] == expected, out
        assert out["finalToolCalls"] == expected, out


@pytest.mark.parametrize("entry", ["server_turn_started", "hidden_tab_attach"])
def test_real_attach_live_stream_recovered_excludes_old_partial_answer(entry):
    """With recovered:true and keepStaleUntilLoaded:true, both server_turn_started
    and _attachServerInitiatedStream must prepare a clean INFLIGHT[sid] before
    calling the real attachLiveStream so the next SSE token never appends to an
    old _live answer or forwards stale pending_attachments from stream-1."""
    script = (
        _prelude()
        + _real_attach_live_stream_harness()
        + (_server_turn_started_fn() if entry == "server_turn_started" else _attach_server_initiated_stream_fn())
        + f"""
const ENTRY={json.dumps(entry)};
S.session={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,pending_attachments:['old.png']}};
S.messages=[
  {{role:'user',content:'old prompt',_ts:100,_pending:true}},
  {{role:'assistant',content:'old partial',_live:true}},
];
INFLIGHT.s1={{streamId:'stream-1',messages:S.messages.slice(),uploaded:['old.png'],
  toolCalls:[{{name:'old_tool',tid:'t1'}}],lastAssistantText:'old partial'}};
S.busy=false;
S.activeStreamId=null;
let attachResult=true;
if(ENTRY==='server_turn_started'){{
  fireServerTurnStarted({{data:JSON.stringify({{stream_id:'stream-2',pending_started_at:200,recovered:true}})}},'s1');
}}else{{
  attachResult=_attachServerInitiatedStream('s1','stream-2',true);
}}
const es=createdSources[createdSources.length-1];
if(!es) throw new Error('expected real attachLiveStream to open EventSource');
es.emit('token',{{text:'fresh reply'}});
process.stdout.write(JSON.stringify({{
  attachResult,
  url:es.url,
  lastAssistantText:INFLIGHT.s1&&INFLIGHT.s1.lastAssistantText||'',
  serverTurnStarted:!!(INFLIGHT.s1&&INFLIGHT.s1._serverTurnStarted),
  uploaded:INFLIGHT.s1&&INFLIGHT.s1.uploaded||[],
  messages:view((INFLIGHT.s1&&INFLIGHT.s1.messages)||[]),
}}));
"""
    )
    out = _node(script)
    assert out["attachResult"] is True, out
    assert "stream_id=stream-2" in out["url"], out
    assert out["serverTurnStarted"] is True, out
    assert out["uploaded"] == [], out
    assert "fresh reply" in out["lastAssistantText"], out
    assert "old partial" not in out["lastAssistantText"], out
    assert all(m["content"] != "old partial" for m in out["messages"]), out


def test_attach_server_initiated_stream_rollback_clears_created_inflight():
    """When _attachServerInitiatedStream fails before handoff, it must remove
    the newly created _serverTurnStarted INFLIGHT[sid] entry."""
    script = (
        _prelude()
        + _attach_server_initiated_stream_fn()
        + """
S.session={session_id:'s1',active_stream_id:'stream-1',pending_attachments:['old.png']};
S.messages=[{role:'user',content:'history',_ts:10}];
INFLIGHT.s1={streamId:'stream-1',messages:S.messages.slice(),toolCalls:[]};
S.busy=false;
S.activeStreamId=null;
function attachLiveStream(){throw new Error('boom');}
const ok=_attachServerInitiatedStream('s1','stream-2',true);
process.stdout.write(JSON.stringify({
  ok,
  busy:S.busy,
  activeStreamId:S.activeStreamId,
  sessionActiveStreamId:S.session.active_stream_id,
  hasInflight:Object.prototype.hasOwnProperty.call(INFLIGHT,'s1'),
}));
"""
    )
    out = _node(script)
    assert out["ok"] is False, out
    assert out["busy"] is False, out
    assert out["activeStreamId"] is None, out
    assert out["sessionActiveStreamId"] is None, out
    assert out["hasInflight"] is False, out


def test_server_turn_started_rollback_clears_created_inflight_and_preserves_local_prestart():
    """When attachLiveStream throws synchronously inside server_turn_started, a
    newly created _serverTurnStarted INFLIGHT[sid] must be removed so a subsequent
    loadSession reattaches, while a pre-existing local pre-start entry is kept."""
    script = (
        _prelude()
        + _server_turn_started_fn()
        + """
S.session={session_id:'s1',active_stream_id:'stream-1',pending_attachments:['old.png']};
S.messages=[{role:'user',content:'history',_ts:10}];
INFLIGHT.s1={streamId:'stream-1',messages:S.messages.slice(),toolCalls:[]};
S.busy=false;S.activeStreamId=null;
let shouldThrow=true;
function attachLiveStream(sid,streamId,uploaded,opts){
  if(shouldThrow) throw new Error('boom');
  attachCalls.push({sid,streamId,reconnecting:!!(opts&&opts.reconnecting)});
}
fireServerTurnStarted({data:JSON.stringify({stream_id:'stream-2',pending_started_at:200,recovered:true})},'s1');
const afterThrowHasInflight=Object.prototype.hasOwnProperty.call(INFLIGHT,'s1');
shouldThrow=false;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:{session_id:'s1',active_stream_id:'stream-2',tool_calls:[],last_usage:{},message_count:1}});
  return Promise.resolve({session:{session_id:'s1',active_stream_id:'stream-2',tool_calls:[],last_usage:{},message_count:1,messages:[{role:'user',content:'history',_ts:10}]}});
}
(async()=>{
  await loadSession('s1',{force:true});
  const reattachCalls=attachCalls.slice();
  // Local pre-start entry must survive a synchronous attachLiveStream throw.
  shouldThrow=true;
  const local={messages:[{role:'user',content:'NEW',_ts:200,_pending:true}],toolCalls:[]};
  INFLIGHT.s1=local;
  S.busy=true;S.activeStreamId=null;S.session.active_stream_id=null;
  fireServerTurnStarted({data:JSON.stringify({stream_id:'stream-3',pending_started_at:300})},'s1');
  process.stdout.write(JSON.stringify({
    afterThrowHasInflight,
    reattachCalls,
    keptLocal:INFLIGHT.s1===local,
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["afterThrowHasInflight"] is False, out
    assert out["reattachCalls"] == [{"sid": "s1", "streamId": "stream-2", "reconnecting": True}], out
    assert out["keptLocal"] is True, out


def test_server_turn_started_with_live_token_still_merges_server_pending_prompt():
    """_inflightHasLiveOrPendingPrompt must ignore _serverTurnStarted entries so a
    live token arriving during messages=1 does not suppress NEW SERVER."""
    script = (
        _prelude()
        + _realistic_attach_stub()
        + _server_turn_started_fn()
        + """
const meta={session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:'OLD',tool_calls:[],last_usage:{},message_count:2};
const msgsSession={session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'NEW SERVER',tool_calls:[],last_usage:{},message_count:2,
  messages:[{role:'user',content:'history',_ts:10},{role:'assistant',content:'historical answer',_ts:11}]};
let deliverMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:JSON.parse(JSON.stringify(meta))});
  if(url.includes('messages=1')) return new Promise(r=>{deliverMsgs=()=>r({session:JSON.parse(JSON.stringify(msgsSession))});});
  throw new Error('unexpected '+url);
}
S.session=JSON.parse(JSON.stringify(meta));
S.activeStreamId='stream-1';
INFLIGHT.s1={streamId:'stream-1',toolCalls:[],messages:[{role:'user',content:'OLD',_ts:100,_pending:true}]};
(async()=>{
  const loading=loadSession('s1',{force:true});
  await new Promise(r=>setImmediate(r));
  fireServerTurnStarted({data:JSON.stringify({stream_id:'stream-2',pending_started_at:200})},'s1');
  INFLIGHT.s1.messages.push({role:'assistant',content:'first token',_live:true});
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({
    serverTurnStarted:!!INFLIGHT.s1._serverTurnStarted,
    rows:view(S.messages),
  }));
})();
"""
    )
    out = _node(script)
    assert out["serverTurnStarted"] is True, out
    contents = [r["content"] for r in out["rows"]]
    assert contents.count("NEW SERVER") == 1, out["rows"]
    assert "first token" in contents, out["rows"]


@pytest.mark.parametrize("branch", ["inflight", "idle"])
def test_pre_start_send_sets_busy_before_render_messages(branch):
    """Both in-flight (_bp) and idle (_idleRec.preStart) branches must assert
    S.busy=true before renderMessages() paints."""
    script = (
        _prelude()
        + f"""
const BRANCH={json.dumps(branch)};
const meta={{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:2}};
const msgsSession={{...meta,messages:[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'reply',_ts:11}}]}};
let deliverMeta=null, deliverMsgs=null, busyAtRender=null;
renderMessages=()=>{{busyAtRender=S.busy;}};
function api(url){{
  if(url.includes('messages=0')) return new Promise(r=>{{deliverMeta=()=>r({{session:JSON.parse(JSON.stringify(meta))}});}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));S.busy=false;S.activeStreamId=null;
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  if(BRANCH==='inflight'){{
    S.busy=true;S.activeStreamId=null;
    INFLIGHT.s1={{toolCalls:[],messages:[{{role:'user',content:'NEW',_ts:200,_pending:true}}]}};
    deliverMeta();await new Promise(r=>setImmediate(r));deliverMsgs();
  }}else{{
    deliverMeta();await new Promise(r=>setImmediate(r));
    S.busy=true;S.activeStreamId=null;
    INFLIGHT.s1={{toolCalls:[],messages:[{{role:'user',content:'NEW',_ts:200,_pending:true}}]}};
    deliverMsgs();
  }}
  await loading;
  process.stdout.write(JSON.stringify({{busyAtRender,finalBusy:S.busy,rows:view(S.messages)}}));
}})();
"""
    )
    out = _node(script)
    assert out["busyAtRender"] is True, out
    assert out["finalBusy"] is True, out
    assert [r["content"] for r in out["rows"]] == ["history", "reply", "NEW"], out


def test_ensure_messages_loaded_same_stream_guard_and_null_clear():
    """_ensureMessagesLoaded must ignore pending fields from a different stream
    and clear stale pending_user_message when the same stream explicitly sends null."""
    script = (
        _prelude()
        + """
let resp=null;
function api(){return Promise.resolve({session:resp});}
(async()=>{
  // Cross-stream: must NOT adopt OLD or create _msgsPendingSnapshot.
  S.session={session_id:'s1',active_stream_id:'stream-2',pending_user_message:'NEW',pending_started_at:200};
  resp={session_id:'s1',active_stream_id:'stream-1',pending_user_message:'OLD',pending_started_at:100,messages:[]};
  await _ensureMessagesLoaded('s1',{force:true,loadGeneration:_loadSessionGeneration});
  const cross={
    pendingMsg:S.session.pending_user_message||null,
    hasSnapshot:Object.prototype.hasOwnProperty.call(S.session,'_msgsPendingSnapshot'),
  };
  // Same-stream explicit null: must clear stale pending_user_message.
  S.session={session_id:'s1',active_stream_id:'stream-1',pending_user_message:'OLD',pending_started_at:100};
  resp={session_id:'s1',active_stream_id:'stream-1',pending_user_message:null,pending_started_at:null,messages:[]};
  await _ensureMessagesLoaded('s1',{force:true,loadGeneration:_loadSessionGeneration});
  const same={
    pendingMsg:S.session.pending_user_message||null,
    pendingStarted:S.session.pending_started_at||null,
    hasSnapshot:Object.prototype.hasOwnProperty.call(S.session,'_msgsPendingSnapshot'),
  };
  process.stdout.write(JSON.stringify({cross,same}));
})();
"""
    )
    out = _node(script)
    assert out["cross"] == {"pendingMsg": "NEW", "hasSnapshot": False}, out
    assert out["same"] == {"pendingMsg": None, "pendingStarted": None, "hasSnapshot": True}, out


@pytest.mark.parametrize("branch", ["inflight", "idle"])
def test_non_superseded_load_clears_msgs_pending_snapshot(branch):
    """Non-superseded loads in both in-flight and idle branches must delete
    S.session._msgsPendingSnapshot before returning."""
    script = (
        _prelude()
        + f"""
const BRANCH={json.dumps(branch)};
const meta={{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,
  pending_user_message:'PROMPT',tool_calls:[],last_usage:{{}},message_count:1}};
const msgsSession={{...meta,messages:[{{role:'user',content:'history',_ts:10}}]}};
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return Promise.resolve({{session:JSON.parse(JSON.stringify(msgsSession))}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));S.activeStreamId='stream-1';S.busy=true;
if(BRANCH==='inflight'){{
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:'PROMPT',_ts:100,_pending:true}}]}};
}}
(async()=>{{
  await loadSession('s1',{{force:true}});
  process.stdout.write(JSON.stringify({{
    hasSnapshot:Object.prototype.hasOwnProperty.call(S.session,'_msgsPendingSnapshot'),
  }}));
}})();
"""
    )
    out = _node(script)
    assert out["hasSnapshot"] is False, out


@pytest.mark.parametrize("branch", ["inflight", "idle"])
def test_pending_prompt_suppression_when_server_wording_differs(branch):
    """When an optimistic _pending user prompt for stream-2 is present in INFLIGHT,
    both branches must suppress merging a differently worded server pending_user_message."""
    script = (
        _prelude()
        + f"""
const BRANCH={json.dumps(branch)};
const meta=BRANCH==='idle'
  ? {{session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{{}},message_count:1}}
  : {{session_id:'s1',active_stream_id:'stream-1',pending_started_at:100,pending_user_message:'OLD',tool_calls:[],last_usage:{{}},message_count:1}};
const msgsSession={{session_id:'s1',active_stream_id:'stream-2',pending_started_at:200,
  pending_user_message:'SERVER WORDING',tool_calls:[],last_usage:{{}},message_count:1,
  messages:[{{role:'user',content:'history',_ts:10}}]}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:JSON.parse(JSON.stringify(meta))}});
  if(url.includes('messages=1')) return new Promise(r=>{{deliverMsgs=()=>r({{session:JSON.parse(JSON.stringify(msgsSession))}});}});
  throw new Error('unexpected '+url);
}}
S.session=JSON.parse(JSON.stringify(meta));S.activeStreamId=meta.active_stream_id;S.busy=BRANCH==='inflight';
if(BRANCH==='inflight'){{
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[{{role:'user',content:'OLD',_ts:100,_pending:true}}]}};
}}
(async()=>{{
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  S.busy=true;S.activeStreamId='stream-2';S.session.active_stream_id='stream-2';
  S.session.pending_user_message='SERVER WORDING';S.session.pending_started_at=200;
  INFLIGHT.s1={{streamId:'stream-2',toolCalls:[],messages:[{{role:'user',content:'OPTIMISTIC WORDING',_ts:200,_pending:true}}]}};
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{rows:view(S.messages)}}));
}})();
"""
    )
    out = _node(script)
    contents = [r["content"] for r in out["rows"]]
    assert "OPTIMISTIC WORDING" in contents, out["rows"]
    assert "SERVER WORDING" not in contents, out["rows"]


def test_reconcile_idle_load_failure_reattaches_when_live_stream_absent():
    """When idle-branch messages=1 rejects after a newer stream-2 starts and
    LIVE_STREAMS has no open entry for stream-2, _reconcileIdleLoadFailure must
    call attachLiveStream(sid, 'stream-2', ..., {reconnecting: true})."""
    script = (
        _prelude()
        + """
const meta={session_id:'s1',active_stream_id:null,tool_calls:[],last_usage:{},message_count:1};
let failMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:{...meta}});
  if(url.includes('messages=1')) return new Promise((_,rej)=>{failMsgs=()=>rej(new Error('network down'));});
  throw new Error('unexpected '+url);
}
S.session={...meta};S.activeStreamId=null;S.busy=false;
(async()=>{
  const loading=loadSession('s1',{force:true});
  await new Promise(r=>setImmediate(r));
  S.busy=true;S.activeStreamId='stream-2';S.session.active_stream_id='stream-2';
  S.session.pending_user_message='NEW';
  S.session.pending_attachments=['new.png'];
  INFLIGHT.s1={streamId:'stream-2',toolCalls:[],messages:[{role:'user',content:'NEW',_ts:200,_pending:true}]};
  failMsgs();
  await loading;
  process.stdout.write(JSON.stringify({attachCalls}));
})();
"""
    )
    out = _node(script)
    assert out["attachCalls"] == [
        {"sid": "s1", "streamId": "stream-2", "uploaded": ["new.png"], "reconnecting": True}
    ], out["attachCalls"]


@pytest.mark.parametrize("msgs_outcome", ["rejected", "stale-success"])
def test_done_arriving_during_messages_wait_is_not_hidden_by_reject_or_stale_success(msgs_outcome):
    """If done renders the completed prompt/answer, replaces S.session, and deletes
    INFLIGHT[sid] while messages=1 is pending, neither a failed fetch nor a stale
    pre-done response may hide the completed turn or wipe its toolCalls."""
    script = (
        _prelude()
        + f"""
const OUTCOME={json.dumps(msgs_outcome)};
const HIST=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}];
const DONE_MSGS=[...HIST,{{role:'user',content:'NEW',_ts:200}},{{role:'assistant',content:'FINAL ANSWER',_ts:205}}];
const META={{session_id:'s1',active_stream_id:'stream-1',tool_calls:[],last_usage:{{}},message_count:2,transcript_generation:0}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:{{...META}}}});
  if(url.includes('messages=1')) return new Promise((res,rej)=>{{
    deliverMsgs=()=>OUTCOME==='rejected'
      ? rej(new Error('network down'))
      : res({{session:{{...META,active_stream_id:null,message_count:2,transcript_generation:0,messages:HIST.map(m=>({{...m}}))}}}});
  }});
  throw new Error('unexpected '+url);
}}
(async()=>{{
  S.session={{...META}};S.busy=true;S.activeStreamId='stream-1';S.messages=HIST.map(m=>({{...m}}));
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[...HIST,{{role:'user',content:'NEW',_ts:200,_pending:true}},{{role:'assistant',content:'partial',_live:true}}]}};
  let err=null;
  const loading=loadSession('s1',{{force:true}}).catch(e=>{{err=String(e&&e.message||e);}});
  await new Promise(r=>setImmediate(r));
  // Simulate done arriving mid-fetch.
  S.session={{...META,active_stream_id:null,message_count:4,transcript_generation:0}};
  S.messages=DONE_MSGS.map(m=>({{...m}}));
  S.toolCalls=[{{name:'bash',tid:'tc-done'}}];
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{
    err,
    loading:_loadingSessionId||null,
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    messageCount:S.session.message_count,
    toolCalls:S.toolCalls,
    rows:view(S.messages),
  }}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    assert out["err"] is None, out
    assert out["loading"] is None, out
    assert out["busy"] is False, out
    assert out["activeStreamId"] is None, out
    assert out["messageCount"] == 4, out
    assert out["toolCalls"] == [{"name": "bash", "tid": "tc-done"}], out
    assert [r["content"] for r in out["rows"]] == ["history", "historical answer", "NEW", "FINAL ANSWER"], out


@pytest.mark.parametrize("case", ["fresh-count", "higher-gen"])
def test_fresh_messages_response_after_done_is_still_adopted(case):
    """A messages=1 response at least as fresh as the done-settled session (equal
    or higher message_count, or higher transcript_generation) must still be adopted."""
    script = (
        _prelude()
        + f"""
const CASE={json.dumps(case)};
const HIST=[{{role:'user',content:'history',_ts:10}},{{role:'assistant',content:'historical answer',_ts:11}}];
const FRESH_MSGS=CASE==='higher-gen'
  ? [{{role:'user',content:'rewritten',_ts:300}}]
  : [...HIST,{{role:'user',content:'NEW',_ts:200}},{{role:'assistant',content:'SERVER FINAL',_ts:206}}];
const META={{session_id:'s1',active_stream_id:'stream-1',tool_calls:[],last_usage:{{}},message_count:2,transcript_generation:0}};
let deliverMsgs=null;
function api(url){{
  if(url.includes('messages=0')) return Promise.resolve({{session:{{...META}}}});
  if(url.includes('messages=1')) return new Promise(res=>{{
    deliverMsgs=()=>res({{session:{{
      ...META,
      active_stream_id:null,
      message_count:CASE==='higher-gen'?1:4,
      transcript_generation:CASE==='higher-gen'?1:0,
      messages:FRESH_MSGS.map(m=>({{...m}})),
    }}}});
  }});
  throw new Error('unexpected '+url);
}}
(async()=>{{
  S.session={{...META}};S.busy=true;S.activeStreamId='stream-1';S.messages=HIST.map(m=>({{...m}}));
  INFLIGHT.s1={{streamId:'stream-1',toolCalls:[],messages:[...HIST,{{role:'user',content:'NEW',_ts:200,_pending:true}}]}};
  const loading=loadSession('s1',{{force:true}});
  await new Promise(r=>setImmediate(r));
  S.session={{...META,active_stream_id:null,message_count:4,transcript_generation:0}};
  S.messages=[...HIST,{{role:'user',content:'NEW',_ts:200}},{{role:'assistant',content:'OLD FINAL',_ts:205}}];
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  deliverMsgs();
  await loading;
  process.stdout.write(JSON.stringify({{rows:view(S.messages)}}));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    )
    out = _node(script)
    if case == "higher-gen":
        assert [r["content"] for r in out["rows"]] == ["rewritten"], out
    else:
        assert [r["content"] for r in out["rows"]] == ["history", "historical answer", "NEW", "SERVER FINAL"], out


def test_failed_messages_after_start_rejected_falls_back_to_non_live_history():
    """If messages=1 rejects after a rejected start (no done) while S.messages is
    empty, _reconcileEndedInflightAfterMsgs falls back to non-live/non-pending rows
    from snap.inflightMessages."""
    script = (
        _prelude()
        + """
const HIST=[{role:'user',content:'history',_ts:10},{role:'assistant',content:'historical answer',_ts:11}];
const META={session_id:'s1',active_stream_id:'stream-1',tool_calls:[],last_usage:{},message_count:2};
let failMsgs=null;
function api(url){
  if(url.includes('messages=0')) return Promise.resolve({session:{...META}});
  if(url.includes('messages=1')) return new Promise((_,rej)=>{failMsgs=()=>rej(new Error('network down'));});
  throw new Error('unexpected '+url);
}
(async()=>{
  S.session={...META};S.busy=true;S.activeStreamId='stream-1';S.messages=[];
  INFLIGHT.s1={streamId:'stream-1',toolCalls:[{name:'t',tid:'1'}],
    messages:[...HIST,{role:'user',content:'REJECTED',_ts:200,_pending:true},{role:'assistant',content:'ghost',_live:true}]};
  const loading=loadSession('s1',{force:true});
  await new Promise(r=>setImmediate(r));
  delete INFLIGHT.s1;S.activeStreamId=null;S.busy=false;
  failMsgs();
  await loading;
  process.stdout.write(JSON.stringify({
    busy:S.busy,
    activeStreamId:S.activeStreamId,
    toolCalls:S.toolCalls,
    rows:view(S.messages),
  }));
})().catch(e=>{console.error(String(e&&e.stack||e));process.exit(1);});
"""
    )
    out = _node(script)
    assert out["busy"] is False, out
    assert out["activeStreamId"] is None, out
    assert out["toolCalls"] == [], out
    assert [r["content"] for r in out["rows"]] == ["history", "historical answer"], out
