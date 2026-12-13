"""A send from another chat never joins a pending chat start (#9498).

send() takes a re-entry lock before its first await and holds it until
POST /api/chat/start settles. The lock used to be one global: a send issued in
chat B while chat A's start was still pending took the re-entry branch, queued
B's text into A (SESSION_QUEUES.A / hermes-queue-A), cleared B's composer and
never posted to B. The queued text was later sent into A.

Admission is now per chat. These tests run the real send(), the real lock
declarations and the real sidebar reader from static/ in node, with
/api/chat/start held open by deferred promises, and switch the visible chat
between sends the way a click lands during the await:

* B's text is posted to B, nothing is queued, and A's start still completes.
* Each send releases only its own lock, in either settlement order, so a second
  send in the same chat during its own start is still queued in that chat.
* A send from an empty pane starts its own chat instead of joining A.
* Controls that also pass on master: a second send in A itself is still queued
  in A, and a send that is still creating its chat still blocks a second one.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _cut(src: str, start_marker: str, end_marker: str) -> str:
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


SEND_SRC = _cut(MESSAGES_JS, "async function send(){", "\nasync function startRegeneration(")
# The real module-level lock declarations (and any helpers declared with them).
LOCK_SRC = _cut(MESSAGES_JS, "let _sendInProgress = false;", "\nconst _sessionTitleProvisionalBySid")
CURRENT_PANE_SRC = _cut(MESSAGES_JS, "function _isSessionCurrentPane(sid) {", "\nfunction _isSessionActivelyViewed(")
# A real reader of the lock: the sidebar keeps a chat's local-only row while its
# own start is pending.
KEEP_ROW_SRC = _cut(
    SESSIONS_JS,
    "function _shouldKeepLocalOnlyOptimisticSessionRow(local){",
    "\nfunction _dropStaleOptimisticSessionRow(",
)


HARNESS = r"""
const calls = [];
const out = {};
const plain = value => JSON.parse(JSON.stringify(value, (k, v) => v === undefined ? null : v));
const rec = (name, ...args) => calls.push({name, args: plain(args)});
const input = {value: ''};
const SESSIONS = {
  A: {session_id:'A', workspace:'/a', profile:'pa', model:'model-a', model_provider:'prov-a', title:'Chat A'},
  B: {session_id:'B', workspace:'/b', profile:'pb', model:'model-b', model_provider:'prov-b', title:'Chat B'},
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
const localStorage = {setItem(){}, removeItem(){}};
const history = {replaceState(){}};
const window = {_defaultModel:'model-a', _activeProvider:'prov-a', location:{pathname:'/', search:''}};
const document = {querySelector(){ return null; }};
const $ = id => id === 'msg' ? input : null;

function _normalizeGoalContinuationId(id){ return String(id||'').trim(); }
function _takeRestoredDraftGoalContinuationId(){ return ''; }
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
function renderTray(){}
function autoResize(){}
function _clearComposerDraft(sid, text){ rec('_clearComposerDraft', sid, text); return Promise.resolve(); }
function _clearComposerAfterQueuedSelectionSend(){
  rec('_clearComposerAfterQueuedSelectionSend', S.session && S.session.session_id, input.value);
  input.value = '';
}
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
function markInflight(sid, streamId){ rec('markInflight', sid, streamId); }
function saveInflightState(){}
function clearInflightState(){}
function queueSessionMessage(sid, payload){
  rec('queueSessionMessage', sid, payload && payload.text);
  rec('queueSessionMessage.keys', sid, Object.keys(payload).sort());
}
function updateQueueBadge(sid){ rec('updateQueueBadge', sid); }
function showToast(msg){ rec('showToast', String(msg)); }
function attachLiveStream(sid, streamId){ rec('attachLiveStream', sid, streamId); }
async function uploadPendingFiles(opts){ return []; }

// /api/chat/start stays open until the test settles it.
const pendingStarts = [];
async function api(url, opts){
  if(url !== '/api/chat/start') throw new Error('unexpected api ' + url);
  const body = JSON.parse(opts.body);
  rec('api.start', body.session_id, body.message);
  return new Promise((resolve, reject) => pendingStarts.push({sid:body.session_id, resolve, reject}));
}
function resolveStart(sid){
  const i = pendingStarts.findIndex(p => p.sid === sid);
  if(i < 0){ rec('resolveStart.missing', sid); return; }
  pendingStarts.splice(i, 1)[0].resolve({stream_id:'stream-' + sid});
}

// newSession() can be held open to model a send that is still creating its chat.
let newSessionGate = null;
function holdNewSession(){
  let release;
  const promise = new Promise(r => { release = r; });
  newSessionGate = {promise, release};
}
async function newSession(){
  rec('newSession');
  if(newSessionGate) await newSessionGate.promise;
  S.session = {session_id:'N', workspace:'/n', profile:'pn', model:'model-n', model_provider:'prov-n', title:'Untitled'};
  S.messages = [];
}

// What loadSession() leaves behind for an idle chat (or an empty pane).
function switchTo(sid, text){
  S.session = sid ? SESSIONS[sid] : null;
  S.messages = sid ? [{role:'user', content:sid + '-row'}] : [];
  S.busy = false;
  S.activeStreamId = null;
  input.value = text || '';
  rec('switch', sid);
}
function type(text){ input.value = text; }
async function flush(){ for(let i = 0; i < 5; i++) await new Promise(r => setImmediate(r)); }
// Whether chat `sid` still holds a send lock. Master has only the global pair, so
// ask it there too: these cases then fail on the bug, not on a missing helper.
function protectedNow(sid){ return typeof _sendInProgressFor === 'function' ? _sendInProgressFor(sid) : (_sendInProgress && _sendInProgressSid === sid); }
function keepsRow(sid){ return _shouldKeepLocalOnlyOptimisticSessionRow({session_id:sid}); }
function _isOptimisticFirstTurnSessionRow(){ return true; }
function lockState(){
  return {sendInProgress:_sendInProgress, sendInProgressSid:_sendInProgressSid,
          parked: typeof _parkedSendSids !== 'undefined' ? [..._parkedSendSids] : null};
}

__LOCK__
__CURRENT_PANE__
__KEEP_ROW__
__SEND__

(async () => {
__STEPS__
  console.log(JSON.stringify({calls, out, composer: input.value, lock: lockState(), pending: pendingStarts.map(p => p.sid)}));
})().catch(error => { console.error(error && error.stack || error); process.exit(1); });
"""


def _run(steps: str) -> dict:
    script = (
        HARNESS.replace("__LOCK__", LOCK_SRC)
        .replace("__CURRENT_PANE__", CURRENT_PANE_SRC)
        .replace("__KEEP_ROW__", KEEP_ROW_SRC)
        .replace("__SEND__", SEND_SRC)
        .replace("__STEPS__", steps)
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _named(result: dict, name: str) -> list:
    return [c["args"] for c in result["calls"] if c["name"] == name]


def _assert_lock_released(result: dict) -> None:
    assert result["pending"] == [], "every held /api/chat/start must have been settled"
    assert result["lock"]["sendInProgress"] is False
    assert result["lock"]["sendInProgressSid"] is None
    assert result["lock"]["parked"] in (None, []), "no send may keep a chat locked after it settled"


# A is sent and its start is left pending; the user opens idle chat B and sends.
A_PENDING_THEN_B_SENDS = """
  type('first in A');
  const pA = send();
  await flush();
  switchTo('B', 'message intended only for B');
  const pB = send();
  await flush();
"""


def test_send_from_idle_chat_while_another_start_is_pending_posts_to_its_own_chat():
    result = _run(
        A_PENDING_THEN_B_SENDS
        + """
  out.whileBothPending = {A: keepsRow('A'), B: keepsRow('B')};
  resolveStart('A');
  await pA;
  resolveStart('B');
  await pB;
"""
    )
    assert _named(result, "api.start") == [
        ["A", "first in A"],
        ["B", "message intended only for B"],
    ], "B's text must be posted to B, not held back by A's pending start"
    assert _named(result, "queueSessionMessage") == [], "nothing may be queued, least of all into A"
    assert not [args for args in _named(result, "_clearComposerDraft") if args == ["A", "message intended only for B"]], (
        "B's text must never be treated as a draft of A"
    )
    assert not [c for c in _named(result, "showToast") if c[0].startswith("Queued:")]
    assert _named(result, "attachLiveStream") == [["B", "stream-B"]], (
        "A finished off screen (reattached on return); B is on screen and attaches its own stream"
    )
    # Both chats are mid-start at once; the sidebar keeps each one's row.
    assert result["out"]["whileBothPending"] == {"A": True, "B": True}
    _assert_lock_released(result)


def test_a_settling_first_keeps_b_protected_against_its_own_second_send():
    result = _run(
        A_PENDING_THEN_B_SENDS
        + """
  resolveStart('A');
  await pA;
  await flush();
  out.afterA = {A: keepsRow('A'), B: keepsRow('B')};
  type('second in B');
  send();  // not awaited: a wrong admission would hold its own start open
  await flush();
  resolveStart('B');
  await pB;
"""
    )
    assert [args[0] for args in _named(result, "api.start")] == ["A", "B"], (
        "A's cleanup must not release B's lock: a second send in B during B's start is not a new start"
    )
    assert _named(result, "queueSessionMessage") == [["B", "second in B"]]
    assert result["out"]["afterA"] == {"A": False, "B": True}
    _assert_lock_released(result)


def test_b_settling_first_keeps_a_protected_against_its_own_second_send():
    result = _run(
        A_PENDING_THEN_B_SENDS
        + """
  resolveStart('B');
  await pB;
  await flush();
  out.afterB = {A: keepsRow('A'), B: keepsRow('B')};
  switchTo('A', 'second in A');
  send();  // not awaited: a wrong admission would hold its own start open
  await flush();
  resolveStart('A');
  await pA;
"""
    )
    assert [args[0] for args in _named(result, "api.start")] == ["A", "B"], (
        "B's cleanup must not release A's lock: a second send in A during A's start is not a new start"
    )
    assert _named(result, "queueSessionMessage") == [["A", "second in A"]]
    assert result["out"]["afterB"] == {"A": True, "B": False}
    _assert_lock_released(result)


def test_send_from_an_empty_pane_while_another_start_is_pending_starts_its_own_chat():
    result = _run(
        """
  type('first in A');
  const pA = send();
  await flush();
  switchTo(null, 'text for a new chat');
  const pN = send();
  await flush();
  resolveStart('A');
  await pA;
  resolveStart('N');
  await pN;
"""
    )
    assert _named(result, "newSession") == [[]]
    assert _named(result, "api.start") == [["A", "first in A"], ["N", "text for a new chat"]]
    assert _named(result, "queueSessionMessage") == []
    _assert_lock_released(result)


def test_control_a_second_send_in_the_same_chat_during_its_start_is_still_queued_there():
    result = _run(
        """
  type('first in A');
  const pA = send();
  await flush();
  type('second in A');
  send();  // not awaited: a wrong admission would hold its own start open
  await flush();
  resolveStart('A');
  await pA;
"""
    )
    assert _named(result, "api.start") == [["A", "first in A"]]
    assert _named(result, "queueSessionMessage") == [["A", "second in A"]]
    assert result["composer"] == ""
    _assert_lock_released(result)


def test_control_a_send_still_creating_its_chat_blocks_a_second_send():
    result = _run(
        """
  switchTo(null, 'first message');
  holdNewSession();
  const p1 = send();
  await flush();
  out.whileCreating = lockState();
  send();  // not awaited: a wrong admission would hold its own start open
  await flush();
  newSessionGate.release();
  await flush();
  resolveStart('N');
  await p1;
"""
    )
    assert _named(result, "newSession") == [[]], "a double send during the create must not create a second chat"
    assert _named(result, "api.start") == [["N", "first message"]]
    assert _named(result, "queueSessionMessage") == []
    assert result["out"]["whileCreating"]["sendInProgress"] is True
    _assert_lock_released(result)


def test_control_a_send_still_creating_its_chat_keeps_blocking_other_chats():
    """Only a lock bound to its chat steps aside. While a send is still creating
    its chat it cannot tell which chat it will start in, so it keeps blocking a
    send from another chat exactly as before (no second start meanwhile)."""
    result = _run(
        """
  switchTo(null, 'first message');
  holdNewSession();
  const p1 = send();
  await flush();
  switchTo('B', 'text typed in B');
  send();  // not awaited: a wrong admission would hold its own start open
  await flush();
  newSessionGate.release();
  await flush();
  resolveStart('N');
  await p1;
"""
    )
    assert _named(result, "newSession") == [[]]
    assert _named(result, "api.start") == [["N", "first message"]]
    assert not [args for args in _named(result, "queueSessionMessage") if args[0] == "N"]
    _assert_lock_released(result)


@pytest.mark.parametrize("token", ["", "cont-B"])
def test_slash_command_whose_lookup_outlasts_a_chat_switch_is_not_posted_anywhere(token):
    """A's start is pending. In B the user sends a slash command whose metadata
    lookup is slow, goes back to A, and the lookup resolves. B's send must not
    bind to A: A's lock is parked, so B's failure handling and `finally` would
    take A's protection and in-flight state away while A's start is still
    pending. Nothing is posted for B's command, and the send writes no draft of
    its own (the normal draft saves own B's composer), with or without a
    continuation token. A later send in C, and A's own start, still settle
    normally."""
    result = _run(
        """
  SESSIONS.C = {session_id:'C', workspace:'/c', profile:'pc', model:'model-c', model_provider:'prov-c', title:'Chat C'};
  globalThis._restoreComposerDraftIfUnchanged = (sid, text, files, cont) => rec('restoreIfUnchanged', sid, text, files, cont);
  globalThis._restoreComposerDraftAfterFailedSend = (text, files, sid) => rec('restoreAfterFailedSend', sid, text, files);
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  let nextCont = '';
  _takeRestoredDraftGoalContinuationId = () => { const id = nextCont; nextCont = ''; return id; };
  type('first in A');
  const pA = send();
  await flush();
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? {name:'deep-research', args:'task in B'} : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo('B', '/deep-research task in B');
  nextCont = '__TOKEN__';
  const pB = send();
  await flush();
  switchTo('A', '');
  S.busy = true;
  releaseMeta({available:true, command:null});
  await flush();
  switchTo('C', 'first in C');
  const pC = send();
  await flush();
  // Without the fix B's command started in A: fail that start, as a dropped
  // request would, so B's error path and `finally` run while A is pending.
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].reject(new Error('Network request failed'));
  await pB;
  await flush();
  out.pendingA = pendingStarts.some(p => p.sid === 'A');
  out.protectedA = protectedNow('A');
  out.hasInflightA = !!INFLIGHT.A;
  resolveStart('A');
  await pA;
  resolveStart('C');
  await pC;
""".replace("__TOKEN__", token)
    )
    assert _named(result, "api.start") == [["A", "first in A"], ["C", "first in C"]], "B's command must not be posted"
    assert _named(result, "restoreIfUnchanged") == [], "the send must not write B's draft itself"
    assert _named(result, "restoreAfterFailedSend") == [], "the send must not write B's draft itself"
    assert result["out"]["pendingA"] is True
    assert result["out"]["protectedA"] is True, "A is still pending, so its send must still be protected"
    assert result["out"]["hasInflightA"] is True, "A's optimistic turn must survive B's send"
    _assert_lock_released(result)


def test_slash_command_whose_lookup_outlasts_a_switch_to_an_idle_chat_is_not_posted_there():
    """No other start is pending. In B the user sends a slash command whose
    metadata lookup is slow and switches to C, an idle chat, before it resolves.
    B's command must not be posted into C, a chat the user never typed it in.
    Nothing is posted, the send writes no draft of its own, and a later send in
    C still goes to C."""
    result = _run(
        """
  SESSIONS.C = {session_id:'C', workspace:'/c', profile:'pc', model:'model-c', model_provider:'prov-c', title:'Chat C'};
  globalThis._restoreComposerDraftIfUnchanged = (sid, text, files, cont) => rec('restoreIfUnchanged', sid, text, files, cont);
  globalThis._restoreComposerDraftAfterFailedSend = (text, files, sid) => rec('restoreAfterFailedSend', sid, text, files);
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? {name:'deep-research', args:'task in B'} : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo('B', '/deep-research task in B');
  const pB = send();
  await flush();
  switchTo('C', '');
  releaseMeta({available:true, command:null});
  await flush();
  for(const p of pendingStarts.slice()) if(p.sid === 'C') resolveStart('C');
  await pB;
  await flush();
  out.startsAfterB = pendingStarts.map(p => p.sid);
  switchTo('C', 'first in C');
  const pC = send();
  await flush();
  resolveStart('C');
  await pC;
"""
    )
    assert _named(result, "api.start") == [["C", "first in C"]], "B's command must not be posted into C"
    assert result["out"]["startsAfterB"] == []
    assert _named(result, "restoreIfUnchanged") == [], "the send must not write B's draft itself"
    assert _named(result, "restoreAfterFailedSend") == [], "the send must not write B's draft itself"
    _assert_lock_released(result)


def test_slash_command_sent_with_no_chat_open_does_not_bind_to_a_pending_chat():
    """A's start is pending. With no chat open (for example right after a
    delete), the user sends a slash command whose metadata lookup is slow, then
    opens A, and the lookup resolves. There is no issuing chat to compare, but
    the send must still not bind to A: nothing is posted for it, and A keeps its
    protection and in-flight state until its own start settles."""
    result = _run(
        """
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  type('first in A');
  const pA = send();
  await flush();
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? {name:'deep-research', args:'task'} : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo(null, '/deep-research task');
  const pE = send();
  await flush();
  switchTo('A', '');
  S.busy = true;
  releaseMeta({available:true, command:null});
  await flush();
  // Without the fix the command started in A as a second, duplicate start:
  // settle it so this send finishes and the assertions below can report it.
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].resolve({stream_id:'stream-stray'});
  await pE;
  await flush();
  out.pendingA = pendingStarts.some(p => p.sid === 'A');
  out.protectedA = protectedNow('A');
  out.hasInflightA = !!INFLIGHT.A;
  resolveStart('A');
  await pA;
