"""Drafts and queued copies stay with the chat that sent them (#9301, first batch).

These tests run the real send(), _isSessionCurrentPane, _recoverCompressedSend
and _restoreComposerDraftAfterFailedSend from static/messages.js, the real
composer-draft block of static/sessions.js and the real t() with the real
English send_offscreen_* strings, in node. /api/chat/start is held open until a
test settles it; /api/session/draft is a small fake that stores drafts and, for a
compressed chat, answers 409 session_moved the way api/routes.py does.

* An immediate draft save for one chat no longer cancels another chat's pending
  keystroke autosave (an immediate save for the same chat still does).
* After a switch, a busy refusal queues the copy with the model and provider the
  start request posted, not those of the chat on screen when the refusal
  arrives. While the sending chat is still loaded it keeps that chat's current
  model. The jump back to the busy chat is unchanged.
* What a failed send does with its text is unchanged; the controls keep it so.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
I18N_JS = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _cut(src, start_marker, end_marker):
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


LOCK_SRC = _cut(MESSAGES_JS, "let _sendInProgress = false;", "\nconst _sessionTitleProvisionalBySid")
CURRENT_PANE_SRC = _cut(MESSAGES_JS, "function _isSessionCurrentPane(sid) {", "\nfunction _isSessionActivelyViewed(")
DEFAULT_TITLE_SRC = _cut(
    MESSAGES_JS, "function _sessionTitleLooksDefaultOrProvisional(", "\nfunction _firstUserMessageTitleCandidate("
)
HELPERS_SRC = _cut(MESSAGES_JS, "async function _recoverCompressedSend(", "\n// #7435/#9501")
SEND_SRC = _cut(MESSAGES_JS, "async function send(){", "\nasync function startRegeneration(")
DRAFT_SRC = _cut(SESSIONS_JS, "// \u2500\u2500 Composer draft persistence", "\nconst SESSION_VIEWED_COUNTS_KEY")

_EN_START = I18N_JS.index("  en: {")
_EN_BLOCK = I18N_JS[_EN_START:I18N_JS.index("\n  it: {", _EN_START)]
EN_LOCALE_SRC = (
    "const LOCALES = {en: {\n"
    + "\n".join(line for line in _EN_BLOCK.splitlines() if line.startswith("    send_offscreen_"))
    + "\n}};"
)
_T_START = I18N_JS.index("function t(key, ...args) {")
T_SRC = I18N_JS[_T_START:I18N_JS.index("\n}\n", _T_START)] + "\n}"


HARNESS = r"""
const calls = [];
const out = {};
const plain = value => JSON.parse(JSON.stringify(value, (k, v) => v === undefined ? null : v));
const rec = (name, ...args) => calls.push({name, args: plain(args)});
const input = {value: ''};
const SESSIONS = {
  A: {session_id:'A', workspace:'/a', profile:'pa', model:'model-a', model_provider:'prov-a', title:'Chat A', message_count:3},
  B: {session_id:'B', workspace:'/b', profile:'pb', model:'model-b', model_provider:'prov-b', title:'Chat B', message_count:2},
  C: {session_id:'C', workspace:'/c', profile:'pc', model:'model-c', model_provider:'prov-c', title:'Chat C', message_count:2},
  D: {session_id:'D', workspace:'/d', profile:'pd', model:'model-d', model_provider:'prov-d', title:'Chat D', message_count:5},
  D2: {session_id:'D2', workspace:'/d', profile:'pd', model:'model-d', model_provider:'prov-d', title:'Chat D', message_count:1},
};
const S = {
  session: SESSIONS.A, messages: [{role:'user', content:'a-row'}], pendingFiles: [],
  toolCalls: [], activeProfile: null, busy: false, activeStreamId: null,
};
const INFLIGHT = {};
const _pendingSelections = [];
let _loadingSessionId = null;
let _queueDrainSid = null;
let _approvalSessionId = null;
let _clarifySessionId = null;
let _projectPickerOpenEpoch = 0;
let _forcedSkillDirectivePending = null;
const COMMANDS = [];
const _AGENT_COMMANDS_RUN_ON_WEBUI = new Set();
const localStorage = {getItem(){ return null; }, setItem(){}, removeItem(){}};
const history = {replaceState(){}};
const window = {_defaultModel:'model-a', _activeProvider:'prov-a', location:{pathname:'/', search:''}};
const document = {querySelector(){ return null; }};
const $ = id => id === 'msg' ? input : null;

