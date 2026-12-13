"""A delayed chat-start response must not overwrite a newer model pick (#9502).

The issue pins this shape exactly: chat A submits ``model-a``, the
``/api/chat/start`` response stays pending until t=20s (inside api()'s 30s
timeout), the user picks ``model-new`` at t=10s, and the old start response
then resolves with ``model-a``. These tests drive the production send(),
production api(), production picker change handler, production pending-pick
helpers, and the production current-pane check under a virtual clock. Only
fetch/server responses are mocked.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_extract import extract_function

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")
UI_JS = (ROOT / "static" / "ui.js").read_text(encoding="utf-8")
WORKSPACE_JS = (ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _cut_messages(start_marker: str, end_marker: str) -> str:
    start = MESSAGES_JS.index(start_marker)
    end = MESSAGES_JS.index(end_marker, start)
    return MESSAGES_JS[start:end]


SEND_SRC = _cut_messages("async function send(){", "\nasync function startRegeneration(")
CURRENT_PANE_SRC = extract_function(MESSAGES_JS, "_isSessionCurrentPane")
CHAT_PAYLOAD_SRC = "\n".join(
    extract_function(MESSAGES_JS, name)
    for name in ("_chatPayloadModel", "_chatPayloadModelProvider", "_chatPayloadModelState")
)
API_START = WORKSPACE_JS.index("async function api(path,opts={}){")
API_END = WORKSPACE_JS.index("\n\nfunction recordClientSSEError", API_START)
API_SRC = WORKSPACE_JS[API_START:API_END]
UI_HELPERS_SRC = "\n".join(
    extract_function(UI_JS, name)
    for name in (
        "_getOptionProviderId",
        "_providerFromModelValue",
        "_modelStateForSelect",
        "_readPersistedModelState",
        "_writePersistedModelState",
        "_pickerExplicitPickKey",
        "_rememberExplicitPickerPick",
        "_readExplicitPickerPick",
        "_clearExplicitPickerPick",
        "_modelProviderForSend",
        "_pendingSessionModelKey",
        "_rememberPendingSessionModel",
        "_readPendingSessionModel",
        "_clearPendingSessionModel",
        "_applyPendingSessionModelForSession",
        "_rememberSessionModelSelectionRevision",
        "_readSessionModelSelectionRevision",
    )
)
PICKER_START = BOOT_JS.index("$('modelSelect').onchange=async()=>{")
PICKER_END = BOOT_JS.index("\n$('msg').addEventListener", PICKER_START)
PICKER_ONCHANGE_SRC = BOOT_JS[PICKER_START:PICKER_END]


HARNESS = r"""
const scenario = __SCENARIO__;
const calls = [];
const startCalls = [];
const sessionUpdateCalls = [];
const plain = value => JSON.parse(JSON.stringify(value, (k, v) => v === undefined ? null : v));
const rec = (name, ...args) => calls.push({at: now, name, args: plain(args)});

// Virtual clock. The first chat/start answer is due at t=20s, while api()'s
// own production timeout remains 30s.
let now = 0;
let nextTimerId = 1;
let timerSeq = 0;
const timers = [];
Date.now = () => now;
function scheduleIn(delay, fn) {
  const timer = {id: nextTimerId++, at: now + Math.max(0, Number(delay) || 0), seq: timerSeq++, fn, cancelled: false};
  timers.push(timer);
  return timer.id;
}
function setTimeout(fn, delay) { return scheduleIn(delay, fn); }
function clearTimeout(id) {
  const timer = timers.find(t => t.id === id);
  if (timer) timer.cancelled = true;
}
function nextDueTimer(limit) {
  let best = null;
  for (const timer of timers) {
    if (timer.cancelled || timer.at > limit) continue;
    if (!best || timer.at < best.at || (timer.at === best.at && timer.seq < best.seq)) best = timer;
  }
  return best;
}
function runTimer(timer) {
  const idx = timers.indexOf(timer);
  if (idx >= 0) timers.splice(idx, 1);
  if (!timer.cancelled) timer.fn();
}
async function settle() {
  for (let i = 0; i < 100; i++) {
    await Promise.resolve();
    const due = nextDueTimer(now);
    if (due) runTimer(due);
  }
}
async function advanceTo(target) {
  while (true) {
    await settle();
    const next = timers.filter(t => !t.cancelled).sort((a, b) => a.at - b.at || a.seq - b.seq)[0];
    if (!next || next.at > target) break;
    now = next.at;
    runTimer(next);
  }
  now = target;
  await settle();
}