"""
    )
    assert _named(result, "api.start") == [["A", "first in A"]], "the command must not be posted into A"
    assert result["out"]["pendingA"] is True
    assert result["out"]["protectedA"] is True, "A is still pending, so its send must still be protected"
    assert result["out"]["hasInflightA"] is True, "A's optimistic turn must survive the stray send"
    _assert_lock_released(result)



@pytest.mark.parametrize(
    "a_composer, expected_composer",
    [
        ("", ""),  # A's saved draft is empty: opening A clears the textarea
        ("note typed in A", "note typed in A"),  # A's own draft replaces the text
        ("/deep-research task", ""),  # A has no draft record: the text is still showing
    ],
)
def test_slash_command_sent_with_no_chat_open_is_queued_into_the_pending_chat_it_lands_on(a_composer, expected_composer):
    """A's start is pending. With no chat open the user sends a slash command
    whose lookup is slow, then opens A. No chat issued the text, so no draft save
    keeps it, and opening A may replace the textarea with A's own draft. The text
    is queued into A, as master queued it, instead of being dropped: never posted
    as a second start, A's own draft is left alone, and the composer is cleared
    only while it still shows the queued text."""
    result = _run(
        """
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  type('first in A');
  const pA = send();
  await flush();
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? {name:'deep-research', args:'task'} : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo(null, '/deep-research task');
  const pE = send();
  await flush();
  switchTo('A', '__A_COMPOSER__');
  S.busy = true;
  releaseMeta({available:true, command:null});
  await flush();
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].resolve({stream_id:'stream-stray'});
  await pE;
  await flush();
  out.composerAfterSend = input.value;
  out.protectedA = protectedNow('A');
  resolveStart('A');
  await pA;