function _normalizeGoalContinuationId(id){ return String(id||'').trim(); }
function _takeRestoredDraftGoalContinuationId(){ return ''; }
function _setRestoredGoalContinuationDraft(){}
function _clearRestoredGoalContinuationDraft(){}
function _peekRestoredGoalContinuationDraft(){ return null; }
function _composerTextWithPendingSelections(){ return input.value; }
function _chatPayloadModelState(){
  return {model:S.session && S.session.model || '', model_provider:S.session && S.session.model_provider || null};
}
function _flushSelectionBlocksToComposer(){}
function shouldInterceptCompressionRecoveryContinuation(){ return false; }
function _dismissHandoffHint(){}
function _clearStaleBusyStateBeforeSend(){}
function parseCommand(){ return null; }
function hideCmdDropdown(){}
function markSlashDropdownDismissed(){}
function renderTray(){}
function autoResize(){}
function _clearComposerAfterQueuedSelectionSend(){ input.value = ''; }
function setComposerStatus(){}
function clearLiveToolCards(){}
function renderMessages(){}
function setBusy(value){ S.busy = value; }
function ensureLiveWorklogShell(){}
function appendThinking(){}
function _runOptionalPreStartUiStep(_label, fn){ if(fn) fn(); }
function _runOptionalPostStartUiStep(_label, fn){ if(fn) fn(); }
function upsertActiveSessionForLocalTurn(){}
function renderSessionListFromCache(){}
function startApprovalPolling(){}
function startClarifyPolling(){}
function _fetchYoloState(){}
function updateSendBtn(){}
function applySessionTitleUpdate(){}
function _readPendingSessionModel(){ return null; }
function _clearPendingSessionModel(){}
function _writePersistedModelState(){}
function _applyModelToDropdown(){}
function syncTopbar(){}
function syncModelChip(){}
function showLiveRunStatus(){}
function renderSessionList(){}
function stopApprovalPolling(){}
function stopClarifyPolling(){}
function hideApprovalCard(){}
function hideClarifyCard(){}
function removeThinking(){}
function clearOptimisticSessionStreaming(){}
function clearInflightState(){}
function saveInflightState(){}
function _hydrateTodosFromSession(){}
function _syncProviderQuotaForActiveContext(){}
function markInflight(){}
function queueSessionMessage(sid, payload){ rec('queueSessionMessage', sid, payload); }
function updateQueueBadge(){}
function showToast(msg, ms, type){ rec('showToast', String(msg), type || null); }
function attachLiveStream(sid, streamId){ rec('attachLiveStream', sid, streamId); }
async function loadSession(sid){ rec('loadSession', sid); if(globalThis.onLoadSession) await globalThis.onLoadSession(sid); }
async function newSession(){
  rec('newSession');
  S.session = {session_id:'N', workspace:'/n', profile:'pn', model:'model-n', model_provider:'prov-n', title:'Untitled'};
  S.messages = [];
}
async function uploadPendingFiles(opts){
  rec('upload', opts && opts.sessionId);
  return (opts && opts.files || []).map(f => ({name:f.name, path:'/ws/' + f.name}));
}