const localStore = new Map();
const sessionStore = new Map();
const localStorage = {
  getItem(k) { return localStore.has(k) ? localStore.get(k) : null; },
  setItem(k, v) { rec('localStorage.setItem', k, v); localStore.set(k, String(v)); },
  removeItem(k) { rec('localStorage.removeItem', k); localStore.delete(k); },
};
const sessionStorage = {
  getItem(k) { return sessionStore.has(k) ? sessionStore.get(k) : null; },
  setItem(k, v) { sessionStore.set(k, String(v)); },
  removeItem(k) { sessionStore.delete(k); },
};
const MODEL_STATE_KEY = 'hermes-webui-model-state';
const PENDING_SESSION_MODEL_PREFIX = 'hermes-webui-pending-session-model:';
const PENDING_SESSION_MODEL_MAX_AGE_MS = 10 * 60 * 1000;

function makeOption(value, provider) {
  return {value, dataset: {}, parentElement: {tagName: 'OPTGROUP', dataset: {provider}}};
}
const modelSelect = {
  value: 'model-a',
  options: [makeOption('model-a', 'prov-a'), makeOption('model-new', 'prov-new')],
};
const input = {value: scenario.firstText || 'hello'};
const A_SESSION = {
  session_id: 'A', workspace: '/a', profile: 'pa', model: 'model-a', model_provider: 'prov-a', title: 'Chat A',
};
const S = {
  session: A_SESSION,
  messages: [{role: 'user', content: 'a-row'}],
  pendingFiles: [], toolCalls: [], activeProfile: null, busy: false, activeStreamId: null,
};
const INFLIGHT = {};
const LIVE = {};
const _pendingSelections = [];
const COMMANDS = [];
const _AGENT_COMMANDS_RUN_ON_WEBUI = new Set();
let _loadingSessionId = null;
let _sendInProgress = false;
let _sendInProgressSid = null;
let _queueDrainSid = null;
let _approvalSessionId = null;
let _clarifySessionId = null;
let _projectPickerOpenEpoch = 0;
let _forcedSkillDirectivePending = null;
const location = {href: 'http://hermes.test/', pathname: '/session/A', search: ''};
const window = {
  _defaultModel: 'model-a', _activeProvider: 'prov-a', _defaultMessageMode: 'queue', location,
};
const document = {
  baseURI: 'http://hermes.test/', visibilityState: 'visible', hidden: false,
  querySelector() { return null; }, hasFocus() { return true; }, addEventListener() {},
};
const history = {replaceState(...args) { rec('history.replaceState', ...args); }};
const navigator = {onLine: true};
const $ = id => id === 'msg' ? input : (id === 'modelSelect' ? modelSelect : null);

function jsonResponse(payload) {
  return {
    ok: true, status: 200, statusText: 'OK',
    headers: {get(name) { return String(name).toLowerCase() === 'content-type' ? 'application/json' : null; }},
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  };
}
function fetch(url, opts = {}) {
  const pathname = new URL(url).pathname;
  const body = opts.body ? JSON.parse(opts.body) : null;
  if (pathname === '/api/session/update') {
    sessionUpdateCalls.push({at: now, body});
    return Promise.resolve(jsonResponse({session: {session_id: body.session_id}}));
  }
  if (pathname !== '/api/chat/start') return Promise.reject(new TypeError('unexpected fetch ' + pathname));
  startCalls.push({at: now, body});
  const first = startCalls.length === 1;
  const delay = first ? 20000 : 0;
  const effectiveModel = first ? scenario.firstEffectiveModel : body.model;
  const effectiveProvider = first ? scenario.firstEffectiveProvider : body.model_provider;
  return new Promise(resolve => {
    scheduleIn(delay, () => resolve(jsonResponse({
      stream_id: first ? 'stream-a' : 'stream-next',
      title: 'A title',
      effective_model: effectiveModel,
      effective_model_provider: effectiveProvider,
      pending_started_at: 123,
    })));
  });
}