""".replace("__A_COMPOSER__", a_composer)
    )
    assert _named(result, "api.start") == [["A", "first in A"]], "the command must not be posted as a second start"
    assert _named(result, "queueSessionMessage") == [["A", "/deep-research task"]], "the command's text must not be lost"
    assert result["out"]["composerAfterSend"] == expected_composer
    assert result["out"]["protectedA"] is True, "A is still pending, so its send must still be protected"
    _assert_lock_released(result)


@pytest.mark.parametrize(
    "typed, setup",
    [
        (
            "/moa compare the plans",
            """
  parseCommand = text => text.startsWith('/') ? {name:'moa', args:'compare the plans'} : null;
  globalThis.getAgentCommandMetadata = async () => ({available:true, command:null});
  const realApi = api;
  api = async (url, opts) => { if(url === '/api/commands/moa/resolve'){ await gate; return {}; } return realApi(url, opts); };
""",
        ),
        (
            "/mybundle arg",
            """
  parseCommand = text => text.startsWith('/') ? {name:'mybundle', args:'arg'} : null;
  globalThis.getAgentCommandMetadata = async () => ({available:true, command:null});
  globalThis.getBundleCommandMetadata = async () => ({name:'mybundle'});
  globalThis.resolveBundleCommand = async () => { await gate; return {message:'expanded bundle prompt for arg'}; };
