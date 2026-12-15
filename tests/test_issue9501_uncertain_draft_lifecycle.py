"""Draft-lifecycle regressions for uncertain chat-start recovery (#9501)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import test_cross_session_message_load_isolation as load_harness


ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS = (ROOT / "static" / "messages.js").read_text(encoding="utf-8")
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _extract(name: str, source: str = SESSIONS_JS) -> str:
    return load_harness._extract_function(source, name)


def _extract_or_fallback(name: str, fallback: str) -> str:
    try:
        return _extract(name)
    except AssertionError:
        return fallback


DRAFT_HELPERS_SRC = "\n".join(
    [
        load_harness.COMPOSER_DRAFT_HELPERS_SRC,
        _extract("_saveComposerDraft"),
        _extract_or_fallback(
            "_markComposerDraftUnrestoredRecovery",
            "function _markComposerDraftUnrestoredRecovery() {}",
        ),
        _extract_or_fallback(
            "_hasComposerDraftUnrestoredRecovery",
            "function _hasComposerDraftUnrestoredRecovery() { return false; }",
        ),
        _extract_or_fallback(
            "_clearComposerDraftUnrestoredRecovery",
            "function _clearComposerDraftUnrestoredRecovery() {}",
        ),
        _extract_or_fallback(
            "_composerDraftUnrestoredRecoveryMatches",
            "function _composerDraftUnrestoredRecoveryMatches() { return false; }",
        ),
    ]
)
PRESERVE_RECOVERY_SRC = load_harness._extract_function(MESSAGES_JS, "_preserveUncertainChatStartDraft")


def _lifecycle_prefix() -> str:
    prefix = load_harness._NODE_SCRIPT_TEMPLATE.split("const API_BEACON_META", 1)[0]
    prefix = prefix.replace(
        "let _composerDraftIntentSequence = 0;",
        "let _composerDraftIntentSequence = 0;\nconst _composerDraftUnrestoredRecoveryBySid = new Map();",
    )
    prefix = prefix.replace("  globalThis._saveComposerDraftNow = () => Promise.resolve();\n", "")
    prefix = prefix.replace("  globalThis._restoreComposerDraft = () => {};\n", "")
    return (
        prefix.replace("__COMPOSER_DRAFT_HELPERS_SRC__", DRAFT_HELPERS_SRC)
        .replace("__INFLIGHT_HAS_VISIBLE_STATE_SRC__", load_harness.INFLIGHT_HAS_VISIBLE_STATE_SRC)
        .replace("__SELECT_LIVE_RECOVERY_INFLIGHT_SRC__", load_harness.SELECT_LIVE_RECOVERY_INFLIGHT_SRC)
        .replace("__MERGE_PENDING_SESSION_MESSAGE_SRC__", load_harness.MERGE_PENDING_SESSION_MESSAGE_SRC)
        .replace("__LOAD_SESSION_SRC__", load_harness.LOAD_SESSION_SRC)
        .replace("__ENSURE_MESSAGES_LOADED_SRC__", load_harness.ENSURE_MESSAGES_LOADED_SRC)
    )


def _run_lifecycle(mode: str) -> dict:
    script = _lifecycle_prefix() + r'''
''' + PRESERVE_RECOVERY_SRC + r'''

async function flushMicrotasks(times=12) {
  for (let index = 0; index < times; index++) await Promise.resolve();
}

async function runLifecycle(mode) {
  createEnvironment();
  _composerDraftKnownPayloadSessions.clear();
  _composerDraftRestoreSuppressedUntilBySid.clear();
  _composerDraftLocalFallbackBySid.clear();
  _composerDraftLatestIntentSequenceBySid.clear();
  _composerDraftPostPromisesBySid.clear();
  _composerDraftRevBySid.clear();
  _composerDraftLastPayloadBySid.clear();
  _composerDraftUnrestoredRecoveryBySid.clear();

  const originalFile = {name:'notes.txt', path:'/tmp/notes.txt'};
  const newerFile = {name:'newer.txt', path:'/tmp/newer.txt'};
  const serverDrafts = {A:{text:'', files:[]}, B:{text:'', files:[]}};
  const draftWrites = [];
  const draftRequests = [];
  globalThis.api = async (path, opts={}) => {
    if (path === '/api/session/draft') {
      const body = JSON.parse(opts.body || '{}');
      draftWrites.push(body);
      const request = {body};
      request.promise = new Promise((resolve) => { request.resolve = resolve; });
      draftRequests.push(request);
      return request.promise;
    }
    const url = new URL(String(path), 'http://example.test');
    const sid = url.searchParams.get('session_id');
    if (url.searchParams.get('messages') === '0') {
      return {session:{
        session_id:sid, message_count:0, active_stream_id:null, profile:'default',
        composer_draft:serverDrafts[sid] || {text:'', files:[]},
      }};
    }
    if (url.searchParams.get('messages') === '1') {
      return {session:{
        session_id:sid, messages:[], message_count:0, tool_calls:[],
        _messages_truncated:false, _messages_offset:0,
      }};
    }
    throw new Error('unexpected api ' + path);
  };
  const resolveDraftWrites = () => {
    for (const request of draftRequests) {
      if (!request.resolved) {
        request.resolved = true;
        serverDrafts[request.body.session_id] = {
          text:request.body.text || '', files:request.body.files || [],
          goal_continuation_id:request.body.goal_continuation_id || '',
        };
        request.resolve({session_id:request.body.session_id});
      }
    }
  };

  S.session = {session_id:'A', message_count:0, profile:'default', composer_draft:null};
  S.pendingFiles = [originalFile];
  $('msg').value = 'original submission';
  _saveComposerDraft('A', 'original submission', [originalFile]);
  $('msg').value = '';
  const clearPromise = _clearComposerDraft('A', 'original submission', [originalFile]);
  const authority = {
    intentSequence:Number(_composerDraftLatestIntentSequenceBySid.get('A')) || 0,
    revision:Number(_composerDraftRevision('A')) || 0,
  };

  let loadPromise = null;
  if (mode === 'blank-switch') {
    resolveDraftWrites();
    await clearPromise;
    S.pendingFiles = [];
    _preserveUncertainChatStartDraft(
      'original submission', [originalFile], 'A', Promise.resolve(), 'goal-1', authority,
    );
    await flushMicrotasks();
    resolveDraftWrites();
    await flushMicrotasks();
    $('msg').value = '';
    S.pendingFiles = [];
    loadPromise = loadSession('B');
    await flushMicrotasks(4);
    resolveDraftWrites();
    await loadPromise;
    resolveDraftWrites();
    await flushMicrotasks();
    const returning = loadSession('A');
    await flushMicrotasks(4);
    resolveDraftWrites();
    await returning;
    resolveDraftWrites();
    await flushMicrotasks(20);
  } else if (mode === 'early-blank-switch') {
    S.pendingFiles = [];
    loadPromise = loadSession('B');
    await flushMicrotasks(4);
    resolveDraftWrites();
    await clearPromise;
    await flushMicrotasks(8);
    resolveDraftWrites();
    await loadPromise;
    resolveDraftWrites();
    await flushMicrotasks(8);
    S.pendingFiles = [];
    _preserveUncertainChatStartDraft(
      'original submission', [originalFile], 'A', clearPromise, 'goal-1', authority,
    );
    await flushMicrotasks(20);
    resolveDraftWrites();
    await flushMicrotasks(20);
  } else if (mode === 'same-text-newer-offscreen') {
    resolveDraftWrites();
    await clearPromise;
    await flushMicrotasks(8);
    $('msg').value = 'original submission';
    S.pendingFiles = [originalFile];
    _saveComposerDraft('A', 'original submission', [originalFile]);
    loadPromise = loadSession('B');
    await flushMicrotasks(4);
    resolveDraftWrites();
    await loadPromise;
    resolveDraftWrites();
    await flushMicrotasks(8);
    _preserveUncertainChatStartDraft(
      'original submission', [originalFile], 'A', clearPromise, 'goal-1', authority,
    );
    await flushMicrotasks(20);
    resolveDraftWrites();
    await flushMicrotasks(20);
  } else {
    resolveDraftWrites();
    await clearPromise;
    await flushMicrotasks(8);
    $('msg').value = 'newer follow-up';
    S.pendingFiles = [newerFile];
    _saveComposerDraft('A', 'newer follow-up', [newerFile]);
    loadPromise = loadSession('B');
    await flushMicrotasks(4);
    resolveDraftWrites();
    await loadPromise;
    resolveDraftWrites();
    await flushMicrotasks(8);
    _preserveUncertainChatStartDraft(
      'original submission', [originalFile], 'A', clearPromise, 'goal-1', authority,
    );
    await flushMicrotasks(20);
    resolveDraftWrites();
    await flushMicrotasks(20);
  }

  return {
    mode,
    writes:draftWrites,
    composer:$('msg').value,
    activeSid:S.session && S.session.session_id,
    serverDraftA:serverDrafts.A,
    recoveryHeld:_hasComposerDraftUnrestoredRecovery('A'),
    errors:toastCalls.slice(),
  };
}

(async () => {
  const keepalive = setInterval(() => {}, 1000);
  try {
    const mode = '__MODE__';
    const result = await runLifecycle(mode);
    console.log(JSON.stringify(result));
  } finally {
    clearInterval(keepalive);
  }
})().catch((error) => {
  console.error(error && error.stack || error);
  process.exit(1);
});
'''
    script = script.replace('__MODE__', mode)
    proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"node harness failed:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_uncertain_recovery_survives_unchanged_blank_departure_flush():
    result = _run_lifecycle("blank-switch")

    assert [write["text"] for write in result["writes"] if write["session_id"] == "A"] == [
        "", "original submission"
    ]
    recovery_write = result["writes"][1]
    assert recovery_write["goal_continuation_id"] == "goal-1"
    assert {key: recovery_write["files"][0][key] for key in ("name", "path")} == {
        "name": "notes.txt", "path": "/tmp/notes.txt"
    }
    assert result["activeSid"] == "A"
    assert result["composer"] == "original submission"
    assert result["serverDraftA"]["text"] == "original submission"
    assert result["serverDraftA"]["goal_continuation_id"] == "goal-1"
    assert result["recoveryHeld"] is False


def test_late_uncertain_recovery_does_not_overwrite_newer_offscreen_draft():
    result = _run_lifecycle("late-newer-offscreen")

    assert [write["text"] for write in result["writes"] if write["session_id"] == "A"] == [
        "", "newer follow-up"
    ]
    assert result["serverDraftA"]["text"] == "newer follow-up"
    assert result["serverDraftA"]["goal_continuation_id"] == ""
    assert {key: result["serverDraftA"]["files"][0][key] for key in ("name", "path")} == {
        "name": "newer.txt", "path": "/tmp/newer.txt"
    }
    assert result["recoveryHeld"] is False


def test_late_uncertain_recovery_survives_unchanged_blank_offscreen_flush():
    result = _run_lifecycle("early-blank-switch")

    assert [write["text"] for write in result["writes"] if write["session_id"] == "A"] == [
        "", "", "original submission"
    ]
    assert result["serverDraftA"]["text"] == "original submission"
    assert result["serverDraftA"]["goal_continuation_id"] == "goal-1"
    assert {key: result["serverDraftA"]["files"][0][key] for key in ("name", "path")} == {
        "name": "notes.txt", "path": "/tmp/notes.txt"
    }
    assert result["recoveryHeld"] is True


def test_late_uncertain_recovery_does_not_reclaim_same_text_continuation_ownership():
    result = _run_lifecycle("same-text-newer-offscreen")

    writes = [write for write in result["writes"] if write["session_id"] == "A"]
    assert [(write["text"], write["goal_continuation_id"]) for write in writes] == [
        ("", ""), ("original submission", "")
    ]
    assert result["serverDraftA"]["text"] == "original submission"
    assert result["serverDraftA"]["goal_continuation_id"] == ""
    assert result["recoveryHeld"] is False