function _normalizeGoalContinuationId(id) { return String(id || '').trim(); }
function _takeRestoredDraftGoalContinuationId() { return ''; }
function _composerTextWithPendingSelections() { return input.value; }
function _flushSelectionBlocksToComposer() {}
function shouldInterceptCompressionRecoveryContinuation() { return false; }
function _dismissHandoffHint() {}
function _clearStaleBusyStateBeforeSend() {}
function parseCommand(text) { const m = /^\/(\S+)\s*(.*)$/.exec(text); return m ? {name: m[1], args: m[2]} : null; }
async function getAgentCommandMetadata() { return null; }
async function getBundleCommandMetadata() { return null; }
async function resolveBundleCommand() { return null; }
function hideCmdDropdown() {}
function renderTray() {}
function autoResize() {}
function _clearComposerDraft() { return Promise.resolve(); }
function setComposerStatus(text) { rec('setComposerStatus', text); }
function clearLiveToolCards() { rec('clearLiveToolCards'); }
function renderMessages() { rec('renderMessages'); }
function setBusy(value) { rec('setBusy', value); S.busy = value; }
function ensureLiveWorklogShell() { rec('ensureLiveWorklogShell'); }
function appendThinking() { rec('appendThinking'); }
function _runOptionalPreStartUiStep(_label, fn) { if (fn) fn(); }
function _runOptionalPostStartUiStep(_label, fn) { if (fn) fn(); }
function upsertActiveSessionForLocalTurn(opts) { rec('upsertActiveSessionForLocalTurn', opts && opts.title); }
function renderSessionListFromCache() { rec('renderSessionListFromCache'); }
function startApprovalPolling(sid) { rec('startApprovalPolling', sid); }
function startClarifyPolling(sid) { rec('startClarifyPolling', sid); }
function _fetchYoloState(sid) { rec('_fetchYoloState', sid); }
function updateSendBtn() { rec('updateSendBtn'); }
function applySessionTitleUpdate(sid, title) { rec('applySessionTitleUpdate', sid, title); }
function _applyModelToDropdown(model, sel, provider) {
  rec('_applyModelToDropdown', model, provider);
  if (sel) sel.value = model;
  return true;
}
function syncTopbar() { rec('syncTopbar'); }
function syncModelChip() { rec('syncModelChip'); }
function syncReasoningChip() { rec('syncReasoningChip'); }
function showLiveRunStatus(sid) { rec('showLiveRunStatus', sid); }
function stopApprovalPolling() { rec('stopApprovalPolling'); }
function stopClarifyPolling() { rec('stopClarifyPolling'); }
function hideApprovalCard() { rec('hideApprovalCard'); }
function hideClarifyCard() { rec('hideClarifyCard'); }
function removeThinking() { rec('removeThinking'); }
function clearOptimisticSessionStreaming(sid) { rec('clearOptimisticSessionStreaming', sid); }
function renderSessionList() { rec('renderSessionList'); }
function markInflight(sid, streamId) { rec('markInflight', sid, streamId); }
function saveInflightState(sid, state) {
  rec('saveInflightState', sid, state && state.streamId, (state && state.messages || []).map(m => m.content));
}
function clearInflightState(sid) { rec('clearInflightState', sid); }
function queueSessionMessage(sid, payload) { rec('queueSessionMessage', sid, payload && payload.text); }
function _clearComposerAfterQueuedSelectionSend() {}
function updateQueueBadge(sid) { rec('updateQueueBadge', sid); }
function showToast(msg, ms, type) { rec('showToast', String(msg), ms, type); }
function _hydrateTodosFromSession() { rec('_hydrateTodosFromSession'); }
function _syncProviderQuotaForActiveContext() {}
function _restoreComposerDraftAfterFailedSend(text, files, sid) { rec('_restoreComposerDraftAfterFailedSend', text, sid); }
function attachLiveStream(sid, streamId) { rec('attachLiveStream', sid, streamId); LIVE[sid] = streamId; }
async function loadSession(sid) { rec('loadSession', sid); }
async function newSession() { throw new Error('unexpected newSession'); }
async function uploadPendingFiles() { return []; }
function t(key) { return key; }
function isOfflineBannerVisible() { return false; }
function _rememberComposerModelPick(model, provider) { rec('_rememberComposerModelPick', model, provider); }
function clearProfileTransitionReasoningContext() {}
function closeModelDropdown() {}
function _rememberEmptyComposerModelOverride() {}
function _applySessionContextMetadataUpdate(data) { rec('_applySessionContextMetadataUpdate', !!(data && data.session)); }
function _checkProviderMismatch() { return null; }

__UI_HELPERS__
__API__
__CHAT_PAYLOAD__
__CURRENT_PANE__
__PICKER_ONCHANGE__
__SEND__