""",
        ),
    ],
)
def test_rewritten_slash_command_is_queued_as_typed_into_the_pending_chat(typed, setup):
    """/moa and bundle commands replace the send's text before it binds (the
    prompt without the command, or the bundle's expanded prompt). When such a
    send is queued into the pending chat it lands on, the entry must be the
    command as typed, so the drain runs it as a command again, and the composer
    still showing that command must be cleared, so a second Enter cannot queue
    it twice."""
    result = _run(
        """
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  type('first in A');
  const pA = send();
  await flush();
  let release;
  const gate = new Promise(r => { release = r; });
__SETUP__
  switchTo(null, '__TYPED__');
  const pE = send();
  await flush();
  switchTo('A', '__TYPED__');
  S.busy = true;
  release();
  await flush();
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].resolve({stream_id:'stream-stray'});
  await pE;
  await flush();
  out.composerAfterSend = input.value;
  resolveStart('A');
  await pA;
""".replace("__SETUP__", setup).replace("__TYPED__", typed)
    )
    assert _named(result, "api.start") == [["A", "first in A"]], "the command must not be posted as a second start"
    assert _named(result, "queueSessionMessage") == [["A", typed]], "the entry must be the command as typed"
    assert result["out"]["composerAfterSend"] == "", "the queued command must not stay in the composer"
    _assert_lock_released(result)

@pytest.mark.parametrize(
    ("typed", "parsed"),
    [
        ("/deep-research task", "{name:'deep-research', args:'task'}"),
        ("/moa compare the plans", "{name:'moa', args:'compare the plans'}"),
    ],
)
def test_queued_slash_send_keeps_its_continuation_token(typed, parsed):
    """A send carrying a goal-continuation token that is queued into the pending
    chat it lands on must keep the token on the queue entry, as the entry queue
    does (`_busyEntry`), so the drain re-posts it as a continuation rather than
    as a user turn. Covers a plain slash command and `/moa`, which rewrites the
    send's text before the guard."""
    result = _run(
        """
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  const _startApi = api;
  api = async (url, opts) => url === '/api/commands/moa/resolve' ? {} : _startApi(url, opts);
  queueSessionMessage = (sid, payload) => {
    rec('queueSessionMessage', sid, payload && payload.text);
    rec('queueSessionMessage.continuation', sid, payload && payload.goal_continuation_id || null);
  };
  type('first in A');
  const pA = send();
  await flush();
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? __PARSED__ : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo(null, '__TYPED__');
  const pE = send({goalContinuationId:'goal-7'});
  await flush();
  switchTo('A', '__TYPED__');
  S.busy = true;
  releaseMeta({available:true, command:null});
  await flush();
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].resolve({stream_id:'stream-stray'});
  await pE;
  await flush();
  out.composerAfterSend = input.value;
  resolveStart('A');
  await pA;
""".replace("__PARSED__", parsed).replace("__TYPED__", typed)
    )
    assert _named(result, "api.start") == [["A", "first in A"]], "the command must not be posted as a second start"
    assert _named(result, "queueSessionMessage") == [["A", typed]], "the entry must be the command as typed"
    assert _named(result, "queueSessionMessage.continuation") == [["A", "goal-7"]], "the continuation token must ride with the queued entry"
    assert result["out"]["composerAfterSend"] == ""
    _assert_lock_released(result)

