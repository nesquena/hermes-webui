"""Regression tests for preserving live streams across session switches."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
UI_JS = (REPO_ROOT / "static" / "ui.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _function_body(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    assert start != -1, f"{name}() not found"
    brace = src.find("){", start)
    assert brace != -1, f"{name}() body not found"
    brace += 1
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"{name}() body did not close"
    return src[brace + 1 : i - 1]


def _function_decl(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    assert start != -1, f"{name}() not found"
    brace = src.find("){", start)
    assert brace != -1, f"{name}() body not found"
    brace += 1
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"{name}() body did not close"
    return src[start:i]


# ── Behavioural harnesses: real send() / real loadSession() in a Node VM ────
#
# The tests below must observe the ROW STATE the user sees (S.messages), not a
# source string: a test that would still pass after the fix is reverted is
# testing nothing (docs/GUIDELINES.md rule 6). Both harnesses extract the
# shipped function verbatim and run it against stubbed browser seams (DOM,
# fetch, localStorage); the function under test itself is unmodified.


def _js_function(src: str, name: str) -> str:
    """Extract a top-level JS function (async or plain) verbatim."""
    plain = src.find(f"function {name}(")
    async_at = src.find(f"async function {name}(")
    candidates = [p for p in (plain, async_at) if p != -1]
    assert candidates, f"{name}() not found"
    start = min(candidates)
    brace = src.index("{", start)
    depth = 0
    for i in range(brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start : i + 1]
    raise AssertionError(f"{name}() did not close")


def _js_function_optional(src: str, name: str) -> str:
    try:
        return _js_function(src, name)
    except (AssertionError, ValueError):
        return ""


def _js_const(src: str, name: str) -> str:
    marker = f"const {name}="
    if marker not in src:
        return ""
    start = src.index(marker)
    return src[start : src.index(";", start) + 1]


def _node_env() -> dict:
    """Strip Hermes's injected NODE_CHANNEL_FD before spawning node.

    An inherited channel fd makes the child abort (SIGABRT) while tearing down
    its IPC channel after the harness has already printed its results.
    """
    env = dict(os.environ)
    env.pop("NODE_CHANNEL_FD", None)
    env.pop("HERMES_WEBUI_TEST_STATE_DIR", None)
    return env


def _run_node_stdin(script: str) -> subprocess.CompletedProcess:
    """Feed a (possibly large) harness over stdin, not argv.

    The preludes embed real slices of static/*.js; a single argv string is
    capped (MAX_ARG_STRLEN), so the script always goes over stdin.
    """
    assert NODE, "node not on PATH"
    return subprocess.run(
        [NODE, "-"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
        env=_node_env(),
        cwd=REPO_ROOT,
        timeout=120,
    )


_SEND_VM_HARNESS = r"""
const vm = require('vm');
const SEND_SRC = __SEND_SRC__;
const HELPERS = __HELPERS__;
const START_RESPONSE = __START_RESPONSE__;
const THROW_LOCAL_STORAGE = __THROW_LOCAL_STORAGE__;
const SWITCH_SESSION_BEFORE_START_RESPONSE = __SWITCH_SESSION_BEFORE_START_RESPONSE__;
const WARNS = [];

const el = () => ({ value:'', style:{}, dataset:{}, classList:{add(){},remove(){},toggle(){},contains(){return false;}},
  appendChild(){}, addEventListener(){}, setAttribute(){}, removeAttribute(){}, focus(){}, click(){},
  querySelector(){return null;}, querySelectorAll(){return [];}, children:[], textContent:'', innerHTML:'' });

const target = {
  console: { log:(...a)=>console.log(...a), warn:(...a)=>WARNS.push(a.join(' ')), error:(...a)=>console.error(...a) },
  setTimeout:()=>0, clearTimeout:()=>{}, setInterval:()=>0, clearInterval:()=>{},
  document:{ querySelector(){return null;}, querySelectorAll(){return [];}, getElementById(){return null;},
             createElement(){return el();}, addEventListener(){}, body:el(), documentElement:el() },
  localStorage:{ getItem(){return null;}, setItem(){ if(THROW_LOCAL_STORAGE) throw new Error('quota'); }, removeItem(){} },
  history:{ replaceState(){}, pushState(){} },
  location:{ pathname:'/', search:'', href:'http://x/' },
  navigator:{ clipboard:{ writeText:async()=>{} } },
  S:{ session:{ session_id:'sid-1', model:'m', model_provider:'p', workspace:null, profile:null, title:'Chat' },
      activeProfile:'default', busy:false, messages:[], pendingFiles:[], _pendingSessionToolsets:null },
  INFLIGHT:{}, LIVE_STREAMS:{},
  _sendInProgress:false, _sendInProgressSid:null,
  _drainingGoalContinuationId:'', _pendingMoaConfig:null, _pendingSelections:[], _pendingPickMatch:null,
  api: async (url) => {
    if (url === '/api/chat/start') {
      ORIGINAL_SESSION_PRE_RESPONSE_STAMP = ORIGINAL_SESSION.pending_started_at;
      if (SWITCH_SESSION_BEFORE_START_RESPONSE) {
        target.S.session = {session_id:SWITCH_SESSION_BEFORE_START_RESPONSE, model:'other', model_provider:'p', workspace:null, profile:null, title:'Other chat'};
      }
      return JSON.parse(JSON.stringify(START_RESPONSE));
    }
    return {};
  },
  uploadPendingFiles: async () => [],
  queueSessionMessage(){}, shiftQueuedSessionMessage: () => null,
  updateQueueBadge(){}, renderTray(){}, autoResize(){}, renderMessages(){}, setBusy(){},
  showToast(){}, hideApprovalCard(){}, hideClarifyCard(){}, removeThinking(){}, setStatus(){},
  setComposerStatus(){}, stopApprovalPolling(){}, stopClarifyPolling(){}, syncModelChip(){},
  clearInflightState(){}, clearOptimisticSessionStreaming(){}, renderSessionList(){},
  _saveComposerDraftNow(){},
  _chatPayloadModelState: () => ({ model:'m', model_provider:'p' }),
  _isSessionCurrentPane: (sid) => !!(target.S.session && target.S.session.session_id === sid),
  _composerTextWithPendingSelections: () => target.__msg.value,
  _clearComposerAfterQueuedSelectionSend(){}, _clearComposerDraft(){},
  attachLiveStream(){}, _flushSelectionBlocksToComposer(){},
  __msg: el(),
};
for (const k of ['Array','String','Object','Number','Boolean','JSON','Math','Date','Promise','RegExp',
                 'TypeError','Error','RangeError','Map','Set','WeakMap','Symbol','parseInt','parseFloat',
                 'isNaN','isFinite','encodeURIComponent','decodeURIComponent','structuredClone',
                 'TextEncoder','TextDecoder','Intl','BigInt','queueMicrotask','setImmediate','clearImmediate']) {
  if (k in globalThis) target[k] = globalThis[k];
}
target.$ = (id) => (id === 'msg' ? target.__msg : el());
const ORIGINAL_SESSION = target.S.session;
let ORIGINAL_SESSION_PRE_RESPONSE_STAMP;
target.window = target; target.globalThis = target;

const ctx = new Proxy(target, {
  has: (t, k) => k in t,
  get: (t, k) => (k in t ? t[k] : (t[k] = () => {})),
});
vm.createContext(ctx);
vm.runInContext(HELPERS, ctx);
vm.runInContext(SEND_SRC, ctx);

(async () => {
  target.__msg.value = 'hello there';
  try { await target.send(); } catch (e) { console.log('SEND_ERR=' + JSON.stringify(String(e && e.message || e))); }
  const users = target.S.messages.filter(m => m && m.role === 'user')
    .map(m => ({ content: m.content, _ts: m._ts === undefined ? null : m._ts }));
  console.log('USERS=' + JSON.stringify(users));
  console.log('SESSION_STAMP=' + JSON.stringify(target.S.session.pending_started_at ?? null));
  console.log('ORIGINAL_SESSION_ID=' + JSON.stringify(ORIGINAL_SESSION.session_id ?? null));
  console.log('ORIGINAL_SESSION_STAMP=' + JSON.stringify(ORIGINAL_SESSION.pending_started_at ?? null));
  console.log('ORIGINAL_SESSION_INITIAL_STAMP=' + JSON.stringify(ORIGINAL_SESSION_PRE_RESPONSE_STAMP ?? null));
  console.log('WARNS=' + JSON.stringify(WARNS));
})().catch(e => console.log('HARNESS_ERR ' + (e && e.stack || e)));
"""


def _run_send_in_vm(
    start_response: dict,
    throw_local_storage: bool = False,
    switch_session_before_start_response: str | None = None,
) -> dict:
    """Run the real send() against a stubbed /api/chat/start response.

    Returns the observable user rows in S.messages, the session stamp and the
    swallowed optional-step warnings.
    """
    helpers = "\n".join(
        _js_function(MESSAGES_JS, name)
        for name in ("_runOptionalPreStartUiStep", "_runOptionalPostStartUiStep")
    )
    script = (
        _SEND_VM_HARNESS.replace("__SEND_SRC__", json.dumps(_js_function(MESSAGES_JS, "send")))
        .replace("__HELPERS__", json.dumps(helpers))
        .replace("__START_RESPONSE__", json.dumps(start_response))
        .replace("__THROW_LOCAL_STORAGE__", "true" if throw_local_storage else "false")
        .replace(
            "__SWITCH_SESSION_BEFORE_START_RESPONSE__",
            json.dumps(switch_session_before_start_response),
        )
    )
    result = _run_node_stdin(script)
    assert result.returncode == 0, result.stderr or result.stdout
    fields = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in (
            "USERS",
            "SESSION_STAMP",
            "ORIGINAL_SESSION_ID",
            "ORIGINAL_SESSION_STAMP",
            "ORIGINAL_SESSION_INITIAL_STAMP",
            "WARNS",
        ):
            fields[key] = json.loads(value)
    assert "USERS" in fields, result.stdout + result.stderr
    return {
        "users": fields["USERS"],
        "session_stamp": fields.get("SESSION_STAMP"),
        "original_session_id": fields.get("ORIGINAL_SESSION_ID"),
        "original_session_stamp": fields.get("ORIGINAL_SESSION_STAMP"),
        "original_session_initial_stamp": fields.get("ORIGINAL_SESSION_INITIAL_STAMP"),
        "warns": fields.get("WARNS", []),
    }


_LOAD_SESSION_STUBS = r"""
const assert = require('assert');
var S = {session:{session_id:'s1'}, messages:[], busy:true};
let _oldestIdx = 0; let _loadingOlder = false; let reads = 0;
let _loadingSessionId = 's1'; let _loadSessionGeneration = 0;
let _pendingCarryForwardSnapshot = null;
let _sameSessionForceReloadHint = null; let _messagesTruncated = false;
let _msgLimitMax = 500;
const _MSG_LIMIT_MAX = 500;
var INFLIGHT = {}; var window = {};
var document = {getElementById:() => null};
var localStorage = {getItem:() => null, setItem:() => {}, removeItem:() => {}};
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
function syncTopbar(){}
function renderMessages(){}
function renderSessionList(){}
function ensureLiveWorklogShell(){}
function startApprovalPolling(){}
function setComposerStatus(){}
function setStatus(){}
function updateSendBtn(){}
function updateQueueBadge(){}
function setBusy(value){S.busy = value;}
function showToast(){}
"""

_LOAD_SESSION_UI_PRODUCER = (
    "_pendingCurrentTailUserMessage",
    "_messageTimestampSeconds",
    "_activeTurnTokenMatches",
    "_pendingActiveTurnUserMessage",
    "getPendingSessionMessage",
    "_isContextCompactionMessage",
    "_isContextCompactionText",
    "msgContent",
)

_LOAD_SESSION_OPTIONAL = (
    "_inflightHasVisibleLiveState",
    "_serverLiveSnapshotToolId",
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

_LOAD_SESSION_MSG_CONTENT_FALLBACK = r"""
if (typeof msgContent !== 'function') {
  var msgContent = function (m) {
    if (!m) return '';
    if (Array.isArray(m.content)) {
      return m.content
        .filter(function (p) { return p && p.type === 'text'; })
        .map(function (p) { return String(p.text || ''); })
        .join('');
    }
    return m.content == null ? '' : String(m.content);
  };
}
"""

_LOAD_SESSION_VIEW = (
    "const view=(rows)=>rows.map(m=>m?({role:m.role,content:String(m.content),"
    "ts:m._ts===undefined?null:m._ts,live:!!m._live,"
    "displayOnly:!!m._displayOnlyRow,"
    "owner:m._recoveredTurnStart===undefined?null:m._recoveredTurnStart}):null);"
)


def _sessions_helper_slice() -> str:
    """Every sessions.js helper from _messageComparableText to the paging code."""
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1, "sessions.js helper slice markers not found"
    return SESSIONS_JS[start:end]


def _load_session_prelude() -> str:
    """Real loadSession + _ensureMessagesLoaded with stubbed DOM/transport."""
    slice_src = _sessions_helper_slice()
    parts = [
        _LOAD_SESSION_STUBS,
        _js_const(UI_JS, "_PENDING_ACTIVE_TURN_TS_EPSILON"),
    ]
    parts += [_js_function_optional(UI_JS, name) for name in _LOAD_SESSION_UI_PRODUCER]
    parts.append(slice_src)
    parts.append(_LOAD_SESSION_MSG_CONTENT_FALLBACK)
    parts += [
        _js_function_optional(SESSIONS_JS, name)
        for name in _LOAD_SESSION_OPTIONAL
        if f"function {name}(" not in slice_src
    ]
    parts += [
        _js_function(SESSIONS_JS, "loadSession"),
        _js_function(SESSIONS_JS, "_ensureMessagesLoaded"),
        _LOAD_SESSION_VIEW,
    ]
    return "\n".join(part for part in parts if part)


def _run_load_session_shape(shape: dict) -> dict:
    """Drive the real loadSession(sid) over a persisted + INFLIGHT shape.

    `shape` carries the session metadata the server would answer, the saved
    transcript rows and the INFLIGHT cache rows; only DOM/transport are stubs.
    """
    session = json.dumps(shape["session"])
    saved = json.dumps(shape["saved"])
    inflight = json.dumps(shape["inflight"])
    body = f"""
function api(url){{
  const session={session};
  if(url.includes('messages=1')){{
    reads++;
    session.messages={saved};
    session._messages_offset={int(shape["offset"])};
    session._messages_truncated={json.dumps(shape["offset"] > 0)};
  }}
  return Promise.resolve({{session}});
}}
INFLIGHT.s1={{"messages":{inflight},"toolCalls":[],"streamId":{json.dumps(shape["stream_id"])}}};
(async()=>{{
  await loadSession('s1',{{force:true}});
  assert.equal(_loadingSessionId,null);
  process.stdout.write('ROWS='+JSON.stringify(view(S.messages)));
}})().catch(e=>{{console.error(String(e&&e.stack||e));process.exit(1);}});
"""
    result = _run_node_stdin(_load_session_prelude() + "\n" + body)
    assert result.returncode == 0, result.stderr or result.stdout
    for line in result.stdout.splitlines():
        if line.startswith("ROWS="):
            return {"rows": json.loads(line[len("ROWS=") :])}
    raise AssertionError(f"loadSession harness produced no ROWS: {result.stdout!r}")


def test_attach_live_stream_reuses_existing_same_stream_transport():
    """Returning to a running session must not tear down its same SSE stream.

    The server-side stream queue is not a replay log. If a sidebar switch back
    to the running session closes and reopens the same EventSource, there is a
    narrow window where stream events can be consumed by the old transport but
    no longer represented in the pane/cache. The same session/stream pair should
    therefore reuse the existing transport.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    close_pos = body.find("\n  closeLiveStream(activeSid);\n")
    reuse_pos = body.find("const existingLive=LIVE_STREAMS[activeSid]")
    assert reuse_pos != -1, "attachLiveStream() should check for an existing live stream"
    assert close_pos != -1, "attachLiveStream() should still close stale/different streams"
    assert reuse_pos < close_pos, "same-stream reuse must run before closeLiveStream(activeSid)"
    assert "existingLive.streamId===streamId" in body
    assert "existingLive.source.readyState===EventSource.OPEN" in body
    assert "(!reconnecting&&existingLive.source.readyState===EventSource.CONNECTING)" in body
    assert "return" in body[reuse_pos:close_pos]


def test_attach_live_stream_reconnect_does_not_reuse_connecting_transport():
    """Explicit reattach must reopen a stale CONNECTING EventSource.

    A page can keep a same-stream EventSource object in CONNECTING while the
    server has no SSE subscriber. Reconnect paths from loadSession() should not
    treat that object as healthy, or the live pane remains blank despite the
    backend stream still emitting events.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    reuse_pos = body.find("const existingLive=LIVE_STREAMS[activeSid]")
    close_pos = body.find("\n  closeLiveStream(activeSid);\n")
    assert reuse_pos != -1
    assert close_pos != -1
    reuse_block = body[reuse_pos:close_pos]
    compact = re.sub(r"\s+", "", reuse_block)
    assert "existingLive.source.readyState===EventSource.OPEN" in reuse_block
    assert "(!reconnecting&&existingLive.source.readyState===EventSource.CONNECTING)" in compact
    assert "existingLive.source.readyState!==EventSource.CLOSED" not in reuse_block


def test_attach_live_stream_closes_other_session_streams_before_opening_new_one():
    """Only the selected conversation pane should hold an open chat SSE transport."""
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    helper = _function_body(MESSAGES_JS, "closeOtherLiveStreams")

    helper_compact = helper.replace(" ", "")
    assert "Object.keys(LIVE_STREAMS)" in helper
    assert "if(sid!==activeSid)closeLiveStream(sid)" in helper_compact

    reuse_pos = body.find("const existingLive=LIVE_STREAMS[activeSid]")
    close_other_pos = body.find("closeOtherLiveStreams(activeSid)")
    close_current_pos = body.find("\n  closeLiveStream(activeSid);\n")
    assert close_other_pos != -1, "attachLiveStream() should prune background chat EventSources"
    assert reuse_pos < close_other_pos < close_current_pos, (
        "same-stream reuse should happen before pruning, and pruning should happen "
        "before replacing the active session transport"
    )


def test_attach_live_stream_updates_uploads_before_same_stream_reuse():
    """Reusing transport must not skip per-session uploaded attachment state."""
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    upload_pos = body.find("if(uploaded.length) INFLIGHT[activeSid].uploaded=[...uploaded]")
    reuse_pos = body.find("const existingLive=LIVE_STREAMS[activeSid]")
    close_pos = body.find("\n  closeLiveStream(activeSid);\n")
    assert upload_pos != -1
    assert reuse_pos != -1
    assert close_pos != -1
    assert upload_pos < reuse_pos < close_pos


def test_attach_live_stream_different_stream_still_reopens_transport():
    """A new stream id for the same session must not reuse the old transport."""
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    reuse_pos = body.find("const existingLive=LIVE_STREAMS[activeSid]")
    close_pos = body.find("\n  closeLiveStream(activeSid);\n")
    assert reuse_pos != -1
    assert close_pos != -1
    reuse_block = body[reuse_pos:close_pos]
    assert "existingLive.streamId===streamId" in reuse_block
    assert "existingLive.streamId!==streamId" not in reuse_block
    assert "return" in reuse_block
    assert reuse_pos < close_pos


def test_load_session_reattach_path_uses_attach_live_stream_for_running_sessions():
    """The session switch-back path should still route through attachLiveStream()."""
    body = _function_body(SESSIONS_JS, "loadSession")
    # Anchor without the `const`/`let` keyword: the declaration was widened to
    # `let` so the race-guard can re-read activeStreamId after the awaited
    # message load (#5248). The invariant this test pins — the snapshot is taken
    # before, and used by, the attachLiveStream reattach — is unchanged.
    active_pos = body.find("activeStreamId=S.session.active_stream_id||null")
    reattach_pos = body.find("attachLiveStream(sid, activeStreamId")
    assert active_pos != -1
    assert reattach_pos != -1
    assert active_pos < reattach_pos
    assert "{reconnecting:true}" in body[reattach_pos : reattach_pos + 200]


def test_load_session_same_sid_noop_does_not_mask_pending_switch_back():
    """Clicking back to the prior session during a pending switch must still
    honor ownership.

    loadSession() clears S.messages before the metadata fetch for the target
    session returns. During that small window S.session still points at the
    previous session. A fast click back to that prior sid used to hit a hard
    same-session no-op and leave the pane empty/Loading forever.

    The no-op guard now allows a same-session reload only when either no other
    load is in-flight, or the in-flight sid is the same sid (authoritative
    ownership). If a different sid is loading, the guard must not short-circuit
    so pending switch-back keeps progressing.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    compact = re.sub(r"\s+", "", body)
    # The same-session no-op now opens a block so re-selecting the already-open
    # session can clear a stale unread dot before returning (#4946). The
    # protected ownership invariant is unchanged: the guard still requires
    # (!_loadingSessionId || _loadingSessionId===sid) and still early-returns
    # before _loadingSessionId=sid.
    guard = "if(currentSid===sid&&!forceReload&&(!_loadingSessionId||_loadingSessionId===sid)){"
    assert guard in compact, (
        "same-session no-op must be owned by the current load target: "
        "another in-flight sid must not suppress a pending switch-back"
    )
    assert "_loadingSessionId===sid" in guard
    guard_pos = compact.find(guard)
    assert guard_pos < compact.find("_loadingSessionId=sid;")
    # The guarded block must still early-return for the same-session no-op,
    # while now also acknowledging the visit to clear a stale unread dot.
    assert "_sessionVisitHasUnreadState(sid)" in compact[guard_pos:guard_pos + 600]
    assert "return;}" in compact[guard_pos:guard_pos + 900]


def test_load_session_preserves_existing_worklog_content_without_destructive_fallback():
    """Switching back to an active stream with live Worklog content should be treated as restored.

    If loadSession() sees .wl-reason or .tool-card-row already in #liveAssistantTurn,
    the destructive fallback must not call clearLiveToolCards() and rebuild a blank
    Running shell over the preserved timeline.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    content_pos = body.find("const hasCurrentWorklogContent=")
    clear_pos = body.find("clearLiveToolCards();", content_pos)
    assert content_pos != -1
    assert clear_pos != -1
    between = body[content_pos:clear_pos]
    compact = re.sub(r"\s+", "", between)
    assert "if(hasCurrentWorklogContent)restoredLiveTurn=true" in compact, (
        "Existing live Worklog content must mark the turn restored before the "
        "clearLiveToolCards() fallback runs."
    )


def test_tool_events_are_guarded_against_stale_session_and_stream():
    """Delayed tool events from an old EventSource must not mutate the current session DOM."""
    tool_handler = MESSAGES_JS.split("source.addEventListener('tool',e=>{", 1)[1].split("source.addEventListener('tool_complete'", 1)[0]
    complete_handler = MESSAGES_JS.split("source.addEventListener('tool_complete',e=>{", 1)[1].split("source.addEventListener('approval'", 1)[0]
    for handler in (tool_handler, complete_handler):
        assert "_terminalStateReached||_streamFinalized" in handler
        assert "S.session.session_id!==activeSid" in handler
        assert "S.activeStreamId!==streamId" in handler
        assert "appendLiveToolCard(tc,{sessionId:activeSid,streamId})" in handler


def test_close_live_stream_marks_inflight_for_reattach_on_return():
    """When closeLiveStream() tears down a still-active SSE transport (e.g. the
    user switched to another session), the corresponding INFLIGHT entry must be
    flagged so loadSession() reopens the SSE on return.

    Without this flag the in-memory INFLIGHT entry stays as it was (no
    `reattach:true`, which is only set on the storage-load path), so
    loadSession()'s reattach branch is skipped — the SSE is never reopened and
    the user sees no streamed tokens until the LLM finishes and a metadata
    refresh swaps in the final reply.
    """
    body = _function_body(MESSAGES_JS, "closeLiveStream")
    assert "INFLIGHT" in body, (
        "closeLiveStream() must touch INFLIGHT so loadSession() reattaches the "
        "SSE when the user switches back to a still-streaming session"
    )
    snapshot_pos = body.find("snapshotLiveTurnHtmlForSession(sessionId)")
    hide_pos = body.find("hideLiveRunStatus")
    assert snapshot_pos != -1, "closeLiveStream() must snapshot the visible Worklog before tearing down the pane"
    assert hide_pos != -1 and snapshot_pos < hide_pos
    assert re.search(r"INFLIGHT\[\w+\]\s*&&\s*\(?INFLIGHT\[\w+\]\.reattach\s*=\s*true", body) \
           or re.search(r"if\s*\(\s*INFLIGHT\[\w+\]\s*\)\s*INFLIGHT\[\w+\]\.reattach\s*=\s*true", body) \
           or re.search(r"if\s*\(\s*INFLIGHT\[\w+\]\s*\)\s*\{[^}]*INFLIGHT\[\w+\]\.reattach\s*=\s*true", body, re.DOTALL), (
        "closeLiveStream() must set INFLIGHT[sessionId].reattach = true "
        "(guarded by an existence check) so loadSession()'s reattach branch fires"
    )


def test_close_other_live_streams_triggers_reattach_for_backgrounded_sessions():
    """closeOtherLiveStreams() during session switch must mark every closed
    background session for reattach. Otherwise switching back to a session whose
    stream was closed during the switch leaves the SSE permanently disconnected.
    """
    helper_body = _function_body(MESSAGES_JS, "closeOtherLiveStreams")
    close_body = _function_body(MESSAGES_JS, "closeLiveStream")
    # closeOtherLiveStreams delegates per-session teardown to closeLiveStream,
    # so the reattach flag must be set inside closeLiveStream itself for the
    # chain to work — this guards the indirection.
    assert "closeLiveStream(sid)" in helper_body.replace(" ", ""), (
        "closeOtherLiveStreams() must delegate teardown to closeLiveStream()"
    )
    assert "reattach" in close_body, (
        "closeLiveStream() must set the reattach flag so closeOtherLiveStreams() "
        "propagates the reattach intent to every backgrounded session"
    )


def test_load_session_reattaches_when_inflight_is_in_memory_and_marked_for_reattach():
    """The session-switch return path must hit attachLiveStream() even when
    INFLIGHT[sid] is already in memory (i.e. wasn't loaded from storage).

    Before the fix, only the storage-load path set `reattach:true` on INFLIGHT,
    so a switch-back through an in-memory INFLIGHT entry skipped the reattach
    branch. Once closeLiveStream() also sets reattach=true, the existing
    `INFLIGHT[sid].reattach && activeStreamId` gate is enough — this test
    pins the gate's shape so future refactors don't drop the flag check.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    # Anchor on the GATE itself, not on an `if(INFLIGHT[sid]){` block: upstream
    # keeps adding INFLIGHT blocks to loadSession (#3899 idle-reset, #8701
    # stale-stream snapshot), and the gate lives in a separate block whose
    # distance to the reattach call differs from those block windows.
    gate_idx = body.find("INFLIGHT[sid].reattach")
    assert gate_idx >= 0, (
        "loadSession()'s INFLIGHT branch must be gated on the reattach flag so "
        "closeLiveStream()'s marking flows through"
    )
    reattach_gate = re.search(
        r"if\(INFLIGHT\[sid\]\.reattach\s*&&\s*activeStreamId.*?attachLiveStream\(sid, activeStreamId",
        body[max(0, gate_idx - 40) : gate_idx + 2000],
        re.DOTALL,
    )
    assert reattach_gate, (
        "loadSession() must reattach via attachLiveStream() when "
        "INFLIGHT[sid].reattach && activeStreamId"
    )


def test_load_session_attaches_sse_before_auxiliary_work():
    """Live SSE reattach is the primary recovery path.

    Rendering, workspace refresh, badges, and side-channel pollers must not run
    before attachLiveStream(), because any synchronous failure in those paths
    would otherwise leave the backend stream active with no browser subscriber.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    active_branch = body[body.find("if(activeStreamId){") : body.find("}else{", body.find("if(activeStreamId){"))]
    active_attach = active_branch.find("attachLiveStream(sid, activeStreamId")
    assert active_attach != -1
    # #3899 inserted restoreLiveTurnHtmlForSession between renderMessages and
    # appendThinking, and renderMessages now takes a preserveScroll arg — so the
    # old contiguous "syncTopbar();renderMessages();appendThinking();loadDir('.');"
    # literal no longer exists. Assert each auxiliary call individually; all must
    # still run AFTER attachLiveStream (the invariant this test protects). The
    # workspace refresh is now scheduled through a first-paint deferral helper
    # rather than calling loadDir('.') inline.
    for marker in (
        "updateSendBtn();",
        "syncTopbar();",
        "renderMessages(",
        "appendThinking();",
        "_deferWorkspaceRefreshForSession(sid);",
        "updateQueueBadge(sid);",
        "startApprovalPolling(sid)",
    ):
        pos = active_branch.find(marker)
        assert pos != -1, f"{marker} not found in active-stream branch"
        assert active_attach < pos, f"attachLiveStream() must run before {marker}"


def test_running_reattach_refreshes_single_live_assistant_from_server_progress():
    """Switching back to a running session should keep one visible assistant
    source for the active turn.

    The server transcript can already contain interim assistant progress while
    INFLIGHT also holds the live assistant tail. Reattach must refresh the live
    tail from the server copy, drop the server's active-turn assistant rows, and
    render one `_live` assistant instead of duplicating or deleting progress.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

let base = [
  {{role:'user', content:'go'}},
  {{role:'assistant', content:'First progress.'}},
  {{role:'tool', content:'{{}}'}},
  {{role:'assistant', content:'Second progress.'}},
];
let inflight = [
  {{role:'user', content:'go'}},
  {{role:'assistant', _live:true, content:'First progress.\\n\\nSecond progress.\\n\\nSecond progress.'}},
];
assert.strictEqual(_prepareRunningLiveTail(base, inflight), true);
assert.strictEqual(inflight[1].content, 'First progress.\\n\\nSecond progress.');
base = _dropCurrentTurnAssistantMessages(base);
let merged = _mergeInflightTailMessages(base, inflight);
assert.strictEqual(merged.filter(m => m.role === 'assistant').length, 1);
assert.strictEqual(merged[merged.length - 1]._live, true);
assert.strictEqual(merged[merged.length - 1].content, 'First progress.\\n\\nSecond progress.');

base = [
  {{role:'user', content:'go'}},
  {{role:'assistant', content:'First progress.'}},
  {{role:'tool', content:'{{}}'}},
  {{role:'assistant', content:'Second progress.'}},
];
inflight = [
  {{role:'user', content:'go'}},
  {{role:'assistant', _live:true, content:'First progress.'}},
];
assert.strictEqual(_prepareRunningLiveTail(base, inflight), true);
assert.strictEqual(inflight[1].content, 'First progress.\\n\\nSecond progress.');
base = _dropCurrentTurnAssistantMessages(base);
merged = _mergeInflightTailMessages(base, inflight);
assert.strictEqual(merged.filter(m => m.role === 'assistant').length, 1);
assert.strictEqual(merged[merged.length - 1]._live, true);
assert.strictEqual(merged[merged.length - 1].content, 'First progress.\\n\\nSecond progress.');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_rebuilds_live_assistant_from_last_text_before_activity():
    """A fast session switch can happen after INFLIGHT.lastAssistantText was
    updated but before the live assistant message/DOM snapshot caught up.

    Reattach must rebuild the structured `_live` assistant before restoring
    Activity, otherwise the UI can show only the Activity group until another
    switch or token causes the text segment to reappear.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

let base = [{{role:'user', content:'go'}}];
let inflightState = {{
  lastAssistantText:'Recovered progress text.',
  lastReasoningText:'',
  messages:[{{role:'user', content:'go'}}],
}};
assert.strictEqual(_ensureInflightLiveAssistantMessage(inflightState), true);
assert.strictEqual(inflightState.messages.length, 2);
assert.strictEqual(inflightState.messages[1]._live, true);
assert.strictEqual(inflightState.messages[1].content, 'Recovered progress text.');
assert.strictEqual(_prepareRunningLiveTail(base, inflightState.messages), true);
base = _dropCurrentTurnAssistantMessages(base);
const merged = _mergeInflightTailMessages(base, inflightState.messages);
assert.strictEqual(merged.filter(m => m.role === 'assistant').length, 1);
assert.strictEqual(merged[merged.length - 1]._live, true);
assert.strictEqual(merged[merged.length - 1].content, 'Recovered progress text.');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_projects_live_text_into_activity_burst_segments():
    """Fallback reattach should rebuild the same process-text/tool-burst
    timeline even when the DOM snapshot is unavailable.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const inflight = {{
  currentActivityBurstId: 2,
  activityBurstAnchors: [
    {{id: 1, textEnd: 'First progress.'.length}},
    {{id: 2, textEnd: 'First progress.\\n\\nSecond progress.'.length}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, content:'First progress.\\n\\nSecond progress.\\n\\nTail progress.'}},
  ],
}};
const projected = _projectInflightMessagesForActivityBursts(inflight);
assert.strictEqual(projected.length, 4);
assert.strictEqual(projected[1].content, 'First progress.');
assert.strictEqual(projected[1]._activityBurstId, 1);
assert.strictEqual(projected[2].content, 'Second progress.');
assert.strictEqual(projected[2]._activityBurstId, 2);
assert.strictEqual(projected[3].content, 'Tail progress.');
assert.strictEqual(projected[3]._activityBurstId, 2);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_reprojects_segmented_live_tail_without_duplicate_prefix():
    """A reconnect write can leave a segmented live tail plus a full accumulator.

    syncInflightAssistantMessage() updates the last `_live` message from the
    full assistant accumulator.  On the next session switch,
    _projectInflightMessagesForActivityBursts() must replace the whole live
    tail with one projection from the accumulator; keeping the earlier
    projected segments and also splitting the full accumulator repeats already
    visible process text.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const fullText = 'First progress.\\n\\nSecond progress.\\n\\nTail progress.';
const inflight = {{
  currentActivityBurstId: 2,
  currentLiveSegmentSeq: 2,
  activityBurstAnchors: [
    {{id: 1, textEnd: 'First progress.'.length}},
    {{id: 2, textEnd: 'First progress.\\n\\nSecond progress.'.length}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, content:'First progress.', _activityBurstId:1, _liveSegmentSeq:1}},
    {{role:'assistant', _live:true, content:fullText, _activityBurstId:2, _liveSegmentSeq:2}},
  ],
}};
const projected = _projectInflightMessagesForActivityBursts(inflight);
assert.deepStrictEqual(
  projected.filter(m => m.role === 'assistant').map(m => m.content),
  ['First progress.', 'Second progress.', 'Tail progress.']
);
assert.deepStrictEqual(
  projected.filter(m => m.role === 'assistant').map(m => m._liveSegmentSeq),
  [1, 2, 3]
);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_keeps_segmented_tail_when_last_segment_is_not_accumulator():
    """Normal segmented live tails must not be collapsed from the last segment.

    The duplicate-prefix repair only applies when the last live message already
    contains earlier live segment text. If the last segment is only its own tail,
    the prior live segments are still the source of truth and must be preserved.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const inflight = {{
  currentActivityBurstId: 2,
  currentLiveSegmentSeq: 2,
  activityBurstAnchors: [
    {{id: 1, textEnd: 'First progress.'.length}},
    {{id: 2, textEnd: 'First progress.\\n\\nSecond progress.'.length}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, content:'First progress.', _activityBurstId:1, _liveSegmentSeq:1}},
    {{role:'assistant', _live:true, content:'Second progress.', _activityBurstId:2, _liveSegmentSeq:2}},
  ],
}};
const projected = _projectInflightMessagesForActivityBursts(inflight);
assert.deepStrictEqual(
  projected.filter(m => m.role === 'assistant').map(m => m.content),
  ['First progress.', 'Second progress.']
);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_aliases_empty_activity_bursts_to_previous_text_segment():
    """Duplicate boundaries with no new text should not leave tool activity
    attached to a burst id that has no visible assistant segment.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const inflight = {{
  currentActivityBurstId: 2,
  activityBurstAnchors: [
    {{id: 1, textEnd: 'First progress.'.length}},
    {{id: 2, textEnd: 'First progress.'.length}},
  ],
  toolCalls: [
    {{name:'read_file', activityBurstId: 2}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, content:'First progress.'}},
  ],
}};
    const projected = _projectInflightMessagesForActivityBursts(inflight);
    assert.strictEqual(projected.length, 2);
    assert.strictEqual(projected[1].content, 'First progress.');
    assert.strictEqual(projected[1]._activityBurstId, 1);
    assert.strictEqual(inflight.toolCalls[0].activityBurstId, 1);
    assert.strictEqual(inflight.toolCalls[0].activitySegmentSeq, 1);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_running_reattach_backfills_tool_segment_seq_for_burst_anchors():
    """When reattaching a running stream, persisted tool calls without
    activitySegmentSeq should be rebound to the projected live segment sequence
    so tool cards land next to their triggering text, not at the tail.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const inflight = {{
  currentActivityBurstId: 3,
  activityBurstAnchors: [
    {{id: 1, textEnd: 'First progress.'.length}},
    {{id: 2, textEnd: 'First progress.\\n\\nSecond progress.'.length}},
  ],
  toolCalls: [
    {{name:'read_file', activityBurstId: 1, activitySegmentSeq: undefined}},
    {{name:'search', activityBurstId: 2, activitySegmentSeq: undefined}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, content:'First progress.\\n\\nSecond progress.\\n\\nTail progress.'}},
  ],
}};
const projected = _projectInflightMessagesForActivityBursts(inflight);
assert.strictEqual(projected.length, 4);
assert.strictEqual(projected[1]._liveSegmentSeq, 1);
    assert.strictEqual(projected[2]._liveSegmentSeq, 2);
    assert.strictEqual(projected[3]._liveSegmentSeq, 3);
    assert.strictEqual(inflight.toolCalls[0].activitySegmentSeq, 1);
    assert.strictEqual(inflight.toolCalls[1].activitySegmentSeq, 2);
    """
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_upsert_live_tool_call_preserves_start_seq_for_complete():
    """tool_complete should inherit the seq captured by the matching tool_start.

    This guarantees a single in-flight tool row per call and keeps Activity
    placement stable even when complete arrives on a different segment.
    """
    assert NODE, "node not on PATH"
    helper_defs = "\n".join([
        _function_decl(MESSAGES_JS, "_stableStringify"),
        _function_decl(MESSAGES_JS, "_hashString"),
        _function_decl(MESSAGES_JS, "_toolCallSignature"),
        _function_decl(MESSAGES_JS, "_liveToolTid"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSignature"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSeq"),
        _function_decl(MESSAGES_JS, "_currentLiveToolAnchor"),
        _function_decl(MESSAGES_JS, "_findPendingLiveToolCallIndex"),
        _function_decl(MESSAGES_JS, "upsertLiveToolCall"),
    ])
    script = (
        "const assert = require('assert');\n"
        f"{helper_defs}\n\n"
        "const uploaded=[];\n"
        "let activeSid='sid';\n"
        "const INFLIGHT={};\n"
        "const S={\"toolCalls\":[],\"messages\":[]};\n"
        "let assistantRow={getAttribute:()=>\"7\"};\n"
        "let _assistantSegmentSeq=7;\n"
        "let _currentLiveSegmentSeq=7;\n"
        "let _currentActivityBurstId=1;\n"
        "const assistantBody=null;\n"
        "global.persistInflightState=()=>{};\n"
        "global.S=S;\n"
        "global.INFLIGHT=INFLIGHT;\n"
        "global.activeSid=activeSid;\n"
        "global.uploaded=uploaded;\n"
        "global.assistantRow=assistantRow;\n"
        "global.assistantBody=assistantBody;\n"
        "global._assistantSegmentSeq=_assistantSegmentSeq;\n"
        "global._currentLiveSegmentSeq=_currentLiveSegmentSeq;\n"
        "global._currentActivityBurstId=_currentActivityBurstId;\n\n"
        "const start=upsertLiveToolCall({\"name\":\"read_file\",\"args\":{\"path\":\"/tmp/a\"},\"preview\":\"start\"}, 'start');\n"
        "assert(start);\n"
        "start.started_at=111;\n"
        "assert.strictEqual(start.activitySegmentSeq, 7);\n"
        "assert.strictEqual(start._toolCallStartSeq, 7);\n"
        "_currentLiveSegmentSeq=11;\n"
        "_assistantSegmentSeq=11;\n"
        "const complete=upsertLiveToolCall({\"name\":\"read_file\",\"args\":{\"path\":\"/tmp/a\"},\"duration\":2}, 'complete');\n"
        "assert(complete);\n"
        "assert.strictEqual(complete.activitySegmentSeq, 7);\n"
        "assert.strictEqual(complete._toolCallStartSeq, 7);\n"
        "assert.strictEqual(complete===start, true);\n"
    )
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_upsert_live_tool_call_complete_matches_by_name_burst_without_tid():
    """A complete event without tid must still match the in-flight tool by name+burst.

    This is needed when the provider's complete stream payload does not carry a
    stable tool call id.
    """
    assert NODE, "node not on PATH"
    helper_defs = "\n".join([
        _function_decl(MESSAGES_JS, "_stableStringify"),
        _function_decl(MESSAGES_JS, "_hashString"),
        _function_decl(MESSAGES_JS, "_toolCallSignature"),
        _function_decl(MESSAGES_JS, "_liveToolTid"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSignature"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSeq"),
        _function_decl(MESSAGES_JS, "_currentLiveToolAnchor"),
        _function_decl(MESSAGES_JS, "_findPendingLiveToolCallIndex"),
        _function_decl(MESSAGES_JS, "upsertLiveToolCall"),
    ])
    script = (
        "const assert = require('assert');\n"
        f"{helper_defs}\n\n"
        "const uploaded=[];\n"
        "let activeSid='sid';\n"
        "const INFLIGHT={\"sid\":{\"toolCalls\":[{\"name\":\"search\",\"activityBurstId\":3,\"activitySegmentSeq\":4,\"_toolCallStartSeq\":4,\"_liveToolCallSignature\":\"search|3|4|{\\\"query\\\":\\\"x\\\"}\",\"done\":false}],\"messages\":[],\"uploaded\":[]}};\n"
        "const S={\"toolCalls\":[],\"messages\":[]};\n"
        "let _assistantSegmentSeq=9;\n"
        "let _currentLiveSegmentSeq=9;\n"
        "let _currentActivityBurstId=3;\n"
        "let assistantRow={getAttribute:()=>\"7\"};\n"
        "let assistantBody=null;\n"
        "global.persistInflightState=()=>{};\n"
        "global.S=S;\n"
        "global.INFLIGHT=INFLIGHT;\n"
        "global.activeSid=activeSid;\n"
        "global.uploaded=uploaded;\n"
        "global.assistantRow=assistantRow;\n"
        "global.assistantBody=assistantBody;\n"
        "global._assistantSegmentSeq=_assistantSegmentSeq;\n"
        "global._currentLiveSegmentSeq=_currentLiveSegmentSeq;\n"
        "global._currentActivityBurstId=_currentActivityBurstId;\n\n"
        "const complete=upsertLiveToolCall({\"name\":\"search\",\"args\":{\"query\":\"x\"}}, 'complete');\n"
        "assert(complete);\n"
        "assert.strictEqual(complete.activitySegmentSeq, 4);\n"
        "assert.strictEqual(complete._toolCallStartSeq, 4);\n"
        "assert.strictEqual(INFLIGHT[activeSid].toolCalls.length, 1);\n"
    )
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_upsert_flags_orphan_complete_but_not_normal_start_complete():
    """`_createdByComplete` must be set ONLY when a tool_complete creates a fresh
    record with no matching tool_start (orphan completion). The SSE handler uses
    this flag to decide whether to force a fresh segment: an orphan completion is
    a real tail boundary, but a normal in-place start->complete update must leave
    the active segment untouched (otherwise interleaved completions fragment the
    streaming text into spurious empty segments)."""
    assert NODE, "node not on PATH"
    helper_defs = "\n".join([
        _function_decl(MESSAGES_JS, "_stableStringify"),
        _function_decl(MESSAGES_JS, "_hashString"),
        _function_decl(MESSAGES_JS, "_toolCallSignature"),
        _function_decl(MESSAGES_JS, "_liveToolTid"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSignature"),
        _function_decl(MESSAGES_JS, "_coerceLiveToolCallSeq"),
        _function_decl(MESSAGES_JS, "_currentLiveToolAnchor"),
        _function_decl(MESSAGES_JS, "_findPendingLiveToolCallIndex"),
        _function_decl(MESSAGES_JS, "upsertLiveToolCall"),
    ])
    script = (
        "const assert = require('assert');\n"
        f"{helper_defs}\n\n"
        "const uploaded=[];\n"
        "let activeSid='sid';\n"
        "const INFLIGHT={};\n"
        "const S={\"toolCalls\":[],\"messages\":[]};\n"
        "let assistantRow={getAttribute:()=>\"7\"};\n"
        "let assistantBody=null;\n"
        "let _assistantSegmentSeq=7;\n"
        "let _currentLiveSegmentSeq=7;\n"
        "let _currentActivityBurstId=1;\n"
        "global.persistInflightState=()=>{};\n"
        "global.S=S;\n"
        "global.INFLIGHT=INFLIGHT;\n"
        "global.activeSid=activeSid;\n"
        "global.uploaded=uploaded;\n"
        "global.assistantRow=assistantRow;\n"
        "global.assistantBody=assistantBody;\n"
        "global._assistantSegmentSeq=_assistantSegmentSeq;\n"
        "global._currentLiveSegmentSeq=_currentLiveSegmentSeq;\n"
        "global._currentActivityBurstId=_currentActivityBurstId;\n\n"
        # Case A: normal start -> complete. The start record must NOT be flagged,
        # and the matching complete must reuse it without setting the flag.
        "const start=upsertLiveToolCall({\"name\":\"read_file\",\"args\":{\"path\":\"/tmp/a\"},\"tid\":\"T1\"}, 'start');\n"
        "assert(start);\n"
        "assert.strictEqual(!!start._createdByComplete, false, 'tool_start must not be flagged');\n"
        "const completeMatched=upsertLiveToolCall({\"name\":\"read_file\",\"args\":{\"path\":\"/tmp/a\"},\"tid\":\"T1\"}, 'complete');\n"
        "assert.strictEqual(completeMatched===start, true, 'complete must reuse the start record');\n"
        "assert.strictEqual(!!completeMatched._createdByComplete, false, 'in-place complete must not be flagged');\n"
        "assert.strictEqual(INFLIGHT[activeSid].toolCalls.length, 1, 'no duplicate record');\n\n"
        # Case B: orphan complete (no prior start). The freshly created record
        # MUST be flagged so the handler forces a fresh segment.
        "const orphan=upsertLiveToolCall({\"name\":\"write_file\",\"args\":{\"path\":\"/tmp/b\"},\"tid\":\"T2\"}, 'complete');\n"
        "assert(orphan);\n"
        "assert.strictEqual(orphan===start, false);\n"
        "assert.strictEqual(orphan._createdByComplete, true, 'orphan complete must be flagged');\n"
        "assert.strictEqual(orphan.done, true);\n"
        "assert.strictEqual(INFLIGHT[activeSid].toolCalls.length, 2);\n"
    )
    result = subprocess.run([NODE, '-e', script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_tool_complete_handler_gates_segment_reset_on_orphan_flag():
    """The tool_complete SSE handler must only force a fresh segment for orphan
    completions (`_createdByComplete`), updating the card in place otherwise."""
    handler_start = MESSAGES_JS.find("source.addEventListener('tool_complete'")
    assert handler_start != -1
    handler_end = MESSAGES_JS.find("source.addEventListener('approval'", handler_start)
    assert handler_end != -1
    handler = MESSAGES_JS[handler_start:handler_end]
    # The reset trio must live behind the orphan-flag branch.
    guard_pos = handler.find("if(tc._createdByComplete)")
    reset_pos = handler.find("_resetAssistantSegment()")
    assert guard_pos != -1, "tool_complete must branch on tc._createdByComplete"
    assert reset_pos != -1 and guard_pos < reset_pos, (
        "segment reset must be gated behind the orphan-completion branch"
    )
    # The non-orphan branch must still place the card (in place).
    assert handler.count("appendLiveToolCard(tc,{sessionId:activeSid,streamId})") >= 2, (
        "both orphan and in-place branches must append/update the tool card"
    )


def test_project_inflight_with_no_visible_anchor_maps_tools_to_run_anchor_segment():
    """Without a visible burst anchor, in-flight tools should still map to the first
    segment instead of falling back to the last segment in render order."""
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

const inflight = {{
  currentActivityBurstId: 2,
  activityBurstAnchors: [
    {{ id: 1, textEnd: 0 }},
  ],
  toolCalls: [
    {{name:'read_file', activityBurstId:0}},
  ],
  messages: [
    {{role:'user', content:'go'}},
    {{role:'assistant', _live:true, _activityBurstId: 2, content:'First progress line'}},
  ],
}};
const projected = _projectInflightMessagesForActivityBursts(inflight);
    assert.strictEqual(projected.length, 2);
assert.strictEqual(projected[1].content, 'First progress line');
assert.strictEqual(projected[1]._liveSegmentSeq, 1);
assert.strictEqual(inflight.toolCalls[0].activitySegmentSeq, 1);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_load_session_rebuilds_live_tail_before_snapshot_fallback():
    body = _function_body(SESSIONS_JS, "loadSession")
    ensure_pos = body.find("_ensureInflightLiveAssistantMessage(INFLIGHT[sid]);")
    inflight_pos = body.find("let inflightMessages=_projectInflightMessagesForActivityBursts(INFLIGHT[sid]);")
    prepare_pos = body.find("_prepareRunningLiveTail(S.messages,inflightMessages,S.session);")
    drop_assistant_pos = body.find("S.messages=_dropCurrentTurnAssistantMessages(S.messages);")
    # Prefix match: the call may pass the optional turn-owner argument (#8698).
    merge_pos = body.find("S.messages=_mergeInflightTailMessages(S.messages,inflightMessages")
    restore_pos = body.find("restoreLiveTurnHtmlForSession(sid)")
    assert ensure_pos != -1 and inflight_pos != -1
    assert prepare_pos != -1
    assert drop_assistant_pos != -1 and merge_pos != -1 and restore_pos != -1
    assert "delete INFLIGHT[sid].liveTurnHtml" not in body
    assert ensure_pos < inflight_pos < prepare_pos < drop_assistant_pos < merge_pos < restore_pos


def test_load_session_prefers_structured_inflight_state_over_live_turn_snapshot():
    """Structured INFLIGHT state is authoritative during reattach.

    The memory-only liveTurnHtml snapshot can be stale across session switches.
    If loadSession restores that DOM after renderMessages() rebuilt the
    per-burst live tail, old snapshots can alternately erase progress text and
    leave Activity groups piled at the bottom of the turn.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    structured_pos = body.find("const hasStructuredLiveState=!!(INFLIGHT[sid]&&(")
    restore_pos = body.find("restoreLiveTurnHtmlForSession(sid)")
    fallback_pos = body.find("if(!restoredLiveTurn){", restore_pos)
    assert structured_pos != -1, "loadSession must compute structured live-state presence"
    assert restore_pos != -1, "loadSession must still retain DOM snapshot fallback"
    assert fallback_pos != -1
    assert structured_pos < restore_pos < fallback_pos
    guard_block = body[structured_pos:fallback_pos]
    assert "lastAssistantText" in guard_block
    assert "lastReasoningText" in guard_block
    assert "activityBurstAnchors" in guard_block
    assert "toolCalls" in guard_block
    assert "if(!hasStructuredLiveState)" in guard_block
    assert "hasCurrentWorklogContent" in guard_block
    assert "if(hasCurrentWorklogContent) restoredLiveTurn=true;" in guard_block
    assert "else restoredLiveTurn=restoreLiveTurnHtmlForSession(sid);" in guard_block


def test_load_session_restores_worklog_shell_before_reattach_replay():
    """Reattaching before replay/new SSE should not leave the active stream blank."""
    body = _function_body(SESSIONS_JS, "loadSession")
    fallback_pos = body.find("if(!restoredLiveTurn){")
    assert fallback_pos != -1, "loadSession must have a live-turn fallback branch"
    refresh_pos = body.find("_deferWorkspaceRefreshForSession(sid);", fallback_pos)
    assert refresh_pos != -1, "fallback path should still schedule workspace refresh after first paint"
    fallback_block = body[fallback_pos:refresh_pos]
    clear_pos = fallback_block.find("clearLiveToolCards();")
    shell_pos = fallback_block.find("ensureLiveWorklogShell()")
    legacy_pos = fallback_block.find("else appendThinking();")
    replay_pos = fallback_block.find("replayPersistedLiveToolCards();")
    invariant_pos = fallback_block.find("!liveTurn||!liveTurn.querySelector")
    assert clear_pos != -1, "fallback must clear stale live tool DOM first"
    assert shell_pos != -1, "fallback must restore a quiet live Worklog shell"
    assert legacy_pos != -1, "fallback should retain legacy thinking-card behavior"
    assert replay_pos != -1, "fallback must still replay persisted live tools"
    assert invariant_pos != -1, "reattach must enforce a Worklog shell even after an empty restored snapshot"
    assert clear_pos < shell_pos < replay_pos
    assert replay_pos < invariant_pos


def test_restore_succeeded_reconnect_replays_tool_cards():
    """When reconnect replay succeeds in restoring the live turn HTML, tool cards
    are still repainted from the persisted live-call list instead of waiting for a
    future SSE event to reintroduce them."""
    body = _function_body(SESSIONS_JS, "loadSession")
    replay_fn = body.find("const replayPersistedLiveToolCards=(opts)=>{")
    reattach_pos = body.find("if(INFLIGHT[sid].reattach&&activeStreamId&&typeof attachLiveStream==='function')")
    restore_pos = body.find("restoreLiveTurnHtmlForSession", reattach_pos if reattach_pos != -1 else 0)
    fallback_pos = body.find("if(!restoredLiveTurn){", restore_pos)
    restore_replay_pos = body.find("if(restoredLiveTurn&&didReconnect){", restore_pos)
    restore_replay_block = body[restore_replay_pos:fallback_pos]
    helper_replay_call = restore_replay_block.find("replayPersistedLiveToolCards({skipUnkeyedRestoredDuplicates:true});")
    assert reattach_pos != -1, "loadSession must keep the reconnect reattach branch"
    assert replay_fn != -1, "loadSession should extract live tool replay into a helper"
    assert restore_pos != -1, "loadSession must still execute restoreLiveTurnHtmlForSession"
    assert reattach_pos > replay_fn, "live-tool replay helper must be defined before reattach branch"
    assert restore_pos > reattach_pos, "restore/fallback branch should be after reattach handling in INFLIGHT flow"
    assert restore_replay_pos != -1, "restored live turns must explicitly replay tools on reconnect"
    assert helper_replay_call != -1, "replay helper must be executed so reconnect can repopulate tool cards"
    assert replay_fn < restore_replay_pos < fallback_pos, "restore+reconnect replay should run before fallback"
    assert restore_replay_block.strip().startswith("if(restoredLiveTurn&&didReconnect){")
    assert (
        "if(restoredLiveTurn&&didReconnect){"
        "replayPersistedLiveToolCards({skipUnkeyedRestoredDuplicates:true});"
        "}"
    ) in re.sub(r"\s+", "", restore_replay_block)


def test_restore_succeeded_reconnect_skips_unkeyed_restored_tool_duplicates():
    """Restored snapshots can already contain legacy tool rows without live tids.

    Replaying an unkeyed persisted tool over that restored DOM would append a
    duplicate, so the restore-success reconnect path should only replay unkeyed
    tools when the restored turn has no visible tool rows to preserve.
    """
    body = _function_body(SESSIONS_JS, "loadSession")
    replay_fn = body.find("const replayPersistedLiveToolCards=(opts)=>{")
    restore_replay_pos = body.find("if(restoredLiveTurn&&didReconnect){")
    fallback_pos = body.find("if(!restoredLiveTurn){", restore_replay_pos)
    assert replay_fn != -1, "loadSession should keep replay options on the helper"
    assert "const liveToolReplayId=(tc)=>" in body
    assert "tc.tid||tc.id||tc.tool_call_id||tc.tool_use_id||tc.call_id" in body
    helper_block = body[replay_fn:restore_replay_pos]
    assert "skipUnkeyedRestoredDuplicates" in helper_block
    assert "restoredLiveTurn.querySelector('.tool-card-row')" in helper_block
    assert "hasRestoredLiveToolRows&&!liveToolReplayId(tc)" in helper_block
    restore_block = body[restore_replay_pos:fallback_pos]
    assert "replayPersistedLiveToolCards({skipUnkeyedRestoredDuplicates:true});" in restore_block
    refresh_pos = body.find("_deferWorkspaceRefreshForSession(sid);", fallback_pos)
    assert refresh_pos != -1, "fallback path should still schedule workspace refresh after first paint"
    assert "replayPersistedLiveToolCards();" in body[fallback_pos:refresh_pos]


def test_merge_inflight_tail_preserves_all_segmented_live_progress():
    """The reattach merge must keep every projected live progress segment.

    _projectInflightMessagesForActivityBursts() can split one live assistant
    accumulator into multiple _live messages.  If the merge starts at the last
    _live segment, the earlier process-text anchors disappear and Activity
    groups whose burst ids point to those anchors pile up at the bottom.
    """
    assert NODE, "node not on PATH"
    helper_start = SESSIONS_JS.index("function _currentTailUserMessage")
    fn_start = SESSIONS_JS.index("function _mergeInflightTailMessages")
    fn_end = SESSIONS_JS.index("// Load older messages", fn_start)
    tail_user_helpers = SESSIONS_JS[helper_start:fn_start]
    merge_fn = SESSIONS_JS[fn_start:fn_end]
    script = f"""
const assert = require('assert');
function _messageComparableText(m) {{ return String((m&&m.content)||'').trim(); }}
function _sameTranscriptMessage(a,b) {{
  return !!(a&&b&&a.role===b.role&&_messageComparableText(a)===_messageComparableText(b));
}}
{tail_user_helpers}
{merge_fn}
const base = [{{role:'user', content:'go'}}];
const inflight = [
  {{role:'user', content:'go'}},
  {{role:'assistant', _live:true, content:'first progress', _activityBurstId:1}},
  {{role:'assistant', _live:true, content:'second progress', _activityBurstId:2}},
  {{role:'assistant', _live:true, content:'third progress', _activityBurstId:3}},
];
const merged = _mergeInflightTailMessages(base, inflight);
assert.deepStrictEqual(
  merged.filter(m => m.role === 'assistant').map(m => m.content),
  ['first progress', 'second progress', 'third progress']
);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_load_session_does_not_advance_replay_cursor_from_session_journal_summary():
    body = _function_body(SESSIONS_JS, "loadSession")
    assert "INFLIGHT[sid].lastRunJournalSeq=journalSeq;" not in body
    assert "const journalSeq=_runJournalSeqFromSession(S.session);" not in body
    assert "function _runJournalSeqFromSession" not in SESSIONS_JS


def test_session_switch_reattach_discards_tail_cache_for_full_journal_replay():
    close_body = _function_body(MESSAGES_JS, "closeLiveStream")
    load_body = _function_body(SESSIONS_JS, "loadSession")
    compact_body = _function_body(UI_JS, "_compactInflightState")

    assert "INFLIGHT[sessionId].journalReplayFromStart=true" in close_body
    assert "journalReplayFromStart:true" in close_body
    assert "journalReplayFromStart:!!state.journalReplayFromStart" in compact_body
    assert "journalReplayFromStart:!!stored.journalReplayFromStart" in load_body
    assert "delete INFLIGHT[sid]" in load_body
    assert "clearInflightState(sid)" in load_body


def test_load_session_discards_cursor_only_inflight_before_reattach():
    """A cursor-only INFLIGHT cache must not skip historical journal replay.

    Real active sessions can have an empty sidecar transcript while the durable
    run journal has the full prose/tool timeline. If the browser kept only a
    lastRunJournalSeq cursor but lost visible INFLIGHT content, reattaching from
    that cursor makes the session look blank after switching away and back.
    """
    load_body = _function_body(SESSIONS_JS, "loadSession")
    helper_start = SESSIONS_JS.index("function _inflightHasVisibleLiveState")
    helper_body = SESSIONS_JS[
        helper_start : SESSIONS_JS.index("function _rememberRenderedSessionSnapshot", helper_start)
    ]

    assert "function _inflightHasVisibleLiveState" in SESSIONS_JS
    assert "lastAssistantText" in helper_body
    assert "lastReasoningText" in helper_body
    assert "liveTurnHtml" in helper_body
    assert "toolCalls" in helper_body
    assert "activityBurstAnchors" in helper_body
    assert "msg.role !== 'assistant'" in helper_body

    compact_load = re.sub(r"\s+", "", load_body)
    guard = "if(activeStreamId&&INFLIGHT[sid]&&!_inflightHasVisibleLiveState(INFLIGHT[sid]))"
    assert guard in compact_load
    guard_pos = compact_load.find(guard)
    # rfind: anchor on the Phase-2 restore branch, not #3899's earlier idle-reset
    # if(INFLIGHT[sid]){ block (which now precedes the guard).
    inflight_branch_pos = compact_load.rfind("if(INFLIGHT[sid]){")
    assert 0 <= guard_pos < inflight_branch_pos


def test_user_only_inflight_must_not_seed_nonzero_replay_floor():
    """#7640: a plain user row must not authorize a nonzero replay floor.

    After a mid-stream SSE drop in transparent mode the client re-attaches with
    `replay=1&after_seq=<cursor>`. When the cached INFLIGHT entry kept the
    optimistic user row plus `lastRunJournalSeq` but lost the live assistant
    projection, that cursor told the server to skip every journal event that
    rebuilds the message body: only the tail (often just `stream_end`) came back
    and the settled footer painted over a blank message until a manual reload.
    """
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_inflightCanSeedJournalReplay"),
            _function_decl(SESSIONS_JS, "_runJournalReplayFloorForInflight"),
            _function_decl(SESSIONS_JS, "_runJournalReplayEventIdForInflight"),
            """
const userOnly={
  messages:[{role:'user', content:'a very long ttft prompt'}],
  lastRunJournalSeq:206,
  lastRunJournalEventId:'stream-e75e:206',
};
assert.strictEqual(_inflightCanSeedJournalReplay(userOnly), false);
assert.strictEqual(_runJournalReplayFloorForInflight(userOnly), 0);
assert.strictEqual(_runJournalReplayEventIdForInflight(userOnly), '');
// The floor helper reports, it does not mutate the recovery object.
assert.strictEqual(userOnly.lastRunJournalSeq, 206);

// A user row with a populated but assistant-less transcript is still user-only.
assert.strictEqual(
  _runJournalReplayFloorForInflight({
    messages:[{role:'user', content:'hi'}, {role:'assistant', content:''}],
    lastRunJournalSeq:206,
  }),
  0
);
assert.strictEqual(
  _runJournalReplayFloorForInflight({
    messages:[{role:'user', content:'hi'}, {role:'assistant', content:'   '}],
    lastRunJournalSeq:206,
  }),
  0
);

// Positive inverse: any recoverable live output keeps the cursor.
const recovering=[
  {lastAssistantText:'partial answer'},
  {lastReasoningText:'thinking...'},
  {liveTurnHtml:'<div>projected turn</div>'},
  {toolCalls:[{name:'read_file'}]},
  {activityBurstAnchors:[{seq:12}]},
  {anchorActivityScene:{activity_rows:[{kind:'tool'}]}},
  {messages:[{role:'user', content:'p'}, {role:'assistant', content:'answer', _live:true}]},
];
for (const extra of recovering) {
  const state={messages:[{role:'user', content:'p'}], ...extra};
  state.lastRunJournalSeq=206;
  state.lastRunJournalEventId='stream-e75e:206';
  assert.strictEqual(
    _runJournalReplayFloorForInflight(state),
    206,
    'recoverable live output must keep the cursor: '+JSON.stringify(extra)
  );
  assert.strictEqual(_runJournalReplayEventIdForInflight(state), 'stream-e75e:206');
}

// #7651: an ESTABLISHED conversation copies the whole transcript, so the last
// assistant row is the previous turn's reply. Historical assistant content must
// never authorize the stale cursor that belongs to the still-running turn.
const established={
  messages:[
    {role:'user', content:'first question'},
    {role:'assistant', content:'the previous turn answer'},
    {role:'user', content:'current question'},
  ],
  lastRunJournalSeq:206,
  lastRunJournalEventId:'stream-e75e:206',
};
assert.strictEqual(
  _inflightCanSeedJournalReplay(established),
  false,
  'a historical assistant row must not seed the replay floor'
);
assert.strictEqual(_runJournalReplayFloorForInflight(established), 0);
assert.strictEqual(_runJournalReplayEventIdForInflight(established), '');

// Even after the latest user boundary, evidence must be LIVE output: a
// settled/non-live assistant row at the current position still yields zero.
assert.strictEqual(
  _runJournalReplayFloorForInflight({
    messages:[
      {role:'user', content:'current question'},
      {role:'assistant', content:'settled reply without _live'},
    ],
    lastRunJournalSeq:206,
  }),
  0
);

// Degenerate inputs must stay on the zero floor.
assert.strictEqual(_runJournalReplayFloorForInflight(null), 0);
assert.strictEqual(_runJournalReplayFloorForInflight({}), 0);
assert.strictEqual(_runJournalReplayFloorForInflight({lastRunJournalSeq:206, messages:[]}), 0);
assert.strictEqual(
  _runJournalReplayFloorForInflight({lastAssistantText:'partial', lastRunJournalSeq:-4}),
  0
);
assert.strictEqual(_runJournalReplayEventIdForInflight({}), '');
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_reattach_discards_replay_cursor_without_live_assistant_state():
    """#7640: validate the recovery object immediately before reattach.

    Trusting the object's existence (rather than its contents) is what let a
    cursor-only cache reach the wire as a replay floor. Reattach now drops the
    cursor so the journal replays from zero, which is the path a manual reload
    already proves out, while a cache that still holds live assistant output
    keeps its cursor and avoids re-rendering the whole journal.
    """
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_inflightCanSeedJournalReplay"),
            _function_decl(SESSIONS_JS, "_runJournalReplayFloorForInflight"),
            _function_decl(SESSIONS_JS, "_normalizeInflightReplayCursorForReattach"),
            """
const cursorOnly={
  streamId:'stream-e75e',
  reattach:true,
  messages:[{role:'user', content:'a very long ttft prompt'}],
  lastRunJournalSeq:206,
  lastRunJournalEventId:'stream-e75e:206',
};
assert.strictEqual(
  _normalizeInflightReplayCursorForReattach(cursorOnly),
  cursorOnly,
  'must return the same object so the caller keeps mutating the live cache'
);
assert.strictEqual(cursorOnly.lastRunJournalSeq, 0);
assert.strictEqual(cursorOnly.lastRunJournalEventId, '');
assert.strictEqual(_runJournalReplayFloorForInflight(cursorOnly), 0);
assert.strictEqual(
  cursorOnly.messages.length,
  1,
  'the optimistic user row must survive so pending dedupe still works'
);

const recovering={
  streamId:'stream-e75e',
  reattach:true,
  messages:[{role:'user', content:'p'}],
  lastAssistantText:'partial answer',
  lastRunJournalSeq:206,
  lastRunJournalEventId:'stream-e75e:206',
};
_normalizeInflightReplayCursorForReattach(recovering);
assert.strictEqual(recovering.lastRunJournalSeq, 206);
assert.strictEqual(recovering.lastRunJournalEventId, 'stream-e75e:206');

// #7651: a historical assistant row must not protect the cursor either, or an
// established conversation settles with a blank body over a painted footer.
const established={
  streamId:'stream-e75e',
  reattach:true,
  messages:[
    {role:'user', content:'first question'},
    {role:'assistant', content:'the previous turn answer'},
    {role:'user', content:'current question'},
  ],
  lastRunJournalSeq:206,
  lastRunJournalEventId:'stream-e75e:206',
};
_normalizeInflightReplayCursorForReattach(established);
assert.strictEqual(established.lastRunJournalSeq, 0);
assert.strictEqual(established.lastRunJournalEventId, '');
assert.strictEqual(_runJournalReplayFloorForInflight(established), 0);
assert.strictEqual(
  established.messages.length,
  3,
  'the transcript must survive; only the cursor halves are dropped'
);

const noCursor={streamId:'stream-e75e', messages:[{role:'user', content:'p'}]};
_normalizeInflightReplayCursorForReattach(noCursor);
assert.strictEqual(noCursor.lastRunJournalSeq, undefined);
assert.strictEqual(_runJournalReplayFloorForInflight(noCursor), 0);

assert.strictEqual(_normalizeInflightReplayCursorForReattach(null), null);
assert.strictEqual(_normalizeInflightReplayCursorForReattach(undefined), undefined);
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_reattach_replay_params_from_a_cursor_only_cache_replay_from_zero():
    """#7640: end-to-end wire contract for a cursor-only reattach.

    Derives the replay params from the real floor helpers (node) and feeds them
    to the real server cursor parser. Tying both halves together matters because
    `api.routes._parse_run_journal_after_seq()` reads `after_event_id` BEFORE
    `after_seq`: a fix that zeroed only the seq would still resume at the stale
    event id and skip every journal event that rebuilds the message body.
    """
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_inflightCanSeedJournalReplay"),
            _function_decl(SESSIONS_JS, "_runJournalReplayFloorForInflight"),
            _function_decl(SESSIONS_JS, "_runJournalReplayEventIdForInflight"),
            """
const runId='stream-7640';
const userOnly={
  messages:[{role:'user', content:'a very long ttft prompt'}],
  lastRunJournalSeq:206,
  lastRunJournalEventId:runId+':205',
};
console.log(JSON.stringify({
  after_seq:String(_runJournalReplayFloorForInflight(userOnly)),
  after_event_id:String(_runJournalReplayEventIdForInflight(userOnly)||''),
}));
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    params = json.loads(result.stdout.strip().splitlines()[-1])

    # What the fixed client puts on the wire for a cache with no live projection.
    assert params == {"after_seq": "0", "after_event_id": ""}

    from api.routes import _parse_run_journal_after_seq

    run_id = "stream-7640"
    assert (
        _parse_run_journal_after_seq(
            {"after_seq": [params["after_seq"]], "after_event_id": [params["after_event_id"]]},
            run_id,
        )
        == 0
    )

    # Precedence proof: dropping the seq alone would still resume at the stale id.
    assert (
        _parse_run_journal_after_seq(
            {"after_seq": ["0"], "after_event_id": [f"{run_id}:205"]}, run_id
        )
        == 205
    )
    # ...and the pre-fix pair, for the record.
    assert (
        _parse_run_journal_after_seq(
            {"after_seq": ["206"], "after_event_id": [f"{run_id}:205"]}, run_id
        )
        == 205
    )


def test_attach_and_reattach_use_the_validated_replay_floor():
    """#7640 wiring guard: the validated floor is what reaches the wire.

    The behavioral coverage for the floor helpers lives in
    `test_user_only_inflight_must_not_seed_nonzero_replay_floor` and
    `test_reattach_discards_replay_cursor_without_live_assistant_state`; this
    test pins that `attachLiveStream()` and both `loadSession()` reattach paths
    actually go through them instead of reading the raw cursor field.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    init_pos = body.index("const _replayCursorInflight=")
    init_block = body[init_pos : body.index(";", body.index("let _lastRunJournalEventId=", init_pos))]
    assert "INFLIGHT[activeSid]" in init_block, "must still read the live cache"
    assert "_runJournalReplayFloorForInflight(_replayCursorInflight)" in init_block
    assert "_runJournalReplayEventIdForInflight(_replayCursorInflight)" in init_block
    assert "INFLIGHT[activeSid].lastRunJournalSeq" not in init_block, (
        "attachLiveStream must not read the raw cursor field anymore"
    )
    assert "INFLIGHT[activeSid].lastRunJournalEventId" not in init_block

    load_body = re.sub(r"\s+", "", _function_body(SESSIONS_JS, "loadSession"))
    assert load_body.count("_normalizeInflightReplayCursorForReattach(INFLIGHT[sid])") == 2, (
        "both reattach paths must re-validate the recovery object"
    )
    first = load_body.index("_normalizeInflightReplayCursorForReattach(INFLIGHT[sid])")
    first_attach = load_body.index("attachLiveStream(sid,activeStreamId", first)
    assert first < first_attach, "validation must run before the stream is attached"
    last = load_body.rindex("_normalizeInflightReplayCursorForReattach(INFLIGHT[sid])")
    last_attach = load_body.rindex("attachLiveStream(sid,activeStreamId", 0, last)
    assert last_attach < last


def test_live_recovery_prefers_newer_durable_run_journal_snapshot():
    """Recovery chooses by stream identity and durable journal progress."""
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_inflightHasVisibleLiveState"),
            _function_decl(SESSIONS_JS, "_selectLiveRecoveryInflight"),
            """
const local = {
  streamId:'stream-1',
  lastRunJournalSeq:3,
  lastAssistantText:'stale browser progress',
};
const server = {
  streamId:'stream-1',
  lastRunJournalSeq:5,
  lastAssistantText:'newer durable progress',
};
assert.strictEqual(
  _selectLiveRecoveryInflight(local, server, 'stream-1'),
  server
);
const newerLocal = {...local, lastRunJournalSeq:6};
assert.strictEqual(
  _selectLiveRecoveryInflight(newerLocal, server, 'stream-1'),
  newerLocal
);
const equalLocal = {...local, lastRunJournalSeq:5};
assert.strictEqual(
  _selectLiveRecoveryInflight(equalLocal, server, 'stream-1'),
  server
);
const localWithTodos = {
  ...local,
  todos:[{id:'todo-1', content:'live task', status:'in_progress'}],
  todoStateMeta:{ts:123},
};
const selectedWithTodos = _selectLiveRecoveryInflight(localWithTodos, server, 'stream-1');
assert.strictEqual(selectedWithTodos.lastAssistantText, server.lastAssistantText);
assert.deepStrictEqual(selectedWithTodos.todos, localWithTodos.todos);
assert.deepStrictEqual(selectedWithTodos.todoStateMeta, localWithTodos.todoStateMeta);
const localWithTodosWithoutMeta = {
  ...local,
  todos:[{id:'todo-2', content:'unscoped task', status:'pending'}],
  todoStateMeta:null,
};
const selectedWithoutTodoMeta = _selectLiveRecoveryInflight(localWithTodosWithoutMeta, server, 'stream-1');
assert.strictEqual(selectedWithoutTodoMeta, server);
assert.strictEqual(selectedWithoutTodoMeta.todos, undefined);
assert.strictEqual(selectedWithoutTodoMeta.todoStateMeta, undefined);
const oldStreamLocal = {...local, streamId:'stream-old', lastRunJournalSeq:99};
assert.strictEqual(
  _selectLiveRecoveryInflight(oldStreamLocal, server, 'stream-1'),
  server
);
const oldServer = {...server, streamId:'stream-old-server', lastRunJournalSeq:7};
assert.strictEqual(
  _selectLiveRecoveryInflight(oldStreamLocal, oldServer, 'stream-1'),
  null
);
const activeLocalWithOldServer = {...local, streamId:'stream-1', lastRunJournalSeq:99};
assert.strictEqual(
  _selectLiveRecoveryInflight(activeLocalWithOldServer, oldServer, 'stream-1'),
  activeLocalWithOldServer
);
const unidentifiedLocal = {...local};
delete unidentifiedLocal.streamId;
assert.strictEqual(
  _selectLiveRecoveryInflight(unidentifiedLocal, server, 'stream-1'),
  server
);
assert.strictEqual(_selectLiveRecoveryInflight(local, null, 'stream-1'), local);
assert.strictEqual(_selectLiveRecoveryInflight(null, server, 'stream-1'), server);
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_run_journal_recovery_persists_stream_scoped_event_cursor():
    """Hard reload must retain both halves of the run-aware replay cursor."""
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_serverLiveSnapshotToolId"),
            _function_decl(SESSIONS_JS, "_serverLiveSnapshotInflight"),
            """
const inflight = _serverLiveSnapshotInflight({
  stream_id:'stream-1',
  last_seq:7,
  last_event_id:'run-a:7',
  last_assistant_text:'durable progress',
}, []);
assert.strictEqual(inflight.streamId, 'stream-1');
assert.strictEqual(inflight.lastRunJournalSeq, 7);
assert.strictEqual(inflight.lastRunJournalEventId, 'run-a:7');
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr

    load_body = _function_body(SESSIONS_JS, "loadSession")
    attach_body = _function_body(MESSAGES_JS, "attachLiveStream")
    close_body = _function_body(MESSAGES_JS, "closeLiveStream")
    compact_body = _function_body(UI_JS, "_compactInflightState")
    assert "streamId:String(stored.streamId||'')" in load_body
    assert "stored.streamId||activeStreamId" not in load_body
    assert "lastRunJournalEventId:String(stored.lastRunJournalEventId||'')" in load_body
    assert "lastRunJournalEventId:state.lastRunJournalEventId||''" in compact_body
    assert "inflight.lastRunJournalEventId||''" in attach_body
    # #7640: the cursor's event id is gated by the same validation as the seq —
    # reading the raw field here let a cursor outlive its assistant projection.
    assert "_runJournalReplayEventIdForInflight(_replayCursorInflight)" in attach_body
    assert "INFLIGHT[activeSid]&&INFLIGHT[activeSid].lastRunJournalEventId" not in attach_body
    assert "inflight.lastRunJournalEventId=raw" in attach_body
    assert "INFLIGHT[activeSid].streamId=streamId" in attach_body
    assert "INFLIGHT[activeSid].lastRunJournalEventId=''" in attach_body
    assert "lastRunJournalEventId:INFLIGHT[sessionId].lastRunJournalEventId||''" in close_body


def test_equal_seq_recovery_preserves_full_durable_tool_args(monkeypatch):
    """Durable-wins recovery must not downgrade browser-visible tool details."""
    assert NODE, "node not on PATH"
    from api import routes

    stream_id = "stream-long-tool-args"
    long_command = "python -c " + repr("print('x')\n" * 24)
    complete_only_command = "bash -lc " + repr("echo complete-only && " * 16)
    completion_enriched_command = "python -c " + repr("print('completion')\n" * 16)
    events = [
        {
            "event": "tool",
            "seq": 1,
            "event_id": f"{stream_id}:1",
            "created_at": 1.0,
            "payload": {
                "name": "terminal",
                "tid": "call-started",
                "args": {"command": long_command},
            },
        },
        {
            "event": "tool_complete",
            "seq": 2,
            "event_id": f"{stream_id}:2",
            "created_at": 2.0,
            "payload": {
                "name": "terminal",
                "tid": "call-started",
                "preview": "started complete",
            },
        },
        {
            "event": "tool_complete",
            "seq": 3,
            "event_id": f"{stream_id}:3",
            "created_at": 3.0,
            "payload": {
                "name": "terminal",
                "tid": "call-complete-only",
                "args": {"command": complete_only_command},
                "preview": "complete-only complete",
            },
        },
        {
            "event": "tool",
            "seq": 4,
            "event_id": f"{stream_id}:4",
            "created_at": 4.0,
            "payload": {
                "name": "terminal",
                "tid": "call-completion-enriched",
                "args": {"command": "partial"},
            },
        },
        {
            "event": "tool_complete",
            "seq": 5,
            "event_id": f"{stream_id}:5",
            "created_at": 5.0,
            "payload": {
                "name": "terminal",
                "tid": "call-completion-enriched",
                "args": {"command": completion_enriched_command},
                "preview": "completion-enriched complete",
            },
        },
    ]

    monkeypatch.setattr(
        routes,
        "find_run_summary",
        lambda sid: {
            "session_id": "session-1",
            "run_id": sid,
            "last_seq": 5,
            "last_event_id": f"{sid}:5",
        }
        if sid == stream_id
        else None,
    )
    monkeypatch.setattr(
        routes,
        "read_run_events",
        lambda session_id, run_id: {"events": events}
        if session_id == "session-1" and run_id == stream_id
        else {"events": []},
    )

    snapshot = routes._run_journal_live_snapshot(stream_id)
    assert snapshot is not None
    assert snapshot["tool_calls"][0]["args"]["command"] == long_command
    assert snapshot["tool_calls"][1]["args"]["command"] == complete_only_command
    assert snapshot["tool_calls"][2]["args"]["command"] == completion_enriched_command
    tool_rows = [
        row
        for row in snapshot["anchor_activity_scene"]["activity_rows"]
        if row.get("role") == "tool"
    ]
    assert tool_rows[0]["tool"]["args"]["command"] == long_command
    assert tool_rows[1]["tool"]["args"]["command"] == complete_only_command
    assert tool_rows[2]["tool"]["args"]["command"] == completion_enriched_command
    assert tool_rows[0]["payload"]["args"]["command"] == long_command
    assert tool_rows[1]["payload"]["args"]["command"] == complete_only_command
    assert tool_rows[2]["payload"]["args"]["command"] == completion_enriched_command

    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_serverLiveSnapshotToolId"),
            _function_decl(SESSIONS_JS, "_serverLiveSnapshotInflight"),
            _function_decl(SESSIONS_JS, "_inflightHasVisibleLiveState"),
            _function_decl(SESSIONS_JS, "_selectLiveRecoveryInflight"),
            f"const snapshot={json.dumps(snapshot)};",
            f"const longCommand={json.dumps(long_command)};",
            f"const completionEnrichedCommand={json.dumps(completion_enriched_command)};",
            f"const streamId={json.dumps(stream_id)};",
            """
const serverInflight = _serverLiveSnapshotInflight(snapshot, []);
assert.strictEqual(serverInflight.streamId, streamId);
assert.strictEqual(serverInflight.lastRunJournalSeq, 5);
assert.strictEqual(serverInflight.toolCalls[0].args.command, longCommand);
assert.strictEqual(serverInflight.toolCalls[2].args.command, completionEnrichedCommand);
const localInflight = {
  streamId,
  lastRunJournalSeq: serverInflight.lastRunJournalSeq,
  lastAssistantText: 'local equal-seq progress',
  toolCalls: [{
    name: 'terminal',
    tid: 'call-started',
    args: {command: 'local has a different full command'},
  }],
};
const selected = _selectLiveRecoveryInflight(localInflight, serverInflight, streamId);
assert.strictEqual(selected, serverInflight);
assert.strictEqual(selected.lastRunJournalSeq, localInflight.lastRunJournalSeq);
assert.strictEqual(selected.toolCalls[0].args.command, longCommand);
assert.strictEqual(selected.toolCalls[2].args.command, completionEnrichedCommand);
assert.ok(selected.toolCalls[0].args.command.length > 120);
assert.ok(!selected.toolCalls[0].args.command.endsWith('...'));
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_projected_runtime_snapshot_restores_visible_scene_without_duplicate_tool_fallback():
    """The HTTP projection may omit duplicate messages/tool_calls only when the
    Anchor scene still makes the recovered inflight state visibly meaningful."""
    assert NODE, "node not on PATH"
    from api import routes

    repeated = "tool output" * 100
    snapshot = {
        "stream_id": "stream-projected",
        "last_seq": 9,
        "last_event_id": "stream-projected:9",
        "messages": [{"role": "assistant", "content": "progress", "_live": True, "_ts": 1234.5}],
        "last_assistant_text": "progress",
        "last_reasoning_text": "",
        "tool_calls": [{"name": "terminal", "tid": "call-1", "snippet": repeated}],
        "anchor_activity_scene": {
            "version": "activity_scene_v1",
            "identity": {"session_id": "session-1", "stream_id": "stream-projected", "run_id": "run-1"},
            "activity_rows": [{
                "row_id": "tool:call-1:0",
                "local_id": "call-1",
                "kind": "tool_completed",
                "role": "tool",
                "source_event_type": "tool_complete",
                "status": "completed",
                "tool_call_id": "call-1",
                "tool": {"id": "call-1", "name": "terminal", "snippet": repeated, "done": True},
            }],
        },
    }
    projected = routes._runtime_journal_snapshot_for_session_payload(snapshot)

    script = "\n".join([
        "const assert=require('assert');",
        _function_decl(SESSIONS_JS, "_serverLiveSnapshotToolId"),
        _function_decl(SESSIONS_JS, "_serverLiveSnapshotInflight"),
        _function_decl(SESSIONS_JS, "_inflightHasVisibleLiveState"),
        f"const snapshot={json.dumps(projected)};",
        "const recovered=_serverLiveSnapshotInflight(snapshot,[]);",
        "assert.strictEqual(recovered.streamId,'stream-projected');",
        "assert.strictEqual(recovered.toolCalls.length,1);",
        "assert.strictEqual(recovered.toolCalls[0].snippet.length>0,true);",
        "assert.strictEqual(recovered.messages.length,1);",
        "assert.strictEqual(recovered.messages[0].content,'progress');",
        "assert.strictEqual(recovered.messages[0]._ts,1234.5);",
        "assert.strictEqual(recovered.anchorActivityScene.activity_rows.length,1);",
        "assert.strictEqual(recovered.anchorActivityScene.activity_rows[0].tool.snippet.length>0,true);",
        "assert.strictEqual(_inflightHasVisibleLiveState(recovered),true);",
    ])
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_runtime_journal_scene_fallback_ignores_foreign_stream_snapshots():
    """A stale Anchor scene must not render under the current stream owner."""
    assert NODE, "node not on PATH"
    script = "\n".join(
        [
            "const assert=require('assert');",
            _function_decl(SESSIONS_JS, "_anchorActivitySceneStreamId"),
            _function_decl(SESSIONS_JS, "_anchorActivitySceneMatchesStream"),
            _function_decl(SESSIONS_JS, "_runtimeJournalAnchorActivitySceneForSession"),
            """
const activeScene = {
  version:'activity_scene_v1',
  identity:{stream_id:'stream-1'},
  activity_rows:[{role:'tool'}],
};
const oldScene = {
  version:'activity_scene_v1',
  identity:{stream_id:'stream-old'},
  activity_rows:[{role:'tool'}],
};
globalThis.INFLIGHT = {sid:{anchorActivityScene:oldScene}};
globalThis.S = {session:{runtime_journal_snapshot:{anchor_activity_scene:activeScene}}};
assert.strictEqual(
  _runtimeJournalAnchorActivitySceneForSession('sid', 'stream-1'),
  activeScene
);
globalThis.S = {session:{runtime_journal_snapshot:{anchor_activity_scene:oldScene}}};
assert.strictEqual(
  _runtimeJournalAnchorActivitySceneForSession('sid', 'stream-1'),
  null
);
globalThis.INFLIGHT = {sid:{anchorActivityScene:activeScene}};
assert.strictEqual(
  _runtimeJournalAnchorActivitySceneForSession('sid', 'stream-1'),
  activeScene
);
""",
        ]
    )
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_reconnect_prefers_trimmed_live_message_over_stale_full_assistant_cache():
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    live_msg_pos = body.find("const _liveInflightAssistant")
    last_text_pos = body.find("const _lastLiveAssistant")
    assert live_msg_pos != -1 and last_text_pos != -1
    assert live_msg_pos < last_text_pos
    assistant_block = body[last_text_pos:body.find("const _lastLiveReasoning", last_text_pos)]
    assert "_liveInflightAssistant.content" in assistant_block
    assert "_fullInflightAssistant" in assistant_block
    assert "lastAssistantText" in body[live_msg_pos:last_text_pos]


def test_reconnect_uses_full_accumulator_when_live_tail_is_segmented():
    """When reattach projection splits the live assistant into multiple
    visible process-text segments, reconnect must resume from the full
    accumulator instead of the last segment.

    Otherwise the next syncInflightAssistantMessage() write truncates
    lastAssistantText to only the latest visible segment, so earlier process
    text anchors disappear on the next session switch and Activity groups fall
    back to the end of the turn.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    helper_pos = body.find("const _liveInflightAssistantMessages")
    last_text_pos = body.find("const _lastLiveAssistant")
    assert helper_pos != -1, (
        "attachLiveStream() should collect all live assistant segments before "
        "choosing reconnect text"
    )
    assert helper_pos < last_text_pos
    assistant_block = body[last_text_pos:body.find("const _lastLiveReasoning", last_text_pos)]
    assert "_liveInflightAssistantMessages.length>1" in assistant_block.replace(" ", "")
    assert "_fullInflightAssistant" in assistant_block
    assert "lastAssistantText" in body[helper_pos:last_text_pos]


def test_reconnect_seeds_segment_start_from_last_burst_anchor():
    """On reattach, segmentStart must align with the last burst anchor's textEnd.

    Without this, _doRender at segmentStart===0 uses the full visible text as
    displayText, so the smd parser (after _smdReconnect clears assistantBody)
    rewrites the entire accumulated text into the first live assistant segment.
    The per-burst segments rendered by _projectInflightMessagesForActivityBursts
    are left stale, Activity groups end up visually marooned among duplicate
    text, and the user sees Activity cards pile up at the tail of the turn.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    seg_start_pos = body.find("let segmentStart=(()=>{")
    assert seg_start_pos != -1, (
        "segmentStart must be initialized via a reconnect-aware IIFE that reads "
        "INFLIGHT.activityBurstAnchors so the smd parser rewrites only the "
        "tail-burst segment, not the full text."
    )
    seg_end_pos = body.find("})();", seg_start_pos)
    assert seg_end_pos != -1, "segmentStart IIFE must close with })();"
    seg_block = body[seg_start_pos:seg_end_pos]
    assert "activityBurstAnchors" in seg_block
    assert "reconnecting" in seg_block, "segmentStart should only shift when reconnecting"
    assert "textEnd" in seg_block


def test_ensure_assistant_row_reattaches_to_last_live_segment():
    """ensureAssistantRow must pick the LAST live segment, not the first.

    After session-switch reattach, the projected DOM holds one
    [data-live-assistant="1"] per recorded burst anchor plus a tail.  New
    tokens belong to the tail segment.  querySelector returns the first
    match, which would funnel all post-reattach tokens into segment 1,
    leaving the per-burst segments stale and Activity anchors visually
    detached.
    """
    body = _function_body(MESSAGES_JS, "ensureAssistantRow")
    assert "querySelectorAll('[data-live-assistant=\"1\"]')" in body, (
        "must enumerate every live segment so the tail can be selected"
    )
    # Sanity: still has the fresh-segment guard so post-tool turns don't
    # reuse the previous text segment that sits above the new tool card.
    assert "if(!_freshSegment)" in body
    # The selected segment must be the last entry, not the first.
    assert "liveSegments[liveSegments.length-1]" in body


def test_reconnect_without_tail_forces_fresh_segment_after_activity():
    """If reconnect resumes at the last recorded boundary, no tail segment exists.

    The next token should create a new segment after the previous Activity group
    instead of reusing the last burst's text segment above that Activity.
    """
    body = _function_body(MESSAGES_JS, "attachLiveStream")
    fresh_pos = body.find("let _freshSegment=")
    seg_pos = body.find("let segmentStart=(()=>{")
    assert seg_pos != -1 and fresh_pos != -1
    assert seg_pos < fresh_pos
    fresh_line = body[fresh_pos:body.find(";", fresh_pos)]
    assert "reconnecting" in fresh_line
    assert "segmentStart>0" in fresh_line
    assert "segmentStart>=String(assistantText||'').length" in fresh_line


def test_merge_inflight_dedup_skips_completed_assistant_to_find_last_user():
    """When base ends with a completed assistant, the inflight user message
    must dedup against the last real user message, not stop at the assistant.

    Regression for #6649: the reverse scan in _mergeInflightTailMessages
    previously returned false when it hit a non-live assistant, treating
    the inflight user as a new turn. It should continue past the completed
    assistant to find and dedup the real last user message.

    The completed assistant is now KEPT in the base through the dedup/merge
    check (greptile P2): the previous revision dropped it before the merge,
    so the completed-assistant shape — exactly what loadSession hits after a
    lost `done` event — was never exercised.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Case 1: INFLIGHT recovery path — base ends with a completed assistant and
// the completed assistant REMAINS in the base through the merge (no drop).
// base = [user:q, assistant:ans]   inflight = [user:q, live assistant(same text)]
// expected: 1 user row (the reverse scan dedups past the assistant); the
// completed assistant survives as the single assistant row.
let base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'answer'}},
];
let inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'answer'}},
];
let merged = _mergeInflightTailMessages(base, inflight);
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 1,
  'Completed assistant in base: dedup must still find the last user: expected 1 user, got ' + users.length);
let assistants = merged.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 1,
  'Completed assistant must remain the single assistant row: ' + JSON.stringify(assistants.map(a => a.content)));
assert.strictEqual(assistants[0].content, 'answer');
assert.strictEqual(assistants[0]._live, undefined);

// Case 2: multi-turn base through the BARE merge helper.
// The ownership gate lives in _prepareRunningLiveTail; this isolated helper
// does not infer that a settled answer supersedes a divergent live row.
// base = [u1, a1, u2, a2]   inflight = [u2, live assistant]
// expected: u2 deduped against base's last user; both completed assistants
// survive; the unmarked divergent live row is appended. The full recovery
// path's prepare -> drop -> merge behavior is covered below.
base = [
  {{role:'user', content:'first'}},
  {{role:'assistant', content:'first answer'}},
  {{role:'user', content:'second'}},
  {{role:'assistant', content:'second answer'}},
];
inflight = [
  {{role:'user', content:'second'}},
  {{role:'assistant', _live:true, content:'second answer live'}},
];
merged = _mergeInflightTailMessages(base, inflight);
users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 2,
  'Multi-turn: should keep both user messages, got ' + users.length);
let lastUser = users[users.length - 1];
assert.strictEqual(lastUser.content, 'second',
  'Last user should be "second", not "first"');
assistants = merged.filter(m => m.role === 'assistant');
assert.ok(assistants.some(a => a.content === 'second answer' && !a._live),
  'Completed assistant for the second turn must remain in the base through the merge');
assert.ok(assistants.some(a => a._live && a.content === 'second answer live'),
  'Divergent live text stays as an appended row when no settled text supersedes it');

// Case 3: genuinely new different prompt is preserved
base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'answer'}},
];
inflight = [
  {{role:'user', content:'hello again'}},
  {{role:'assistant', _live:true, content:'new answer'}},
];
merged = _mergeInflightTailMessages(base, inflight);
users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 2,
  'New different prompt should be preserved: expected 2 users, got ' + users.length);
assert.strictEqual(users[1].content, 'hello again',
  'Second user should be the new prompt');

// Case 4: identical text but distinct turn identity must not dedup
// This is the bug scenario from #6649 reviewer: same user text across
// two real turns should remain as two user rows after drop+merge.
let base4 = [
  {{role:'user', content:'hello', timestamp:1000, id:'msg-1'}},
  {{role:'assistant', content:'answer'}},
];
let inflight4 = [
  {{role:'user', content:'hello', timestamp:2000, id:'msg-2'}},
  {{role:'assistant', _live:true, content:'answer live'}},
];
base4 = _dropCurrentTurnAssistantMessages(base4);
let merged4 = _mergeInflightTailMessages(base4, inflight4);
let users4 = merged4.filter(m => m.role === 'user');
assert.strictEqual(users4.length, 2,
  'Distinct identical prompts must not dedup: expected 2 users, got ' + users4.length);
assert.strictEqual(users4[1].id, 'msg-2',
  'Second user should preserve its message id');
assert.strictEqual(users4[1].timestamp, 2000,
  'Second user should preserve its timestamp');

// Case 5: identical text, no stable identity — fall back to text dedup.
// Without id/timestamp the messages are indistinguishable, so one row is correct.
let base5 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'answer'}},
];
let inflight5 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'answer live'}},
];
base5 = _dropCurrentTurnAssistantMessages(base5);
let merged5 = _mergeInflightTailMessages(base5, inflight5);
let users5 = merged5.filter(m => m.role === 'user');
assert.strictEqual(users5.length, 1,
  'Text-only duplicate should still dedup when no identity is available: expected 1 user, got ' + users5.length);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_timestamp_sync_after_start_dedupes_same_turn_user():
    """When /api/chat/start returns pending_started_at, the optimistic user
    row's _ts must be synchronised to that server stamp so that
    _sameTranscriptMessage matches it against the persisted user row.

    Regression for #6649 round 3: without sync, the optimistic _ts
    (client Date.now) and persisted timestamp (server started_at) differ
    by network delay, and the strict-timestamp branch prevents text
    fallback, re-introducing the duplicate.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Simulate the real send path:
// 1. Client creates optimistic row with _ts = clientTime (e.g. 1000.0)
// 2. Server returns pending_started_at = serverTime (e.g. 1000.2)
// 3. After sync: userMsg._ts = 1000.2 (matches persisted timestamp)

// Before sync: timestamps differ -> _sameTranscriptMessage returns false
let persistedUser = {{role:'user', content:'hello', timestamp:1000.2}};
let optimisticBefore = {{role:'user', content:'hello', _ts:1000.0}};
let matchBefore = _sameTranscriptMessage(persistedUser, optimisticBefore);
assert.strictEqual(matchBefore, false,
  'Before sync: different timestamps should NOT match (strict branch)');

// After sync: timestamps equal -> _sameTranscriptMessage returns true
let optimisticAfter = {{role:'user', content:'hello', _ts:1000.2}};
let matchAfter = _sameTranscriptMessage(persistedUser, optimisticAfter);
assert.strictEqual(matchAfter, true,
  'After sync: equal timestamps should match (same turn)');

// Full merge scenario: base has [user, completed assistant],
// inflight has [user (synced), live assistant] -> should dedup to 1 user
let base = [
  {{role:'user', content:'hello', timestamp:1000.2}},
  {{role:'assistant', content:'answer'}},
];
let inflight = [
  {{role:'user', content:'hello', _ts:1000.2}},
  {{role:'assistant', _live:true, content:'answer live'}},
];
base = _dropCurrentTurnAssistantMessages(base);
let merged = _mergeInflightTailMessages(base, inflight);
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 1,
  'After sync+merge: expected 1 user (deduped), got ' + users.length);

// Without sync: timestamps differ -> 2 users (bug scenario)
let baseBug = [
  {{role:'user', content:'hello', timestamp:1000.2}},
  {{role:'assistant', content:'answer'}},
];
let inflightBug = [
  {{role:'user', content:'hello', _ts:1000.0}},
  {{role:'assistant', _live:true, content:'answer live'}},
];
baseBug = _dropCurrentTurnAssistantMessages(baseBug);
let mergedBug = _mergeInflightTailMessages(baseBug, inflightBug);
let usersBug = mergedBug.filter(m => m.role === 'user');
assert.strictEqual(usersBug.length, 2,
  'Without sync: expected 2 users (bug), got ' + usersBug.length);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_message_js_syncs_user_msg_ts_to_server_stamp():
    """Real send(): the optimistic user row's _ts must become the server stamp.

    Drives the shipped send() against a stubbed /api/chat/start response that
    carries pending_started_at, then reads the user row from S.messages — the
    row the pane renders. Regression for #6649 round 3: without the sync the
    optimistic _ts (client Date.now) and the persisted timestamp (server
    started_at) differ by network delay, the strict-timestamp branch refuses to
    match them, and the duplicate user row returns.
    """
    server_stamp = 1000.25
    result = _run_send_in_vm(
        {"stream_id": "st-1", "session_id": "sid-1", "pending_started_at": server_stamp}
    )
    users = result["users"]
    assert len(users) == 1, f"expected one optimistic user row, got {users!r}"
    assert users[0]["content"] == "hello there", users
    assert users[0]["_ts"] == server_stamp, (
        "send() did not sync the optimistic user row's _ts to the server "
        f"pending_started_at: row={users!r} expected {server_stamp}"
    )
    assert result["session_stamp"] == server_stamp, (
        "send() did not adopt the server pending_started_at on S.session: "
        f"{result['session_stamp']!r}"
    )


def test_load_session_keeps_completed_assistant_when_live_tail_not_prepared():
    """Real loadSession(): a completed assistant row must survive when the live
    tail cannot take it over (drop-and-replace, never drop-then-maybe-empty).

    Regression for #6649 round 4: loadSession used to drop the settled
    assistant unconditionally. These cases drive the shipped loadSession(sid)
    over the persisted + INFLIGHT shapes and read S.messages — the restored
    transcript rows.
    """
    session = {
        "session_id": "s1",
        "active_stream_id": "stream-1",
        "pending_started_at": 100,
        "pending_user_message": "hello",
        "tool_calls": [],
        "last_usage": {},
        "message_count": 2,
    }

    # Case 1 — divergent live partial: _prepareRunningLiveTail returns false, so
    # the authoritative persisted answer must stay and the stale partial must
    # not replace it. An unconditional drop loses the answer entirely.
    diverged = _run_load_session_shape(
        {
            "session": session,
            "saved": [
                {"role": "user", "content": "hello", "timestamp": 100},
                {"role": "assistant", "content": "authoritative answer", "_ts": 101},
            ],
            "inflight": [
                {"role": "user", "content": "hello", "_ts": 100, "_pending": True},
                {"role": "assistant", "_live": True, "content": "stale live partial"},
            ],
            "stream_id": "stream-1",
            "offset": 0,
        }
    )
    assistants = [row for row in diverged["rows"] if row["role"] == "assistant"]
    assert [a["content"] for a in assistants] == ["authoritative answer"], (
        "loadSession dropped or replaced the completed assistant while the live "
        f"tail was not prepared: rows={diverged['rows']!r}"
    )
    assert all(not a["live"] for a in assistants), diverged["rows"]

    # Case 2 — nothing to take over (empty live row, empty persisted text):
    # _prepareRunningLiveTail returns false, so the settled row must survive.
    nothing = _run_load_session_shape(
        {
            "session": session,
            "saved": [
                {"role": "user", "content": "hello", "timestamp": 100},
                {"role": "assistant", "content": "", "_ts": 101},
            ],
            "inflight": [
                {"role": "user", "content": "hello", "_ts": 100, "_pending": True},
                {"role": "assistant", "_live": True, "content": ""},
            ],
            "stream_id": "stream-1",
            "offset": 0,
        }
    )
    assistants_none = [row for row in nothing["rows"] if row["role"] == "assistant"]
    assert len(assistants_none) == 1, (
        f"settled assistant lost when live tail is not prepared: rows={nothing['rows']!r}"
    )
    assert assistants_none[0]["ts"] == 101 and not assistants_none[0]["live"], (
        "the surviving row must be the persisted settled assistant, not an empty "
        f"live row: rows={nothing['rows']!r}"
    )

    # Case 3 — positive control: empty live row is backfilled from the persisted
    # current-turn text, so the live row may take over without losing the text.
    backfilled = _run_load_session_shape(
        {
            "session": session,
            "saved": [
                {"role": "user", "content": "hello", "timestamp": 100},
                {"role": "assistant", "content": "authoritative answer", "_ts": 101},
            ],
            "inflight": [
                {"role": "user", "content": "hello", "_ts": 100, "_pending": True},
                {"role": "assistant", "_live": True, "content": ""},
            ],
            "stream_id": "stream-1",
            "offset": 0,
        }
    )
    assistants_live = [row for row in backfilled["rows"] if row["role"] == "assistant"]
    assert [a["content"] for a in assistants_live] == ["authoritative answer"], (
        f"backfilled live tail lost the persisted answer: rows={backfilled['rows']!r}"
    )


def test_gateway_user_msg_timestamp_uses_pending_started_at():
    """The Gateway user row must carry the captured turn-start timestamp.

    Drive the real authority capture and materializer. A fresh wall-clock
    stamp would diverge from the browser's server-issued pending_started_at
    and break same-turn recovery matching.
    """
    from types import SimpleNamespace

    from api.streaming import _active_turn_authority, _materialize_active_turn_user

    session = SimpleNamespace(
        session_id="s1",
        pending_user_message="hello",
        pending_started_at=1000.25,
        pending_user_source="webui",
        pending_attachments=[],
        messages=[],
    )
    identity = _active_turn_authority(session, "stream-1", "fallback")
    assert identity["timestamp"] == 1000.25, identity
    row = _materialize_active_turn_user(identity, "fallback", "webui")
    assert row["role"] == "user", row
    assert row["content"] == "hello", row
    assert row["timestamp"] == 1000.25, row


def test_same_transcript_message_requires_text_match_on_equal_timestamp():
    """Review finding #3 (timestamp-only over-match): two genuinely different
    user messages submitted in the same millisecond must NOT dedup on
    timestamp equality alone. Normalized user-text equality is required IN
    ADDITION to timestamp equality.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}
// Same timestamp, DIFFERENT text -> must NOT match (review finding #3)
let a = {{role:'user', content:'hello', timestamp:1000.0}};
let b = {{role:'user', content:'world', timestamp:1000.0}};
assert.strictEqual(_sameTranscriptMessage(a, b), false,
  'Same-millisecond different messages must not dedup');

// Same timestamp, SAME text -> still matches (normalized user text equal)
let c = {{role:'user', content:'  Hello  ', timestamp:1000.0}};
let d = {{role:'user', content:'Hello', timestamp:1000.0}};
assert.strictEqual(_sameTranscriptMessage(c, d), true,
  'Same timestamp + normalized-equal text should match');

// Different timestamps -> never matches on the strict branch
let e = {{role:'user', content:'hello', timestamp:1000.0}};
let f = {{role:'user', content:'hello', timestamp:1000.5}};
assert.strictEqual(_sameTranscriptMessage(e, f), false,
  'Different timestamps must not match on strict branch');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_message_js_ts_sync_moved_before_throwing_post_start_ui():
    """Real send(): the user-row _ts sync must already have happened when a
    post-start optional UI step throws.

    Review finding #4 (_ts sync swallowed): a later guarded step (here the
    localStorage.setItem inside the post-start UI step) throws a quota error.
    The step failure is swallowed by _runOptionalPostStartUiStep, but the user
    row must already carry the server stamp — otherwise the client keeps its
    old timestamp and the duplicate user row returns.
    """
    server_stamp = 1000.25
    result = _run_send_in_vm(
        {
            "stream_id": "st-1",
            "session_id": "sid-1",
            "pending_started_at": server_stamp,
            "effective_model": "m2",
        },
        throw_local_storage=True,
    )
    assert any("post-start ui/bookkeeping" in warn for warn in result["warns"]), (
        "the throwing post-start UI step never ran, so this case proves "
        f"nothing: warns={result['warns']!r}"
    )
    users = result["users"]
    assert len(users) == 1, f"expected one optimistic user row, got {users!r}"
    assert users[0]["_ts"] == server_stamp, (
        "a throwing post-start UI step swallowed the user-row _ts sync: "
        f"row={users[0]!r} expected {server_stamp}"
    )


def test_post_start_ts_write_is_scoped_to_active_session():
    """Real send(): a late start response must not stamp the newly viewed session.

    The stubbed /api/chat/start switches S.session from the originating
    session to another chat immediately before resolving. The observable
    assertion is that the newly current session has no pending_started_at;
    the originating session remains unchanged as well. The user row owned by
    the send() closure still adopts the server stamp.
    """
    server_stamp = 1000.25
    result = _run_send_in_vm(
        {"stream_id": "st-1", "session_id": "sid-1", "pending_started_at": server_stamp},
        switch_session_before_start_response="sid-2",
    )
    assert result["original_session_id"] == "sid-1", result
    assert result["original_session_stamp"] == result["original_session_initial_stamp"], result
    assert result["session_stamp"] is None, (
        "late /api/chat/start stamped the newly selected session: "
        f"{result!r}"
    )
    assert len(result["users"]) == 1, result
    assert result["users"][0]["_ts"] == server_stamp, result


def test_prepare_running_live_tail_returns_false_when_live_text_diverges():
    """Greptile P1 (2026-09-20, sessions.js:2711): _prepareRunningLiveTail
    must NOT return true when the live assistant text genuinely differs
    from the completed persisted response. Returning true lets the
    loadSession drop remove the authoritative settled answer, leaving
    only the stale partial stream in the restored transcript.

    The function may only return true when the live row is safe to take
    over the persisted response — i.e. live content was backfilled to
    match the persisted text, or live and persisted already agree.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Bug scenario: live has different (non-empty) text from the completed
// persisted response. The live row was never backfilled because none of
// the merge conditions matched. Returning true here lets the drop remove
// the authoritative settled answer.
let base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'authoritative persisted answer'}},
];
let inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'stale live partial'}},
];
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'Live text differs from persisted: must return false so the drop does not lose the authoritative response');

// Simulate the loadSession path: drop is skipped, completed assistant survives.
if(prepared){{
  base = _dropCurrentTurnAssistantMessages(base);
}}
let assistants = base.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 1,
  'Settled assistant must survive when live text diverges from persisted');
assert.strictEqual(assistants[0].content, 'authoritative persisted answer',
  'The surviving assistant must be the authoritative persisted response');

// Positive control: live matches persisted (compact match) — drop is safe.
let base2 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'same answer'}},
];
let inflight2 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'same answer'}},
];
let prepared2 = _prepareRunningLiveTail(base2, inflight2);
assert.strictEqual(prepared2, true,
  'Live matching persisted: drop is safe (live was backfilled)');
if(prepared2){{
  base2 = _dropCurrentTurnAssistantMessages(base2);
}}
let assistants2 = base2.filter(m => m.role === 'assistant');
assert.strictEqual(assistants2.length, 0,
  'Completed assistant may be dropped when live content matches persisted');

// Positive control: live is empty, persisted has text — backfill, drop is safe.
let base3 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'full answer'}},
];
let inflight3 = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:''}},
];
let prepared3 = _prepareRunningLiveTail(base3, inflight3);
assert.strictEqual(prepared3, true,
  'Empty live backfilled from persisted: drop is safe');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_merge_inflight_dedup_finds_last_user_behind_completed_assistant():
    """Greptile P2 (2026-09-25): the reverse scan in _mergeInflightTailMessages
    must find the last user message even when a completed (non-live) assistant
    sits between it and the tail. The previous test removed the completed
    assistant before the merge, so the reverse-scan's ability to skip past
    completed assistants was never exercised.

    This test KEEPS the completed assistant through the dedup check — the
    exact scenario the loadSession recovery path encounters when the
    `done` event was lost and the settled response remains in the base.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// INFLIGHT recovery scenario (no drop): base ends with a completed assistant
// because the `done` event was lost. The reverse scan must skip past the
// completed assistant to find the real last user message and dedup the
// inflight user against it — otherwise the duplicate-user bug returns.
let base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'answer'}},
];
let inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'answer live'}},
];
// NOTE: no _dropCurrentTurnAssistantMessages call — the completed assistant
// is kept through the dedup check, which is the exact shape the greptile
// P2 finding flagged as untested.
let merged = _mergeInflightTailMessages(base, inflight);
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 1,
  'Reverse scan must skip past completed assistant to find the last user: expected 1 user, got ' + users.length);
assert.strictEqual(users[0].content, 'hello',
  'The surviving user row must be the base user (inflight was deduped)');

// Multi-turn (no drop): the reverse scan must walk past multiple completed
// assistants to reach the CURRENT turn's user, not an earlier turn's.
let base2 = [
  {{role:'user', content:'first'}},
  {{role:'assistant', content:'first answer'}},
  {{role:'user', content:'second'}},
  {{role:'assistant', content:'second answer'}},
];
let inflight2 = [
  {{role:'user', content:'second'}},
  {{role:'assistant', _live:true, content:'second answer live'}},
];
let merged2 = _mergeInflightTailMessages(base2, inflight2);
let users2 = merged2.filter(m => m.role === 'user');
assert.strictEqual(users2.length, 2,
  'Multi-turn: the reverse scan must dedup against the CURRENT turn user (u2), not u1: expected 2 users, got ' + users2.length);
assert.strictEqual(users2[0].content, 'first');
assert.strictEqual(users2[1].content, 'second',
  'The second user must be the current-turn u2, not the earlier u1');

// Anti-regression: a genuinely new different prompt must NOT be deduped,
// even when a completed assistant sits between the last user and the tail.
let base3 = [
  {{role:'user', content:'first turn'}},
  {{role:'assistant', content:'first answer'}},
];
let inflight3 = [
  {{role:'user', content:'new turn different text'}},
  {{role:'assistant', _live:true, content:'new answer'}},
];
let merged3 = _mergeInflightTailMessages(base3, inflight3);
let users3 = merged3.filter(m => m.role === 'user');
assert.strictEqual(users3.length, 2,
  'Genuinely new different prompt must be preserved: expected 2 users, got ' + users3.length);
assert.strictEqual(users3[1].content, 'new turn different text',
  'The new prompt must survive the reverse-scan dedup');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_deferred_save_preserves_current_live_turn_when_base_lacks_current_user():
    """Greptile P1 (2026-09-27, sessions.js:4277): in deferred session-save
    mode the persisted transcript can end with the PREVIOUS turn's settled
    user+assistant while the CURRENT turn (current user + live partial) exists
    only in the INFLIGHT snapshot. loadSession must NOT overwrite the live
    row with that previous settled answer and then have the merge dedupe the
    live row away — the current response would disappear.

    Flow under test (the real loadSession recovery path): prepare -> (drop
    only when prepared) -> merge.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Deferred save: base persisted the PREVIOUS turn only. The current user +
// live partial live in the INFLIGHT snapshot.
// base = [u1 'previous question' (id u1), a1 'previous settled answer' (id a1)]
// inflight = [u2 'current question' (id u2), live 'current live partial' (id la2)]
let base = [
  {{role:'user', content:'previous question', id:'u1', timestamp:1}},
  {{role:'assistant', content:'previous settled answer', id:'a1'}},
];
let inflight = [
  {{role:'user', content:'current question', id:'u2', timestamp:2}},
  {{role:'assistant', _live:true, content:'current live partial', id:'la2'}},
];
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'Deferred save: must not treat the previous answer as the live turn, drop stays inert');
assert.strictEqual(inflight[1].content, 'current live partial',
  'The live row must NOT be overwritten with the previous turn settled answer');
if (prepared) {{ base = _dropCurrentTurnAssistantMessages(base); }}
let merged = _mergeInflightTailMessages(base, inflight);
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 2,
  'Deferred save: previous turn user AND current turn user must both survive');
assert.strictEqual(users[0].content, 'previous question');
assert.strictEqual(users[1].content, 'current question');
let assistants = merged.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 2,
  'Deferred save: previous settled answer stays AND the current live row survives: ' +
  JSON.stringify(assistants.map(a => a.content)));
assert.strictEqual(assistants[0].content, 'previous settled answer');
assert.ok(assistants[1]._live, 'The current turn row must still be the live assistant');
assert.strictEqual(assistants[1].content, 'current live partial',
  'The current response must keep its own live text, not the previous answer');

// Var2: the live row carries NO id. At HEAD the overwritten live row was then
// text-deduped against the previous settled answer and the current turn lost
// its assistant entirely; it must survive with its own content instead.
let base2 = [
  {{role:'user', content:'previous question', id:'u1', timestamp:1}},
  {{role:'assistant', content:'previous settled answer', id:'a1'}},
];
let inflight2 = [
  {{role:'user', content:'current question', id:'u2', timestamp:2}},
  {{role:'assistant', _live:true, content:'current live partial'}},
];
let prepared2 = _prepareRunningLiveTail(base2, inflight2);
assert.strictEqual(prepared2, false);
assert.strictEqual(inflight2[1].content, 'current live partial');
if (prepared2) {{ base2 = _dropCurrentTurnAssistantMessages(base2); }}
let merged2 = _mergeInflightTailMessages(base2, inflight2);
let users2 = merged2.filter(m => m.role === 'user');
assert.strictEqual(users2.length, 2, 'Var: both user rows survive');
let assistants2 = merged2.filter(m => m.role === 'assistant');
assert.strictEqual(assistants2.length, 2,
  'Var: previous settled answer AND the current live partial must both remain: ' +
  JSON.stringify(assistants2.map(a => a.content)));
assert.strictEqual(assistants2[1].content, 'current live partial',
  'Var: the current response must not be vanished by text-deduping it to the previous answer');
assert.strictEqual(assistants2[1]._live, true);
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_lost_done_divergent_live_with_distinct_id_not_left_visible():
    """Greptile P1 (2026-09-27, sessions.js:4279): when a completed response
    and a divergent stale live partial coexist after a lost `done` event, the
    settled answer is authoritative and the stale live row must NOT remain
    visible as a second assistant row — even when the live row carries its own
    distinct id that `_sameTranscriptMessage`'s id-first comparison cannot
    text-dedupe.

    Flow under test: prepare -> (drop only when prepared) -> merge.
    """

    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Lost done: base holds the settled answer for the CURRENT turn (same user),
// inflight carries a divergent live partial with a DIFFERENT id. The settled
// row is authoritative; the stale live row must not render as a second
// assistant row.
let base = [
  {{role:'user', content:'hello', id:'u1', timestamp:1}},
  {{role:'assistant', content:'authoritative settled answer', id:'a1'}},
];
let inflight = [
  {{role:'user', content:'hello', id:'u1', timestamp:1}},
  {{role:'assistant', _live:true, content:'stale divergent partial', id:'la1'}},
];
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'Divergent live: must return false so the drop does not remove the settled answer');
if (prepared) {{ base = _dropCurrentTurnAssistantMessages(base); }}
let merged = _mergeInflightTailMessages(base, inflight);
let assistants = merged.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 1,
  'The stale divergent live row must not remain visible as a second assistant row: ' +
  JSON.stringify(assistants.map(a => a.content)));
assert.strictEqual(assistants[0].content, 'authoritative settled answer',
  'The surviving assistant must be the authoritative settled answer');
assert.strictEqual(assistants[0].id, 'a1');
assert.strictEqual(assistants[0]._live, undefined);
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 1, 'The inflight user must dedup against the base user');

// Multi-turn variant: only the CURRENT turn loses its live row; the previous
// settled pair stays intact.
let base2 = [
  {{role:'user', content:'first turn', id:'u1', timestamp:1}},
  {{role:'assistant', content:'first answer', id:'a1'}},
  {{role:'user', content:'second turn', id:'u2', timestamp:2}},
  {{role:'assistant', content:'second turn settled answer', id:'a2'}},
];
let inflight2 = [
  {{role:'user', content:'second turn', id:'u2', timestamp:2}},
  {{role:'assistant', _live:true, content:'second turn stale partial', id:'la2'}},
];
let prepared2 = _prepareRunningLiveTail(base2, inflight2);
assert.strictEqual(prepared2, false);
if (prepared2) {{ base2 = _dropCurrentTurnAssistantMessages(base2); }}
let merged2 = _mergeInflightTailMessages(base2, inflight2);
let assistants2 = merged2.filter(m => m.role === 'assistant');
assert.strictEqual(assistants2.length, 2,
  'Multi-turn: both settled answers survive; no stale live row appended');
assert.strictEqual(assistants2[0].content, 'first answer');
assert.strictEqual(assistants2[1].content, 'second turn settled answer');
assert.ok(!assistants2.some(a => a._live), 'No live row may remain after the merge');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_load_session_merge_drops_divergent_stale_live_partial_when_settled_exists():
    """Greptile P1 (2026-09-26, sessions.js:4268): when a completed (settled)
    response and a divergent live partial coexist after a lost `done` event,
    the loadSession merge flow must NOT append the live partial as a second
    assistant row. The authoritative settled response must remain the only
    assistant row for the turn.

    Trace: _prepareRunningLiveTail correctly returns false for the divergence
    (preserving the settled response against the drop), but
    _mergeInflightTailMessages then pushed the live partial as a second
    assistant row because _sameTranscriptMessage compares assistant rows by
    text — divergent text -> not a duplicate -> appended.

    The fix reconciles the live row's content to the persisted text in the
    same style as the existing backfill branches, so the merge's text
    equality dedupes the stale live partial away. End-to-end through the
    loadSession merge flow: exactly one assistant row, carrying the settled
    text.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// INFLIGHT recovery scenario: base ends with a settled (non-live) assistant
// because the `done` event was lost. The inflight carries a live partial
// with genuinely divergent text. After the full loadSession merge flow
// (prepare + skip drop + merge), exactly ONE assistant row for the turn
// must remain, carrying the SETTLED text — not the stale live partial.
let base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'authoritative settled answer'}},
];
let inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'stale divergent partial'}},
];

// Step 1: _prepareRunningLiveTail must return false (drop is unsafe).
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'Divergent live text: must return false so the drop preserves the settled response');

// Step 2: loadSession skips the drop (preserves the settled assistant).
if(prepared){{
  base = _dropCurrentTurnAssistantMessages(base);
}}

// Step 3: _mergeInflightTailMessages runs. This is where the P1 leak
// lives — divergent text -> not a duplicate -> appended as a second row.
let merged = _mergeInflightTailMessages(base, inflight);

// End-to-end assertion: exactly ONE assistant row for the turn, carrying
// the settled text. The stale divergent live partial must not survive as
// a second assistant row.
let assistants = merged.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 1,
  'Stale divergent live partial must not be appended as a second assistant row: ' +
  'expected 1, got ' + assistants.length + ' (' + JSON.stringify(assistants.map(a => a.content)) + ')');
assert.strictEqual(assistants[0].content, 'authoritative settled answer',
  'The surviving assistant must be the authoritative settled response, not the stale live partial');
assert.strictEqual(assistants[0]._live, undefined,
  'The surviving assistant must be the non-live settled row');

// Sanity: the inflight user is deduped against the base user (no duplicate
// user row).
let users = merged.filter(m => m.role === 'user');
assert.strictEqual(users.length, 1,
  'Reverse scan must dedup the inflight user against the base user: expected 1, got ' + users.length);
assert.strictEqual(users[0].content, 'hello');

// Multi-turn anti-regression: the same fix must work when the current turn
// follows earlier settled turns. The settled answer for the CURRENT turn
// must remain the only assistant row after the merge.
let base2 = [
  {{role:'user', content:'first turn'}},
  {{role:'assistant', content:'first answer'}},
  {{role:'user', content:'second turn'}},
  {{role:'assistant', content:'second turn settled answer'}},
];
let inflight2 = [
  {{role:'user', content:'second turn'}},
  {{role:'assistant', _live:true, content:'second turn stale partial'}},
];
let prepared2 = _prepareRunningLiveTail(base2, inflight2);
assert.strictEqual(prepared2, false,
  'Multi-turn divergence: must return false so the drop preserves the settled response');
if(prepared2){{
  base2 = _dropCurrentTurnAssistantMessages(base2);
}}
let merged2 = _mergeInflightTailMessages(base2, inflight2);
let assistants2 = merged2.filter(m => m.role === 'assistant');
assert.strictEqual(assistants2.length, 2,
  'Multi-turn: both settled answers must survive, no stale partial appended: ' +
  'expected 2, got ' + assistants2.length);
assert.strictEqual(assistants2[1].content, 'second turn settled answer',
  'The current-turn assistant must be the settled response, not the stale live partial');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_prepare_running_live_tail_reconciles_divergent_live_to_persisted():
    """Focused unit-level assertion: when _prepareRunningLiveTail detects a
    divergence between the live row and the settled persisted text, it must
    reconcile the live row's content in place to the persisted text. This is
    the in-style backfill that lets the downstream
    _mergeInflightTailMessages dedupe the stale live partial away via text
    equality (#6649 greptile P1 follow-up).
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Divergence: live row has a genuinely different text. The function must
// return false (drop is unsafe) AND reconcile the live row's content to
// the persisted text so the merge's text equality dedupes it away.
let base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'authoritative settled answer'}},
];
let inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'stale divergent partial'}},
];
let live = inflight[1];
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'Divergent live: must return false (drop would lose the settled response)');
assert.strictEqual(live.content, 'authoritative settled answer',
  'Divergent live row must be reconciled to persisted text in place so the merge dedupes it away');
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_deferred_save_keeps_current_live_reply_that_repeats_earlier_answer():
    """Maintainer review (2026-10-01): returning to an active deferred-save
    session must not hide the current reply when it happens to repeat an
    earlier answer's text.

    In deferred-save mode the base transcript still ends with the PREVIOUS
    turn's settled user+assistant while the current turn's user row and live
    reply exist only in the INFLIGHT snapshot. The merge loop's assistant
    dedup used to compare against merged.slice(-Math.max(5, tail.length + 2)),
    a window that runs back ACROSS the latest user row. So an earlier turn's
    identical assistant text ("Done.", "Sounds good.", a repeated status
    line) counted as a duplicate of the CURRENT live reply, which was then
    never pushed — the user came back to a transcript whose current reply had
    vanished: [previous user, previous answer, current user].

    Assistant candidates may only be deduped against rows that come after the
    latest user message in `merged`. The same-turn settled-response
    suppression must stay intact (a settled row after the current-turn user is
    still checked, so a stale live partial is still deduped away).
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Two consecutive turns whose assistant text is byte-identical, with the base
// holding ONLY the previous turn (deferred save: the current user row has not
// been persisted yet).
let base = [
  {{role:'user', content:'first prompt'}},
  {{role:'assistant', content:'Done.'}},
];
let inflight = [
  {{role:'user', content:'second prompt'}},
  {{role:'assistant', _live:true, content:'Done.'}},
];
let merged = _mergeInflightTailMessages(base, inflight);
let rows = merged.map(m => m.role + ':' + m.content);
assert.strictEqual(
  rows.length, 4,
  'Current live reply must survive: expected 4 rows, got ' + rows.length +
  ' (' + JSON.stringify(rows) + ')');
assert.strictEqual(rows[2], 'user:second prompt',
  'Current turn user must be appended: ' + JSON.stringify(rows));
let current = merged[3];
assert.strictEqual(current.role, 'assistant',
  'Current reply must be appended as an assistant row: ' + JSON.stringify(rows));
assert.strictEqual(current.content, 'Done.');
assert.strictEqual(current._live, true,
  'Current reply must stay the live row (not silently replaced by the settled copy)');

// Long repeated status line — the same shape as a re-emitted status update.
base = [
  {{role:'user', content:'run it'}},
  {{role:'assistant', content:'Still working on the export, hang tight.'}},
  {{role:'user', content:'and again'}},
  {{role:'assistant', content:'Still working on the export, hang tight.'}},
];
inflight = [
  {{role:'user', content:'third time'}},
  {{role:'assistant', _live:true, content:'Still working on the export, hang tight.'}},
];
merged = _mergeInflightTailMessages(base, inflight);
let assistants = merged.filter(m => m.role === 'assistant');
assert.strictEqual(assistants.length, 3,
  'A repeated status line must not swallow the current live reply: ' +
  JSON.stringify(merged.map(m => m.role + ':' + m.content)));
assert.ok(assistants[assistants.length - 1]._live,
  'The last assistant row must be the current live reply');

// Same-turn suppression must stay: when the base ALREADY carries the current
// turn's user (normal recovery after a lost `done` event), a live row whose
// text matches the settled answer after that user is still deduped away, so
// the settled answer is not shadowed by an identical live row. In the real
// loadSession flow _prepareRunningLiveTail reconciles a divergent live row's
// content to the persisted text first; this bare helper then text-dedupes it.
base = [
  {{role:'user', content:'same turn prompt'}},
  {{role:'assistant', content:'settled answer'}},
];
inflight = [
  {{role:'user', content:'same turn prompt'}},
  {{role:'assistant', _live:true, content:'settled answer'}},
];
merged = _mergeInflightTailMessages(base, inflight);
let sameTurn = merged.filter(m => m.role === 'assistant');
assert.strictEqual(sameTurn.length, 1,
  'Same-turn settled suppression must still dedupe the live partial: ' +
  JSON.stringify(merged.map(m => m.role + ':' + m.content)));
assert.strictEqual(sameTurn[0].content, 'settled answer');
assert.ok(!sameTurn[0]._live,
  'The surviving row must be the settled (non-live) assistant');

// A genuinely divergent same-turn live partial still gets appended by this
// bare helper (the real flow handles it via _prepareRunningLiveTail); what
// must NOT happen is the current-turn user row disappearing.
base = [
  {{role:'user', content:'same turn prompt'}},
  {{role:'assistant', content:'settled answer'}},
];
inflight = [
  {{role:'user', content:'same turn prompt'}},
  {{role:'assistant', _live:true, content:'stale divergent partial'}},
];
merged = _mergeInflightTailMessages(base, inflight);
assert.strictEqual(merged.filter(m => m.role === 'user').length, 1,
  'Same-turn user must still be deduped to one row: ' +
  JSON.stringify(merged.map(m => m.role + ':' + m.content)));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_prepare_live_tail_keeps_strict_extension_of_persisted_text():
    """Maintainer review (2026-10-01): returning to a running tool turn must
    not roll the live text back to an older prefix.

    The Agent persists an assistant tool-call row while the turn keeps
    streaming, so the persisted text can legitimately be a PREFIX of the live
    text: persisted "Preparing export", live "Preparing export\n\nExport is
    ready". The strict-extension branch used to let that fall through to the
    superseded block, which overwrote live.content with the older prefix and
    flagged it _supersededBySettled, so the merge dropped the live row and the
    user saw only "Preparing export".

    A strict extension of the SAME turn's persisted text is progress: keep the
    live content, let the caller's drop-and-replace replace the covered
    persisted row, and append the live row.
    """
    assert NODE, "node not on PATH"
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    helper_src = SESSIONS_JS[start:end]
    script = f"""
const assert = require('assert');
{helper_src}

// Running tool turn: the persisted assistant row is an eager prefix of the
// still-streaming live text, and the base carries the current turn's user.
let base = [
  {{role:'user', content:'export the data', timestamp:100}},
  {{role:'assistant', content:'Preparing export', timestamp:101}},
];
let inflight = [
  {{role:'user', content:'export the data', timestamp:100, _ts:100}},
  {{role:'assistant', _live:true, content:'Preparing export\\n\\nExport is ready'}},
];
let live = inflight[1];
let prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, true,
  'Strict live extension of the persisted text is progress: the live row may take over');
assert.strictEqual(live.content, 'Preparing export\\n\\nExport is ready',
  'Live text must NOT roll back to the older persisted prefix: got ' +
  JSON.stringify(live.content));
assert.ok(!live._supersededBySettled,
  'A progressing live row must never be flagged as superseded by the stale prefix');

// loadSession drop-and-replace: the covered persisted row goes, the live row stays.
if(prepared){{
  base = _dropCurrentTurnAssistantMessages(base);
}}
let merged = _mergeInflightTailMessages(base, inflight);
let rows = merged.map(m => m.role + ':' + m.content);
assert.strictEqual(rows.length, 2,
  'Expected exactly one user and one live assistant row, got ' + JSON.stringify(rows));
assert.strictEqual(rows[1], 'assistant:Preparing export\\n\\nExport is ready',
  'The full live text must survive the merge: ' + JSON.stringify(rows));
assert.strictEqual(merged[1]._live, true,
  'The surviving assistant must be the live row');

// Longer multiple-extension shape: the persisted transcript carries several
// flushes, so _currentTurnAssistantText JOINs them — build it so the joined
// form is still a strict prefix of the live tail.
base = [
  {{role:'user', content:'go'}},
  {{role:'assistant', content:'Step 1'}},
  {{role:'assistant', content:'Step 2'}},
];
inflight = [
  {{role:'user', content:'go'}},
  {{role:'assistant', _live:true, content:'Step 1\\n\\nStep 2\\n\\nStep 3'}},
];
prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, true, 'Multi-flush extension is progress too');
assert.strictEqual(inflight[1].content, 'Step 1\\n\\nStep 2\\n\\nStep 3',
  'Live extension across multiple persisted flushes must stay intact');
if(prepared){{
  base = _dropCurrentTurnAssistantMessages(base);
}}
merged = _mergeInflightTailMessages(base, inflight);
rows = merged.map(m => m.role + ':' + m.content);
assert.strictEqual(rows.length, 2, 'Expected user + single live assistant: ' + JSON.stringify(rows));
assert.strictEqual(rows[1], 'assistant:Step 1\\n\\nStep 2\\n\\nStep 3',
  'The longest live text must win: ' + JSON.stringify(rows));

// Negative control: a genuinely divergent same-turn partial is still
// reconciled away (settled answer wins), so the extension allowance does not
// weaken the staleness handling.
base = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', content:'authoritative settled answer'}},
];
inflight = [
  {{role:'user', content:'hello'}},
  {{role:'assistant', _live:true, content:'stale divergent partial'}},
];
prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, false,
  'A divergent partial is still stale: drop must stay unsafe');
assert.strictEqual(inflight[1].content, 'authoritative settled answer',
  'Divergent partial must still be reconciled to the settled answer');
assert.ok(inflight[1]._supersededBySettled,
  'Divergent partial must still be flagged for merge removal');

// Negative control: the stream merely RE-EMITTED text already covered inside
// the persisted copy — the persisted copy stays authoritative.
base = [
  {{role:'user', content:'status'}},
  {{role:'assistant', content:'Working on the export, hold tight.'}},
];
inflight = [
  {{role:'user', content:'status'}},
  {{role:'assistant', _live:true, content:'Working on the export, hold tight.\\n\\nhold tight.'}},
];
prepared = _prepareRunningLiveTail(base, inflight);
assert.strictEqual(prepared, true,
  'Re-emitted covered text keeps the persisted copy authoritative');
assert.strictEqual(inflight[1].content, 'Working on the export, hold tight.',
  'Covered re-emission must fall back to the persisted copy: got ' +
  JSON.stringify(inflight[1].content));
"""
    result = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