function snapshotStorage() {
  return {
    legacy: localStore.get('hermes-webui-model') || null,
    persisted: localStore.get(MODEL_STATE_KEY) ? JSON.parse(localStore.get(MODEL_STATE_KEY)) : null,
  };
}
function snapshot(label) {
  return {
    label,
    at: now,
    session: plain(S.session),
    selectValue: modelSelect.value,
    storage: snapshotStorage(),
    pending: _readPendingSessionModel('A'),
    explicitPickerPick: _readExplicitPickerPick('A'),
  };
}

(async () => {
  const firstSend = send();
  await settle();
  if (startCalls.length !== 1) throw new Error('first /api/chat/start did not begin, count=' + startCalls.length);
  if (startCalls[0].at !== 0) throw new Error('first /api/chat/start did not begin at t=0');
  const beforePick = snapshot('before-pick');

  if (scenario.pick) {
    await advanceTo(10000);
    modelSelect.value = 'model-new';
    const pickPromise = modelSelect.onchange();
    await settle();
    await pickPromise;
  }
  const afterPick = snapshot('after-pick');

  if (scenario.foreignSameModelPick) {
    // A pick in another conversation is ordering evidence only for that other
    // session. Even though it selects the same model/provider A currently has,
    // it must not block effective-model reconciliation for A's older start.
    await advanceTo(10000);
    S.session = {session_id: 'B', workspace: '/b', model: 'model-b', model_provider: 'prov-b', title: 'Chat B'};
    modelSelect.value = 'model-a';
    const foreignPickPromise = modelSelect.onchange();
    await settle();
    await foreignPickPromise;
    S.session = {...A_SESSION};
    modelSelect.value = 'model-a';
  }

  if (scenario.roundTrip) {
    // A -> B -> A inside the SPA. The session-update accepted the pick before
    // navigation, so the accepted A reload already carries model-new. Production
    // loadSession() then calls _applyPendingSessionModelForSession('A'), whose
    // same-model/same-provider path consumes the one-shot pending marker.
    await advanceTo(11000);
    S.session = {session_id: 'B', workspace: '/b', model: 'model-b', model_provider: 'prov-b', title: 'Chat B'};
    _loadingSessionId = 'B';
    _loadingSessionId = 'A';
    S.session = {...A_SESSION, model: 'model-new', model_provider: 'prov-new'};
    _applyPendingSessionModelForSession('A');
    _loadingSessionId = null;
    modelSelect.value = 'model-new';
  }
  const afterRoundTrip = scenario.roundTrip ? snapshot('after-round-trip') : null;

  await advanceTo(20000);
  await firstSend;
  const afterStart = snapshot('after-start');

  // The live turn is finished before the next user send. The harness does not
  // drive SSE; clearing the same busy fields a terminal stream event clears is
  // enough to make the next send a new turn rather than a queued steer.
  S.busy = false;
  S.activeStreamId = null;
  delete S.session.active_stream_id;
  delete S.session.pending_started_at;
  input.value = 'next';
  const secondSend = send();
  await settle();
  await secondSend;

  console.log(JSON.stringify({
    calls, startCalls, sessionUpdateCalls, beforePick, afterPick, afterRoundTrip, afterStart,
    final: snapshot('final'),
    timerProof: {pickAt: scenario.pick ? 10000 : null, firstResponseAt: 20000, apiTimeoutMs: 30000},
  }));
})().catch(error => { console.error(error && error.stack || error); process.exit(1); });
"""


def _run(**scenario):
    scenario.setdefault("firstText", "hello")
    scenario.setdefault("firstEffectiveModel", "model-a")
    scenario.setdefault("firstEffectiveProvider", "prov-a")
    script = (
        HARNESS.replace("__SCENARIO__", json.dumps(scenario))
        .replace("__UI_HELPERS__", UI_HELPERS_SRC)
        .replace("__API__", API_SRC)
        .replace("__CHAT_PAYLOAD__", CHAT_PAYLOAD_SRC)
        .replace("__CURRENT_PANE__", CURRENT_PANE_SRC)
        .replace("__PICKER_ONCHANGE__", PICKER_ONCHANGE_SRC)
        .replace("__SEND__", SEND_SRC)
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_delayed_start_response_keeps_a_model_picked_while_it_was_pending():
    result = _run(pick=True)

    assert result["timerProof"] == {"pickAt": 10000, "firstResponseAt": 20000, "apiTimeoutMs": 30000}
    assert result["startCalls"][0]["at"] == 0
    assert result["startCalls"][0]["body"]["model"] == "model-a"
    assert result["startCalls"][0]["body"]["model_provider"] == "prov-a"
    assert result["afterPick"]["at"] == 10000
    assert result["afterPick"]["session"]["model"] == "model-new"
    assert result["afterPick"]["session"]["model_provider"] == "prov-new"
    assert result["afterPick"]["pending"] == {
        "model": "model-new",
        "model_provider": "prov-new",
    }
    assert result["sessionUpdateCalls"] == [
        {
            "at": 10000,
            "body": {
                "session_id": "A",
                "workspace": "/a",
                "model": "model-new",
                "model_provider": "prov-new",
            },
        }
    ]

    after_start = result["afterStart"]
    assert after_start["at"] == 20000
    assert after_start["session"]["model"] == "model-new"
    assert after_start["session"]["model_provider"] == "prov-new"
    assert after_start["selectValue"] == "model-new"
    assert after_start["storage"]["legacy"] == "model-new"
    assert after_start["storage"]["persisted"] == {"model": "model-new", "model_provider": "prov-new"}
    assert after_start["pending"] == {"model": "model-new", "model_provider": "prov-new"}

    assert len(result["startCalls"]) == 2
    assert result["startCalls"][1]["body"]["model"] == "model-new"
    assert result["startCalls"][1]["body"]["model_provider"] == "prov-new"
    assert result["startCalls"][1]["body"]["explicit_model_pick"] is True


def test_delayed_start_response_keeps_pick_after_navigation_roundtrip_consumes_pending_marker():
    result = _run(pick=True, roundTrip=True)

    assert result["timerProof"] == {"pickAt": 10000, "firstResponseAt": 20000, "apiTimeoutMs": 30000}
    assert result["afterPick"]["session"]["model"] == "model-new"
    assert result["afterRoundTrip"]["at"] == 11000
    assert result["afterRoundTrip"]["session"]["model"] == "model-new"
    assert result["afterRoundTrip"]["session"]["model_provider"] == "prov-new"
    assert result["afterRoundTrip"]["pending"] is None

    after_start = result["afterStart"]
    assert after_start["at"] == 20000
    assert after_start["session"]["model"] == "model-new"
    assert after_start["session"]["model_provider"] == "prov-new"
    assert after_start["selectValue"] == "model-new"
    assert after_start["storage"]["legacy"] == "model-new"
    assert after_start["storage"]["persisted"] == {"model": "model-new", "model_provider": "prov-new"}

    final = result["final"]
    assert final["session"]["model"] == "model-new"
    assert final["session"]["model_provider"] == "prov-new"
    assert final["selectValue"] == "model-new"
    assert final["storage"]["legacy"] == "model-new"
    assert final["storage"]["persisted"] == {"model": "model-new", "model_provider": "prov-new"}
    assert result["startCalls"][1]["body"]["model"] == "model-new"
    assert result["startCalls"][1]["body"]["model_provider"] == "prov-new"


def test_pick_in_another_session_does_not_block_effective_model_reconciliation():
    result = _run(
        pick=False,
        foreignSameModelPick=True,
        firstEffectiveModel="model-effective",
        firstEffectiveProvider="prov-effective",
    )

    assert result["sessionUpdateCalls"] == [
        {
            "at": 10000,
            "body": {
                "session_id": "B",
                "workspace": "/b",
                "model": "model-a",
                "model_provider": "prov-a",
            },
        }
    ]
    after_start = result["afterStart"]
    assert after_start["session"]["model"] == "model-effective"
    assert after_start["session"]["model_provider"] == "prov-effective"
    assert after_start["selectValue"] == "model-effective"
    assert after_start["storage"]["legacy"] == "model-effective"
    assert after_start["storage"]["persisted"] == {
        "model": "model-effective",
        "model_provider": "prov-effective",
    }


def test_delayed_start_response_still_reconciles_effective_model_without_a_newer_pick():
    result = _run(pick=False, firstEffectiveModel="model-effective", firstEffectiveProvider="prov-effective")

    after_start = result["afterStart"]
    assert after_start["session"]["model"] == "model-effective"
    assert after_start["session"]["model_provider"] == "prov-effective"
    assert after_start["selectValue"] == "model-effective"
    assert after_start["storage"]["legacy"] == "model-effective"
    assert after_start["storage"]["persisted"] == {
        "model": "model-effective",
        "model_provider": "prov-effective",
    }
    assert result["startCalls"][1]["body"]["model"] == "model-effective"
    assert result["startCalls"][1]["body"]["model_provider"] == "prov-effective"