@pytest.mark.parametrize(
    ("a_composer", "expect_retire"),
    [
        ("/moa compare the plans", True),
        ("/moa compare the plans\n", True),
        ("note typed in A", False),
    ],
)
def test_queued_slash_send_retires_a_saved_draft_only_if_it_is_that_text(a_composer, expect_retire):
    """When the composer still shows the queued text after the chat opens, that
    text may also be the chat's saved draft; left there, removing the entry from
    the queue and reloading brings it back. The branch retires it with the
    server-side compare-and-clear, never the unconditional clear: while the chat
    is still loading, the textarea can show this text before the chat's own,
    different draft is restored, and that draft must survive. When the composer
    shows something else (the chat's own draft), no draft is touched."""
    result = _run(
        """
  globalThis._sendOwnerLabel = title => title;
  globalThis._sendOwnerIsNewChat = () => false;
  globalThis.t = key => key;
  globalThis._composerDraftRevision = sid => 3;
  globalThis._clearComposerDraftIfUnchanged = (sid, text, files, rev) => { rec('_clearComposerDraftIfUnchanged', sid, text, files, rev); return Promise.resolve(true); };
  const _startApi = api;
  api = async (url, opts) => url === '/api/commands/moa/resolve' ? {} : _startApi(url, opts);
  type('first in A');
  const pA = send();
  await flush();
  let releaseMeta;
  const metadata = new Promise(r => { releaseMeta = r; });
  parseCommand = text => text.startsWith('/') ? {name:'moa', args:'compare the plans'} : null;
  globalThis.getAgentCommandMetadata = () => metadata;
  switchTo(null, '/moa compare the plans');
  const pE = send();
  await flush();
  switchTo('A', __A_COMPOSER_JSON__);
  S.busy = true;
  releaseMeta({available:true, command:null});
  await flush();
  const stray = pendingStarts.findIndex((p, index) => p.sid === 'A' && index !== 0);
  if(stray >= 0) pendingStarts.splice(stray, 1)[0].resolve({stream_id:'stream-stray'});
  await pE;
  await flush();
  out.composerAfterSend = input.value;
  resolveStart('A');
  await pA;
""".replace("__A_COMPOSER_JSON__", json.dumps(a_composer))
    )
    assert _named(result, "queueSessionMessage") == [["A", "/moa compare the plans"]]
    retired = _named(result, "_clearComposerDraftIfUnchanged")
    if expect_retire:
        assert retired == [["A", a_composer, [], 3]], "the saved raw draft must be compare-and-cleared"
        assert result["out"]["composerAfterSend"] == ""
    else:
        assert retired == [], "the chat's own draft must not be touched"
        assert result["out"]["composerAfterSend"] == "note typed in A"
    assert _named(result, "_clearComposerDraft") == [["A", "first in A"]], "only the first send may clear a draft unconditionally"
    keys = _named(result, "queueSessionMessage.keys")
    assert len(keys) == 1 and keys[0][0] == "A" and "goal_continuation_id" not in keys[0][1]
    assert _named(result, "updateQueueBadge") == [["A"]]
    assert _named(result, "showToast") == [['Queued: "/moa compare the plans"']]
    _assert_lock_released(result)