// Fake /api/session/draft: a moved (compressed) chat answers 409 session_moved
// first, as api/routes.py does; otherwise the posted draft replaces the stored one.
const DRAFTS = {};
const MOVED = {};
const posts = [];
function draftPost(body){
  posts.push({sid: body.session_id, text: body.text, files: (body.files||[]).map(f => f && f.name)});
  const sid = body.session_id;
  if(MOVED[sid]){
    const e = new Error('Session moved');
    e.status = 409;
    e.body = JSON.stringify({ok:false, code:'session_moved', session_id:MOVED[sid], error:'Session moved'});
    throw e;
  }
  DRAFTS[sid] = {text: body.text || '', files: body.files || [], goal: body.goal_continuation_id || ''};
  return {ok:true};
}
const pendingStarts = [];
async function api(url, opts){
  if(url === '/api/session/draft'){
    const b = JSON.parse(opts.body);
    await null;
    if(globalThis.draftGate) await globalThis.draftGate(b);
    return draftPost(b);
  }
  if(url === '/api/chat/start'){
    const body = JSON.parse(opts.body);
    rec('api.start', body.session_id, body.message, body.model, body.model_provider, body.profile);
    return new Promise((resolve, reject) => pendingStarts.push({sid: body.session_id, resolve, reject}));
  }
  throw new Error('unexpected api ' + url);
}
function failStart(sid, status, message, body){
  const i = pendingStarts.findIndex(p => p.sid === sid);
  if(i < 0) throw new Error('no pending start for ' + sid);
  const e = new Error(message);
  e.status = status;
  if(body) e.body = body;
  pendingStarts.splice(i, 1)[0].reject(e);
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function flush(){ for(let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); }
function toasts(){ return calls.filter(c => c.name === 'showToast').map(c => c.args); }

__EN_LOCALE__
const _locale = LOCALES.en;
__T__
__DRAFT__
__LOCK__
__DEFAULT_TITLE__
__CURRENT_PANE__
__HELPERS__
__SEND__

(async () => {
__STEPS__
  console.log(JSON.stringify({calls, out, composer: input.value, drafts: DRAFTS, posts,
    pendingFiles: (S.pendingFiles || []).map(f => f && f.name), session: S.session && S.session.session_id,
    toasts: toasts(), pending: pendingStarts.map(p => p.sid)}));
  process.exit(0);
})().catch(error => { console.error(error && error.stack || error); process.exit(1); });
"""


def _run(steps):
    script = (
        HARNESS.replace("__EN_LOCALE__", EN_LOCALE_SRC)
        .replace("__T__", T_SRC)
        .replace("__DRAFT__", DRAFT_SRC)
        .replace("__LOCK__", LOCK_SRC)
        .replace("__DEFAULT_TITLE__", DEFAULT_TITLE_SRC)
        .replace("__CURRENT_PANE__", CURRENT_PANE_SRC)
        .replace("__HELPERS__", HELPERS_SRC)
        .replace("__SEND__", SEND_SRC)
        .replace("__STEPS__", steps)
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _named(result, name):
    return [c["args"] for c in result["calls"] if c["name"] == name]


def _draft_text(result, sid):
    return (result["drafts"].get(sid) or {}).get("text")


def _draft_files(result, sid):
    return [f.get("name") for f in (result["drafts"].get(sid) or {}).get("files") or []]


SAVED_THERE_TOAST = [
    "Message not sent in \u201cChat A\u201d: Internal server error. Your text is saved there as a draft.",
    "error",
]

SEND_A_WITH_FILE = """
  S.session = SESSIONS.A; S.messages = [{role:'user', content:'a-row'}];
  input.value = 'text in A';
  S.pendingFiles = [{name:'f.txt', size:3, type:'text/plain', lastModified:1}];
  const p = send();
  await flush(); await sleep(5);
"""


# -- U1: an immediate save for one chat keeps another chat's pending autosave --


def test_immediate_save_for_one_chat_keeps_another_chats_pending_autosave():
    r = _run(
        """
  S.session = SESSIONS.C;
  _saveComposerDraft('C', 'c newest');       // keystroke autosave of the chat on screen (400 ms)
  _saveComposerDraftNow('A', 'a text');      // e.g. a failed send's draft saved for chat A
  await sleep(650);
"""
    )
    assert sorted([p["sid"], p["text"]] for p in r["posts"]) == [["A", "a text"], ["C", "c newest"]]
    assert _draft_text(r, "A") == "a text"
    assert _draft_text(r, "C") == "c newest", "C's last keystrokes must still be saved"


def test_immediate_save_for_the_same_chat_still_cancels_its_older_autosave():
    r = _run(
        """
  S.session = SESSIONS.C;
  _saveComposerDraft('C', 'c older');
  await _saveComposerDraftNow('C', 'c newer');   // e.g. the save when leaving C
  await sleep(650);
"""
    )
    assert [[p["sid"], p["text"]] for p in r["posts"]] == [["C", "c newer"]]
    assert _draft_text(r, "C") == "c newer", "the older autosave must not land after the newer save"


# -- Controls: what a failed send does with its text is unchanged --


def test_new_chat_failure_with_no_chat_on_screen_keeps_the_text_in_the_composer():
    # A new chat is not in the chat list yet, so its saved draft could not be found.
    r = _run(
        """
  S.session = {session_id:'N', workspace:'/n', profile:'pn', model:'model-n', model_provider:'prov-n', title:'Untitled'};
  S.messages = [];
  input.value = 'first message';
  const p = send();
  await flush(); await sleep(5);
  S.session = null; S.messages = []; input.value = '';
  failStart('N', 500, 'Internal server error');
  await p; await flush(); await sleep(20);
"""
    )
    assert r["composer"] == "first message"


EMPTY_PANE = "  S.session = null; S.messages = []; input.value = ''; S.pendingFiles = [];\n"


def test_failure_with_no_chat_on_screen_keeps_a_newer_draft_of_the_sending_chat():
    r = _run(
        SEND_A_WITH_FILE
        + "  _saveComposerDraftNow('A', 'newer in A'); await flush();   // typed, then switched away\n"
        + EMPTY_PANE
        + "  failStart('A', 500, 'Internal server error'); await p; await flush(); await sleep(20);\n"
    )
    assert r["composer"] == "text in A"
    assert _draft_text(r, "A") == "newer in A", "the failed text must not replace a newer draft"


def test_rotation_with_no_chat_on_screen_leaves_the_continuation_draft_alone():
    r = _run(
        """
  MOVED.D = 'D2'; DRAFTS.D2 = {text:'d2 draft', files:[]};
  S.session = SESSIONS.D; S.messages = [{role:'user', content:'d-row'}];
  globalThis.draftGate = b => { if(b.session_id === 'D2' && !b.text) b.text = 'd2 draft'; };
  input.value = 'delta ten';
  const p = send();
  await flush(); await sleep(5);
"""
        + EMPTY_PANE
        + """
  failStart('D', 409, 'Session rotated', JSON.stringify({code:'session_rotated', continuation_session_id:'D2'}));
  await p; await flush(); await sleep(20);
"""
    )
    assert r["composer"] == "delta ten"
    assert _draft_text(r, "D2") == "d2 draft"


LOADING_B = """
  S.session = SESSIONS.A; input.value = 'text in A';
  const p = send();
  await flush(); await sleep(5);
  %s
  _loadingSessionId = 'B';   // the click on B is loading; S.session is still A
  failStart('A', 500, 'Internal server error');
  await p; await flush();
"""
B_ARRIVES = """
  S.session = SESSIONS.B; S.messages = []; _loadingSessionId = null; input.value = '';
  await flush(); await sleep(20);
"""


def test_failure_while_the_next_chat_is_loading_saves_the_draft():
    r = _run(LOADING_B % "" + B_ARRIVES)
    assert r["composer"] == ""
    assert _draft_text(r, "A") == "text in A"
    assert r["toasts"] == [SAVED_THERE_TOAST]


def test_failure_while_the_next_chat_is_loading_keeps_text_typed_during_the_start():
    r = _run(LOADING_B % "input.value = 'typed meanwhile';" + B_ARRIVES)
    assert _draft_text(r, "A") == "typed meanwhile", "the failed text must not replace newer typing"


def test_failed_text_is_in_the_composer_when_the_next_chat_does_not_load():
    r = _run(LOADING_B % "" + "  _loadingSessionId = null; await sleep(20);   // B's load failed: A stays open\n")
    assert r["session"] == "A"
    assert r["composer"] == "text in A", "the failed text must still be in the open chat's composer"
    assert _draft_text(r, "A") == "text in A"


def test_edit_after_a_failure_while_loading_is_not_overwritten_by_the_failed_text():
    r = _run(
        """
  let releaseClear;
  globalThis.draftGate = b => (b.session_id === 'A' && b.text === '' && !releaseClear)
    ? new Promise(r => { releaseClear = r; }) : null;
"""
        + LOADING_B % ""
        + """
  input.value = 'text in A, corrected'; _saveComposerDraftNow('A', input.value);
  S.session = SESSIONS.B; S.messages = []; _loadingSessionId = null; input.value = '';
  releaseClear(); await flush(); await sleep(20);
"""
    )
    assert _draft_text(r, "A") == "text in A, corrected"


def test_on_screen_failure_still_restores_the_composer_and_tray():
    r = _run(
        SEND_A_WITH_FILE
        + """
  failStart('A', 500, 'Internal server error');
  await p; await flush(); await sleep(20);
"""
    )
    assert r["composer"] == "text in A"
    assert r["pendingFiles"] == ["f.txt"]
    assert _draft_text(r, "A") == "text in A"
    assert _draft_files(r, "A") == ["f.txt"]
    assert r["toasts"] == []


def test_on_screen_failure_keeps_text_typed_during_the_start():
    r = _run(
        """
  S.session = SESSIONS.A; input.value = 'text in A';
  const p = send();
  await flush(); await sleep(5);
  input.value = 'typed meanwhile';
  failStart('A', 500, 'Internal server error');
  await p; await flush(); await sleep(20);
"""
    )
    assert r["composer"] == "typed meanwhile"
    assert _draft_text(r, "A") == "typed meanwhile"


def test_failure_after_switching_to_another_chat_still_saves_the_owner_draft():
    r = _run(
        SEND_A_WITH_FILE
        + """
  S.session = SESSIONS.B; S.messages = [{role:'user', content:'b-row'}]; input.value = 'b typing'; S.pendingFiles = [];
  failStart('A', 500, 'Internal server error');
  await p; await flush(); await sleep(20);
"""
    )
    assert r["composer"] == "b typing"
    assert r["pendingFiles"] == []
    assert _draft_text(r, "A") == "text in A"
    assert _draft_files(r, "A") == ["f.txt"]
    assert r["toasts"] == [SAVED_THERE_TOAST]


ROTATE_D = """
  MOVED.D = 'D2';
  S.session = SESSIONS.D; S.messages = [{role:'user', content:'d-row'}];
  input.value = 'delta ten';
  const p = send();
  await flush(); await sleep(5);
"""


def test_rotation_restore_fills_the_continuation_composer_when_it_is_on_screen():
    r = _run(
        ROTATE_D
        + """
  globalThis.onLoadSession = async sid => {
    S.session = Object.assign({}, SESSIONS[sid]); S.messages = []; input.value = '';
  };
  failStart('D', 409, 'Session rotated', JSON.stringify({code:'session_rotated', continuation_session_id:'D2'}));
  await p; await flush(); await sleep(20);
"""
    )
    assert _named(r, "loadSession") == [["D2"]]
    assert r["session"] == "D2"
    assert r["composer"] == "delta ten"
    assert _draft_text(r, "D2") == "delta ten"
    assert ["Session resumed after compression. Your draft is preserved.", None] in r["toasts"]


def test_rotation_restore_saves_to_the_continuation_when_another_chat_is_loading():
    r = _run(
        ROTATE_D
        + """
  globalThis.onLoadSession = async sid => {
    S.session = Object.assign({}, SESSIONS[sid]); S.messages = []; input.value = '';
    _loadingSessionId = 'C';   // the user already clicked C
  };
  failStart('D', 409, 'Session rotated', JSON.stringify({code:'session_rotated', continuation_session_id:'D2'}));
  await p; await flush();
  S.session = SESSIONS.C || {session_id:'C'}; S.messages = []; _loadingSessionId = null; input.value = '';
  await flush(); await sleep(20);
"""
    )
    assert r["composer"] == ""
    assert _draft_text(r, "D2") == "delta ten", "the text is saved as the continuation's draft"


# -- U7: a busy refusal queues what the start posted for the issuing chat --


def test_busy_refusal_after_switching_queues_with_the_model_the_start_posted():
    r = _run(
        """
  S.session = SESSIONS.A; input.value = 'hello';
  const p = send();
  await flush();
  S.session = SESSIONS.B; S.messages = [{role:'user', content:'b-row'}]; input.value = '';
  S.activeProfile = 'tab-profile';
  failStart('A', 409, 'Session already has an active stream');
  await p; await flush();
"""
    )
    ((sid, message, model, provider, profile),) = _named(r, "api.start")
    assert [sid, message, model, provider, profile] == ["A", "hello", "model-a", "prov-a", "pa"]
    ((queued_sid, entry),) = _named(r, "queueSessionMessage")
    assert queued_sid == "A"
    assert entry["text"] == "hello"
    assert [entry["model"], entry["model_provider"]] == [model, provider]
    assert _named(r, "loadSession") == [["A"]], "the jump back to the busy chat is unchanged"
    assert ["Current session is still running. Reconnected and queued your message.", None] in r["toasts"]


def test_busy_refusal_on_screen_queues_the_same_entry_as_before():
    r = _run(
        """
  S.session = SESSIONS.A; S.activeProfile = 'pa-active'; input.value = 'hello';
  const p = send();
  await flush();
  failStart('A', 409, 'Session already has an active stream');
  await p; await flush();
"""
    )
    assert _named(r, "api.start") == [["A", "hello", "model-a", "prov-a", "pa-active"]]
    assert _named(r, "queueSessionMessage") == [[
        "A", {"text": "hello", "files": [], "model": "model-a", "model_provider": "prov-a", "profile": "pa-active"},
    ]]
    assert _named(r, "loadSession") == [["A"]]


def test_busy_refusal_on_screen_keeps_a_model_picked_during_the_start():
    r = _run(
        """
  S.session = SESSIONS.A; S.activeProfile = 'pa-active'; input.value = 'hello';
  const p = send();
  await flush();
  S.session.model = 'model-b'; S.session.model_provider = 'prov-b';
  failStart('A', 409, 'Session already has an active stream');
  await p; await flush();
"""
    )
    ((_sid, entry),) = _named(r, "queueSessionMessage")
    assert [entry["model"], entry["model_provider"]] == ["model-b", "prov-b"]


def test_busy_refusal_while_the_next_chat_loads_keeps_a_model_picked_during_the_start():
    r = _run(
        """
  S.session = SESSIONS.A; S.activeProfile = 'pa-active'; input.value = 'hello';
  const p = send();
  await flush();
  S.session.model = 'model-b'; S.session.model_provider = 'prov-b';
  _loadingSessionId = 'B';   // the click on B is loading; S.session is still A
  failStart('A', 409, 'Session already has an active stream');
  await p; await flush();
"""
    )
    ((_sid, entry),) = _named(r, "queueSessionMessage")
    assert [entry["model"], entry["model_provider"]] == ["model-b", "prov-b"]


def test_busy_refusal_with_no_chat_on_screen_queues_with_the_model_the_start_posted():
    r = _run(
        """
  S.session = SESSIONS.A; input.value = 'hello';
  const p = send();
  await flush();
  S.session = null; S.messages = []; input.value = '';
  failStart('A', 409, 'Session already has an active stream');
  await p; await flush();
"""
    )
    ((_sid, entry),) = _named(r, "queueSessionMessage")
    assert [entry["model"], entry["model_provider"]] == ["model-a", "prov-a"]
