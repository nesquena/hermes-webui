"""Regression coverage for #9501: a lost chat-start response must not replay one Send.

The harness runs the production ``send()`` from ``static/messages.js`` together
with the production ``api()`` retry helper from ``static/workspace.js``.  The
mocked transport models the uncertain outcome described in the issue: the first
POST is accepted by the server, then the connection is lost before the response
arrives and fetch rejects with ``TypeError``.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from api.routes import _message_window_for_display
from tests import test_issue9237_forced_skill_retry as send_harness


ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _upsert_active_session_src() -> str:
    start = SESSIONS_JS.index("function upsertActiveSessionForLocalTurn(")
    end = SESSIONS_JS.index("\nfunction _sessionRowsWithActiveEphemeralSession", start)
    return SESSIONS_JS[start:end]


def _workspace_api_src() -> str:
    src = (ROOT / "static" / "workspace.js").read_text(encoding="utf-8")
    start = src.index("async function api(path,opts={}){")
    end = src.index("\nfunction recordClientSSEError", start)
    return src[start:end]


def _production_api_harness() -> str:
    harness = send_harness.HARNESS
    harness = harness.replace(
        "const INFLIGHT = {};",
        "const INFLIGHT = {};\nconst _allSessions = [];",
    )
    harness = harness.replace(
        "const document = {querySelector(){ return null; }};",
        "const document = {baseURI:'http://localhost/', querySelector(){ return null; }};",
    )
    start = harness.index("let plan = [];")
    end = harness.index("\n__DEFAULT_TITLE__", start)
    production_transport = r"""
let plan = [];
const fetchCalls = [];
const admissions = [];
const sessionReads = [];
const serverSession = {messages: [], activeStreamId: null, messageCount: 0, pendingUserMessage: ''};
const MODE = __MODE__;
const WINDOWED_FIXTURE = __WINDOWED_FIXTURE__;
if(WINDOWED_FIXTURE){
  serverSession.messages = WINDOWED_FIXTURE.full.map(row => ({...row}));
  serverSession.messageCount = serverSession.messages.length;
  S.session.message_count = serverSession.messageCount;
  S.messages = WINDOWED_FIXTURE.tail.map(row => ({...row}));
}
if(['repeat-missing','normalized-missing','repeat-success','repeat-timestamp-collision-finished','repeat-timestamp-collision-missing'].includes(MODE)){
  const priorText = MODE === 'normalized-missing' ? 'go on' : 'continue';
  serverSession.messages.push(
    {role:'user', content:priorText, timestamp:1},
    {role:'assistant', content:'done', timestamp:2},
  );
  serverSession.messageCount = serverSession.messages.length;
  S.session.message_count = serverSession.messageCount;
  S.messages = serverSession.messages.map(row => ({...row}));
}
if(typeof S.session.message_count !== 'number') S.session.message_count = serverSession.messageCount;
function jsonResponse(status, payload){
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: '',
    headers: {get(name){ return String(name).toLowerCase() === 'content-type' ? 'application/json' : null; }},
    text: async() => JSON.stringify(payload),
    json: async() => payload,
  };
}
async function fetch(url, opts){
  if(String(url).includes('/api/session?')){
    sessionReads.push({url:String(url)});
    if(MODE.includes('reload-failure')) throw new TypeError('network connection lost');
    if(MODE.includes('windowed') && MODE.includes('concurrent-missing') && !serverSession.concurrentAdvanced){
      // A previously active turn can settle while this POST is in flight. Its
      // assistant row advances the authoritative count without admitting this Send.
      serverSession.concurrentAdvanced = true;
      serverSession.messages.push({role:'assistant', content:'background completion', timestamp:50});
      serverSession.messageCount += 1;
    }
    return jsonResponse(200, {session: {
      ...SESSIONS.A,
      active_stream_id: serverSession.activeStreamId,
      message_count: serverSession.messageCount,
      pending_user_message: serverSession.pendingUserMessage,
      messages: serverSession.messages.map(row => ({...row})),
    }});
  }
  if(!String(url).includes('/api/chat/start')) throw new Error('unexpected fetch ' + url);
  const step = plan.shift() || {};
  if(step.switchTo) openChat(step.switchTo);
  const body = JSON.parse(opts.body);
  fetchCalls.push({session_id: body.session_id, message: body.message});
  if(step.start === 'reject500'){
    const err = new Error('boom');
    err.status = 500;
    throw err;
  }
  if(step.start === 'lost-finished'){
    admissions.push({session_id: body.session_id, message: body.message});
    serverSession.messages.push({role: 'user', content: body.message, timestamp:100 + serverSession.messageCount});
    serverSession.messageCount += 1;
    serverSession.activeStreamId = null;
    serverSession.pendingUserMessage = '';
    throw new TypeError('network connection lost');
  }
  if(fetchCalls.length === 1){
    if(!MODE.startsWith('missing')&&!MODE.endsWith('missing')){
      admissions.push({session_id: body.session_id, message: body.message});
      const deferredPending = MODE.includes('deferred');
      if(!deferredPending){
        serverSession.messages.push({role: 'user', content: body.message, timestamp:MODE.includes('timestamp-collision') ? 1 : (100 + serverSession.messageCount)});
        serverSession.messageCount += 1;
      }
      serverSession.activeStreamId = MODE.includes('active') ? 'stream-1' : null;
      serverSession.pendingUserMessage = MODE.includes('active') ? body.message : '';
    }
    if(MODE === 'success') return jsonResponse(200, {stream_id: 'stream-' + fetchCalls.length});
    // In the admitted modes the server accepted POST 1, but the connection reset
    // before its response reached the browser. In the missing mode admission never
    // happened. Fetch surfaces both possibilities as the same TypeError.
    throw new TypeError('network connection lost');
  }
  if(MODE === 'active'){
    return jsonResponse(409, {error: 'session already has an active stream'});
  }
  admissions.push({session_id: body.session_id, message: body.message});
  return jsonResponse(200, {stream_id: 'stream-' + fetchCalls.length});
}