def test_reopened_parked_chat_keeps_attachments_in_the_reentrant_queue():
    """Refocusing a parked lock must retain the early queue path, including files."""
    result = _run(
        """
  type('first in A');
  const pA = send();
  await flush();
  switchTo('B', 'first in B');
  const pB = send();
  await flush();
  resolveStart('B');
  await pB;
  switchTo('A', 'follow-up with attachment');
  S.pendingFiles = [{name:'notes.txt', path:'/attachments/notes.txt'}];
  queueSessionMessage = (sid, payload) => rec('queue.files', sid, payload.files);
  await send();
  resolveStart('A');
  await pA;
"""
    )
    assert _named(result, "queue.files") == [["A", [{"name": "notes.txt", "path": "/attachments/notes.txt"}]]]
    _assert_lock_released(result)

def test_every_lock_reader_asks_about_its_own_chat():
    """The four readers used to compare against the one global sid, so a second
    chat's send would have taken the first chat's start-window protection away."""
    readers = {
        "messages.js idle recovery": _cut(MESSAGES_JS, "function _bindSidebarIdleRecovery(live){", "pending=request;"),
        "sessions.js idle reconcile": _cut(
            SESSIONS_JS, "function _reconcileActiveSessionIdleStateFromList(serverRows) {", "const serverRow="
        ),
        "sessions.js inflight purge": _cut(SESSIONS_JS, "for (const sid of Object.keys(INFLIGHT)) {", "if (!sessionsById.has(sid))"),
        "sessions.js optimistic row": KEEP_ROW_SRC,
    }
    for name, src in readers.items():
        assert "_sendInProgressFor(" in src, f"{name} must ask whether ITS chat has a send in flight"
        assert not re.search(r"===\s*_sendInProgressSid", src), f"{name} still compares against the single global sid"
