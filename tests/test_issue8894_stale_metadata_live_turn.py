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
    """CONFIRMED #2: server_turn_started advances S.activeStreamId to stream-2 while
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
    """CONFIRMED #3: meta named stream-1 (no INFLIGHT -> idle branch), then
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
    """CONFIRMED #4: when INFLIGHT ends with [PREV (non-pending), NEW (_pending)] and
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
    """MINOR: if INFLIGHT[sid] advances to stream-2 while S.activeStreamId is still null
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
    idx = msg_js.index("addEventListener('server_turn_started',")
    end = msg_js.index("es.onerror =", idx)
    chunk = msg_js[idx:end]
    # Extract the callback body between `async (e) => {` or `(e) => {` and `});`
    cb_start = chunk.index("{")
    cb_end = chunk.rindex("});")
    return "function fireServerTurnStarted(e,sid)" + chunk[cb_start : cb_end + 1]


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
    """REPRO_1 / REPRO_11: real server_turn_started clears stale stream-1 INFLIGHT
    before attachLiveStream, marks _serverTurnStarted, drops OLD/old partial/old_tool,
    merges NEW SERVER once, and avoids duplicate reconnect attachLiveStream calls."""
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
    """REPRO_2: real server_turn_started creates INFLIGHT[sid] via attachLiveStream in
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
    """REPRO_3 / REPRO_4: under keepStaleUntilLoaded, attachLiveStream copies S.messages
    ending in non-pending PREV; when messages=1 returns [PREV, 'server replied'],
    PREV must NOT be duplicated after the reply."""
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
    """REPRO_5 / REPRO_6 / REPRO_13 / REPRO_10: when messages=1 returns stream-2 with
    null/empty/omitted pending fields, stale stream-1 pending_user_message,
    pending_started_at, pending_attachments, and pending_user_source must be cleared."""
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
    """REPRO_7 / REPRO_15: when idle-branch messages=1 rejects after a post-start or
    pre-start send began mid-await, loadSession must NOT overwrite #msgInner with an
    error message and must keep S.busy=true and JUST SENT visible."""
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
    """REPRO_8: when messages=1 already contains the just-sent prompt AND its reply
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
    """CONFIRMED-1 / 1f: under keepStaleUntilLoaded:true, S.messages still holds
    stream-1's _live partial row. When server_turn_started attaches stream-2, it must
    strip copied _live/_pending rows so stream-1's finalized answer is NOT erased."""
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
    """CONFIRMED-2: missing timestamp on either side or <=60s client clock skew
    must not duplicate an already-persisted + answered _pending user prompt."""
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
    """CONFIRMED-2 (6c): two consecutive _pending user rows both persisted and answered
    must not be duplicated."""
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
    """MINOR H: under keepStaleUntilLoaded:true, idle-branch rejection after a mid-await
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