function setComposerStatus(msg){ rec('setComposerStatus', String(msg)); }
function _clearRestoredGoalContinuationDraft(){ rec('_clearRestoredGoalContinuationDraft'); }

async function uploadPendingFiles(){
  const step = plan[0] || {};
  if(step.switchBeforeStart) openChat(step.switchBeforeStart);
  return [];
}

async function loadSession(sid, opts){
  rec('loadSession', sid, !!(opts && opts.force));
  if(MODE === 'active-switch-during-recovery'){
    openChat('B');
    input.value = 'hello';
    return;
  }
  if(MODE.endsWith('load-failure')) return;
  openChat(sid);
  S.messages = serverSession.messages.map(row => ({...row}));
  S.session = {...SESSIONS[sid], active_stream_id: serverSession.activeStreamId, message_count: serverSession.messageCount};
  S.activeStreamId = serverSession.activeStreamId;
  S.busy = !!serverSession.activeStreamId;
  if(serverSession.activeStreamId) attachLiveStream(sid, serverSession.activeStreamId, [], {reconnecting:true});
}

""" + _workspace_api_src()
    harness = harness[:start] + production_transport + harness[end:]
    return harness.replace("function upsertActiveSessionForLocalTurn(){}", _upsert_active_session_src())


def _windowed_repeat_fixture(normalized=False):
    target = "go on" if normalized else "continue"
    full = [
        {"role": "user", "content": target, "timestamp": 1},
        {"role": "assistant", "content": "done", "timestamp": 2},
    ]
    full.extend(
        {"role": "assistant", "content": f"tail filler {index}", "timestamp": 3 + index}
        for index in range(30)
    )
    tail, offset = _message_window_for_display(full, msg_limit=30, expand_renderable=True)
    assert tail
    assert offset > 0
    assert len(tail) < len(full)
    assert not any(row.get("role") == "user" and row.get("content") == target for row in tail)
    return {"full": full, "tail": tail, "offset": offset}


def _run_browser_send(mode, *steps):
    fixture = None
    if mode.startswith("windowed-repeat"):
        fixture = _windowed_repeat_fixture(False)
    elif mode.startswith("windowed-normalized"):
        fixture = _windowed_repeat_fixture(True)
    harness = _production_api_harness().replace("__MODE__", json.dumps(mode)).replace("__WINDOWED_FIXTURE__", json.dumps(fixture))
    script = (
        harness.replace("__STEPS__", json.dumps(list(steps)))
        .replace("__EDITOR__", json.dumps(send_harness.EDITOR))
        .replace("__DEFAULT_TITLE__", send_harness.DEFAULT_TITLE_SRC)
        .replace("__CURRENT_PANE__", send_harness.CURRENT_PANE_SRC)
        .replace("__DRAFT_HELPERS__", send_harness.DRAFT_HELPERS_SRC)
        .replace("__RECOVER_AND_RESTORE__", send_harness.RECOVER_AND_RESTORE_SRC)
        .replace("__SEND__", send_harness.SEND_SRC)
    )
    # Capture the optimistic count alongside the native composer snapshots.
    script = script.replace(
        "session: S.session && S.session.session_id, loading: _loadingSessionId});",
        "session: S.session && S.session.session_id, loading: _loadingSessionId, "
        "messageCount: S.session && S.session.message_count});",
    )
    # Include the transport observations in the harness result.
    script = script.replace(
        "console.log(JSON.stringify({calls, starts, drafts: DRAFTS, composer: input.value, snaps: SNAPS,\n                              session: S.session && S.session.session_id}));",
        "console.log(JSON.stringify({calls, starts, drafts: DRAFTS, composer: input.value, snaps: SNAPS,\n                              session: S.session && S.session.session_id, fetchCalls, admissions, messages: S.messages,\n                              inflight: Object.fromEntries(Object.entries(INFLIGHT).map(([sid,row])=>[sid,{streamId:row.streamId||null,reattach:!!row.reattach,messageCount:(row.messages||[]).length}])), busy: S.busy, activeStreamId: S.activeStreamId, sessionReads, pendingFiles: S.pendingFiles}));",
    )
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _queue_texts(result):
    return [call["args"][1] for call in result["calls"] if call["name"] == "queueSessionMessage"]


def test_lost_response_while_original_run_is_active_does_not_queue_a_duplicate():
    result = _run_browser_send("active", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert len(result["fetchCalls"]) == 1
    assert _queue_texts(result) == []
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]
    assert [call["args"] for call in result["calls"] if call["name"] == "attachLiveStream"] == [["A", "stream-1"]]
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_lost_response_after_original_run_finished_does_not_admit_a_second_turn():
    result = _run_browser_send("finished", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert len(result["fetchCalls"]) == 1
    assert _queue_texts(result) == []
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_lost_response_without_server_admission_restores_error_and_draft():
    result = _run_browser_send("missing", {"type": "hello"}, {"send": True})

    assert result["admissions"] == []
    assert len(result["fetchCalls"]) == 1
    assert _queue_texts(result) == []
    assert result["composer"] == "hello"
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == []
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_unadmitted_repeated_text_does_not_count_older_exchange_as_acceptance():
    result = _run_browser_send("repeat-missing", {"type": "continue"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "continue"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_unadmitted_normalized_text_collision_does_not_count_older_exchange():
    result = _run_browser_send("normalized-missing", {"type": "go   on"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "go   on"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_windowed_unadmitted_exact_repeat_does_not_count_revealed_older_row():
    result = _run_browser_send("windowed-repeat-missing", {"type": "continue"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "continue"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_windowed_unadmitted_normalized_repeat_does_not_count_revealed_older_row():
    result = _run_browser_send("windowed-normalized-missing", {"type": "go   on"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "go   on"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_windowed_admitted_repeat_is_fresh_when_authoritative_count_advances():
    result = _run_browser_send("windowed-repeat-finished", {"type": "continue"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_deferred_matching_pending_stream_accepts_without_committed_user_row():
    result = _run_browser_send("deferred-active", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]
    assert [call["args"] for call in result["calls"] if call["name"] == "attachLiveStream"] == [["A", "stream-1"]]
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_windowed_count_advance_without_new_user_row_is_not_current_submission_evidence():
    result = _run_browser_send("windowed-repeat-concurrent-missing", {"type": "continue"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "continue"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_windowed_normalized_count_advance_without_new_user_row_is_not_current_submission_evidence():
    result = _run_browser_send("windowed-normalized-concurrent-missing", {"type": "go   on"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "go   on"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_admitted_repeat_with_same_timestamp_identity_is_accepted_when_position_and_count_advance():
    result = _run_browser_send("repeat-timestamp-collision-finished", {"type": "continue"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert result["composer"] == ""
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_unadmitted_repeat_with_same_timestamp_identity_still_restores_draft():
    result = _run_browser_send("repeat-timestamp-collision-missing", {"type": "continue"}, {"send": True})

    assert result["admissions"] == []
    assert result["composer"] == "continue"
    assert any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_active_acceptance_load_failure_preserves_stream_recovery_binding():
    result = _run_browser_send("active-load-failure", {"type": "hello"}, {"send": True, "keepRecoveryOpen": True})

    assert len(result["admissions"]) == 1
    assert result["inflight"].get("A", {}).get("streamId") == "stream-1"
    assert result["inflight"]["A"]["reattach"] is True
    assert result["composer"] == ""
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_finished_acceptance_load_failure_settles_idle_without_duplicate_ready_draft():
    result = _run_browser_send("finished-load-failure", {"type": "hello"}, {"send": True, "keepRecoveryOpen": True})

    assert len(result["admissions"]) == 1
    assert "A" not in result["inflight"]
    assert result["busy"] is False
    assert result["composer"] == ""
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_rejected_send_optimistic_count_does_not_hide_retried_acceptance():
    result = _run_browser_send(
        "success",
        {"type": "hello"}, {"send": True, "start": "reject500"},
        {"send": True, "start": "lost-finished"},
    )

    assert [call["message"] for call in result["admissions"]] == ["hello"]
    assert len(result["fetchCalls"]) == 2
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]


def test_unadmitted_network_failure_optimistic_count_does_not_hide_retried_acceptance():
    result = _run_browser_send(
        "missing",
        {"snap": "before"},
        {"type": "hello"}, {"send": True, "keepRecoveryOpen": True},
        {"snap": "unadmitted"},
        {"send": True, "start": "lost-finished", "keepRecoveryOpen": True},
    )

    assert result["snaps"]["unadmitted"]["composer"] == "hello"
    assert result["snaps"]["unadmitted"]["messageCount"] == result["snaps"]["before"]["messageCount"] == 0
    assert [call["message"] for call in result["fetchCalls"]] == ["hello", "hello"]
    assert [call["message"] for call in result["admissions"]] == ["hello"]
    assert len(result["sessionReads"]) == 2
    assert result["composer"] == ""
    assert not result["drafts"].get("A", {}).get("text")
    assert _queue_texts(result) == []
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]


def test_unadmitted_initial_status_read_failure_restores_recoverable_intent_and_usable_composer():
    result = _run_browser_send(
        "missing-reload-failure",
        {"type": "hello"},
        {"stage": [{"name": "notes.txt", "path": "/tmp/notes.txt"}]},
        {"send": True, "cont": "goal-1", "keepRecoveryOpen": True},
    )

    assert result["admissions"] == []
    assert len(result["fetchCalls"]) == 1, "recovery must not automatically resend the uncertain POST"
    assert len(result["sessionReads"]) == 3, "the initial read plus two bounded reconciliation retries"
    assert result["busy"] is False
    assert result["activeStreamId"] is None
    assert result["composer"] == ""
    assert result["pendingFiles"] == []
    assert result["drafts"]["A"]["text"] == "hello"
    assert result["drafts"]["A"]["files"] == [{"name": "notes.txt", "path": "/tmp/notes.txt"}]
    assert result["drafts"]["A"]["contId"] == "goal-1"
    assert any(
        call["name"] == "setComposerStatus" and "Could not confirm whether your message went through" in call["args"][0]
        for call in result["calls"]
    )


def test_failed_status_read_followup_send_is_not_queued_or_automatically_replayed():
    result = _run_browser_send(
        "missing-reload-failure",
        {"type": "hello"},
        {"send": True, "keepRecoveryOpen": True},
        {"type": "follow-up"},
        {"send": True},
    )

    assert [call["message"] for call in result["fetchCalls"]] == ["hello", "follow-up"]
    assert [call["message"] for call in result["admissions"]] == ["follow-up"]
    assert _queue_texts(result) == []


def test_reload_failure_keeps_uncertain_send_out_of_the_composer():
    result = _run_browser_send("reload-failure", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert result["composer"] == ""
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == []
    assert any(call["args"] == ["Checking whether your message went through…"] for call in result["calls"] if call["name"] == "setComposerStatus")
    assert not any(row.get("role") == "assistant" and "Error:" in row.get("content", "") for row in result["messages"])


def test_accepted_offscreen_send_does_not_navigate_back_to_issuing_chat():
    result = _run_browser_send("active", {"type": "hello"}, {"send": True, "switchTo": "B"})

    assert len(result["admissions"]) == 1
    assert result["session"] == "B"
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == []
    assert result["drafts"].get("A", {}).get("text") != "hello"


def test_unadmitted_offscreen_send_restores_issuing_chat_draft_without_navigating():
    result = _run_browser_send("missing", {"type": "hello"}, {"send": True, "switchTo": "B"})

    assert result["admissions"] == []
    assert result["session"] == "B"
    assert result["drafts"].get("A", {}).get("text") == "hello"
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == []


def test_switching_chats_during_recovery_does_not_touch_visible_composer_or_continuation():
    result = _run_browser_send("active-switch-during-recovery", {"type": "hello"}, {"send": True})

    assert len(result["admissions"]) == 1
    assert result["session"] == "B"
    assert result["composer"] == "hello"
    assert [call["args"] for call in result["calls"] if call["name"] == "loadSession"] == [["A", True]]
    assert not any(call["name"] == "_clearRestoredGoalContinuationDraft" for call in result["calls"])


def test_unadmitted_offscreen_switch_before_start_uses_issuing_chat_baseline():
    result = _run_browser_send("repeat-missing", {"type": "continue"}, {"send": True, "switchBeforeStart": "B"})

    assert result["admissions"] == []
    assert result["session"] == "B"
    assert result["drafts"].get("A", {}).get("text") == "continue"


def test_deliberate_admitted_repeat_remains_a_distinct_user_intent():
    result = _run_browser_send(
        "repeat-success",
        {"type": "continue"}, {"send": True},
        {"type": "continue"}, {"send": True},
    )

    assert [call["message"] for call in result["admissions"]] == ["continue", "continue"]
    assert len(result["fetchCalls"]) == 2


def test_two_deliberate_sends_remain_distinct_user_intents():
    result = _run_browser_send(
        "success",
        {"type": "first"}, {"send": True},
        {"type": "second"}, {"send": True},
    )

    assert [call["message"] for call in result["admissions"]] == ["first", "second"]
    assert len(result["fetchCalls"]) == 2
