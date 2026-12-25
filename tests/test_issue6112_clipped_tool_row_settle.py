"""Regression coverage for #6112: a clipped tool row must not defeat the
bounded-settle transcript preservation.

Bounded (``msg_limit``) session responses clip oversized hidden tool results:
``api/routes.py`` keeps the first 4096 characters, appends a notice and declares
the pre-clip length in ``_content_original_chars``. The fully loaded visible
transcript still holds the original tool text, so the complete-content identity
key disagreed on an unchanged tool row and the restore dropped the unpersisted
trailing reply (direct and retry settlement) or the connection-interrupted
marker (``preserveVisibleOnShorterTerminalSnapshot``).

The cases below drive the real ``stream_end`` listener for the direct/retry
paths and the real ``_restoreSettledSession`` for the marker option, with the
bounded payload produced by the real server clipping helper.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from api.routes import _tool_message_for_limited_payload


REPO_ROOT = Path(__file__).parent.parent.resolve()
MESSAGES_JS = REPO_ROOT / "static" / "messages.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to execute message runtime tests")


_DRIVER = r"""
const fs = require('fs');

const src = fs.readFileSync(process.argv[2], 'utf8');
const scenario = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

function extractFunction(source, name) {
  const markers = [`async function ${name}(`, `function ${name}(`];
  let start = -1;
  for (const marker of markers) {
    start = source.indexOf(marker);
    if (start >= 0) break;
  }
  if (start < 0) {
    throw new Error(`missing ${name}`);
  }
  let i = source.indexOf('{', start);
  if (i < 0) {
    throw new Error(`missing function body for ${name}`);
  }
  let depth = 1;
  i++;
  while (i < source.length) {
    const ch = source[i];
    if (ch === '{') depth++;
    if (ch === '}') {
      depth--;
      if (depth === 0) return source.slice(start, i + 1);
    }
    i++;
  }
  throw new Error(`unterminated function body for ${name}`);
}

function extractFunctionByName(name) {
  return extractFunction(src, name);
}

// Extract the real production `stream_end` listener registration block from
// _wireSSE so the test can dispatch the ACTUAL registered handler.
function extractStreamEndListener(sourceText) {
  const marker = "source.addEventListener('stream_end'";
  const start = sourceText.indexOf(marker);
  if (start < 0) {
    throw new Error('missing stream_end listener registration');
  }
  const arrowIdx = sourceText.indexOf('=>', start);
  if (arrowIdx < 0) {
    throw new Error('missing arrow in stream_end listener');
  }
  const bodyStart = sourceText.indexOf('{', arrowIdx);
  if (bodyStart < 0) {
    throw new Error('missing body in stream_end listener');
  }
  let depth = 0;
  let i = bodyStart;
  for (; i < sourceText.length; i++) {
    const ch = sourceText[i];
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) break;
    }
  }
  let end = i + 1;
  while (end < sourceText.length && '); \n'.includes(sourceText[end])) end++;
  return sourceText.slice(start, end);
}

function installRuntimeHelpers() {
  const helpers = [
    "_isMarkerOnlyAssistantMessage",
    "_streamRecoveryControlMessageText",
    "_streamRecoveryControlMessage",
    "_filterRecoveryControlMessages",
    "_replaceMarkerOnlyAssistantWithStreamError",
    "_messageIdentityKey",
    "_messageAuthoritativeKey",
    "_carryForwardEphemeralTurnFields",
    "_isHistoricalAnchorActivityScene",
    "_isTerminalStreamErrorMarkerMessage",
    "_ensureSingleTerminalStreamErrorMarker",
    "_restoreSettledSession",
    "_scheduleStreamEndRecovery",
    "_runStreamEndRecovery",
    "_clearStreamEndRecovery",
  ];
  for (const helper of helpers) {
    const body = extractFunctionByName(helper);
    const factory = new Function(`${body}; return ${helper};`);
    globalThis[helper] = factory();
  }
}

function buildRuntime() {
  const activeSid = scenario.activeSid || 'session-6112';
  const streamId = scenario.streamId || 'stream-6112';
  const calls = [];
  const timers = [];
  globalThis.activeSid = activeSid;
  globalThis.streamId = streamId;
  globalThis.assistantText = false;
  globalThis.S = JSON.parse(JSON.stringify(scenario.state || {}));
  if (!globalThis.S.session) {
    globalThis.S.session = { session_id: activeSid };
  }
  if (!Object.prototype.hasOwnProperty.call(globalThis.S, 'activeStreamId')) {
    globalThis.S.activeStreamId = streamId;
  }
  globalThis.INFLIGHT = {};
  globalThis._EPHEMERAL_TURN_FIELDS = [
    '_turnUsage',
    '_turnDuration',
    '_turnTps',
    '_gatewayRouting',
    '_statusCard',
    '_anchor_stream_id',
    '_anchor_activity_scene',
  ];
  globalThis._isActiveSession = () => scenario.isActiveSession !== false;
  globalThis._isSessionCurrentPane = () => scenario.isSessionCurrentPane !== false;
  globalThis._isSessionActivelyViewed = () => !!scenario.isSessionActivelyViewed;
  globalThis._closeSource = () => calls.push('closeSource');
  globalThis._bailOutOfTerminalEventsFromStaleStream = () => false;
  globalThis._liveStreamEndScenePresent = () => false;
  globalThis._clearOwnerInflightState = () => calls.push('clearOwnerInflight');
  globalThis.clearLiveToolCards = () => calls.push('clearLiveToolCards');
  globalThis.removeThinking = () => calls.push('removeThinking');
  globalThis._flushReasoningToAnchor = () => calls.push('flushReasoning');
  globalThis._applyToAnchor = () => calls.push('applyToAnchor');
  globalThis._attachProjectedAnchorSceneToLastAssistant = () => calls.push('attachProjected');
  globalThis._hydrateTodosFromSession = () => calls.push('hydrateTodos');
  globalThis._scheduleAnchorRegistryCleanup = () => calls.push('scheduleAnchorRegistryCleanup');
  globalThis._smdEndParser = () => calls.push('smdEndParser');
  globalThis._markSessionCompletionUnread = () => calls.push('markCompletionUnread');
  globalThis._markSessionViewed = () => calls.push('markSessionViewed');
  globalThis.localStorage = {
    setItem: () => calls.push('setLocalStorageItem'),
    getItem: () => null,
    removeItem: () => calls.push('removeLocalStorageItem'),
  };
  globalThis._setActiveSessionUrl = () => calls.push('setActiveSessionUrl');
  globalThis.showToast = () => calls.push('showToast');
  globalThis._clearApprovalForOwner = () => calls.push('clearApprovalForOwner');
  globalThis._clearClarifyForOwner = () => calls.push('clearClarifyForOwner');
  globalThis._streamFadeCleanupReduceMotionListener = () => calls.push('streamFadeCleanup');
  globalThis._cancelThrottledSnapshotTimer = () => calls.push('cancelThrottledSnapshot');
  globalThis._clearAnchorProseIncrementalNode = () => calls.push('clearAnchorProse');
  globalThis._cancelAnimationFramePendingStreamRender = () => calls.push('cancelRaf');
  globalThis.finalizeThinkingCard = () => calls.push('finalizeThinkingCard');
  globalThis.syncTopbar = () => calls.push('syncTopbar');
  globalThis.renderMessages = () => calls.push('renderMessages');
  globalThis.renderSessionList = () => calls.push('renderSessionList');
  globalThis._setActivePaneIdleIfOwner = () => calls.push('setActivePaneIdle');
  globalThis.setBusy = () => calls.push('setBusy');
  globalThis.setComposerStatus = () => calls.push('setComposerStatus');
  globalThis.setStatus = () => calls.push('setStatus');
  globalThis._messageRenderableMessageCount = () => scenario.messageRenderableCount || 50;
  globalThis._currentMessageRenderWindowSize = () => scenario.currentWindowSize || 12;
  globalThis._messageRenderWindowSize = 20;
  globalThis._streamFinalized = !!scenario.streamFinalized;
  if (typeof scenario.oldestIdx === 'number') globalThis._oldestIdx = scenario.oldestIdx;
  if (typeof scenario.messagesTruncated === 'boolean') globalThis._messagesTruncated = scenario.messagesTruncated;
  globalThis._persistTimer = null;
  // Stream-end recovery module state (mirrors the module-scope lets).
  globalThis._terminalStateReached = false;
  globalThis._pendingStreamEndRecovery = false;
  globalThis._streamEndRecoveryAttempts = 0;
  globalThis._streamEndRecoveryTimer = null;
  globalThis._queueDrainSid = null;
  // Capture scheduled timers so the test can run the ACTUAL scheduled
  // _runStreamEndRecovery callback after the API settles.
  globalThis.setTimeout = (fn, delay) => { timers.push({ fn, delay }); return timers.length; };
  globalThis.clearTimeout = () => {};
  globalThis._finalizeStreamEndFallback = () => calls.push('finalizeFallback');
  let apiPayload = scenario.apiPayload || { session: null };
  globalThis.api = async () => apiPayload;
  globalThis.msgContent = undefined;
  globalThis._isPreservedCompressionTaskListMarkerOnlyText = () => false;

  const realRestore = globalThis._restoreSettledSession;
  const realSchedule = globalThis._scheduleStreamEndRecovery;
  const realClear = globalThis._clearStreamEndRecovery;
  const realRun = globalThis._runStreamEndRecovery;
  const restoreStatuses = [];
  globalThis._restoreSettledSession = async (s, o) => {
    const st = await realRestore(s, o);
    restoreStatuses.push(st);
    return st;
  };
  globalThis._scheduleStreamEndRecovery = (s, delay) => {
    calls.push('scheduleStreamEndRecovery');
    realSchedule(s, delay);
  };
  globalThis._clearStreamEndRecovery = () => {
    calls.push('clearStreamEndRecovery');
    realClear();
  };
  let recoveryFinished = false;
  globalThis._runStreamEndRecovery = async (s) => {
    await realRun(s);
    recoveryFinished = true;
    calls.push('runStreamEndRecovery');
  };

  return { calls, timers, restoreStatuses, setApiPayload: (p) => { apiPayload = p; }, getRecoveryFinished: () => recoveryFinished };
}

function snapshotMessages() {
  const messages = Array.isArray(S.messages) ? S.messages : [];
  return {
    messages: messages.map((m) => ({ role: m.role, content: m.content })),
    terminalMarkerCount: messages.filter(_isTerminalStreamErrorMarkerMessage).length,
  };
}

(async () => {
  installRuntimeHelpers();
  const runtime = buildRuntime();
  const { calls, timers, restoreStatuses } = runtime;
  const mode = scenario.mode || 'direct';

  if (mode === 'direct' || mode === 'retry') {
    // Register the REAL production stream_end handler on a fake source and
    // dispatch it exactly like the browser EventSource would.
    const streamEndBlock = extractStreamEndListener(src);
    const source = {
      listeners: {},
      addEventListener(type, fn) { this.listeners[type] = fn; },
      close() { calls.push('sourceClose'); },
    };
    eval(streamEndBlock);
    const streamEndHandler = source.listeners['stream_end'];
    if (!streamEndHandler) {
      throw new Error('stream_end handler was not registered on the fake source');
    }
    await streamEndHandler({ data: '{}' });
  }

  if (mode === 'retry') {
    // The first dispatch reported the stream active and scheduled the real
    // recovery; settle the API and run the ACTUAL scheduled callback.
    runtime.setApiPayload(scenario.apiPayloadSettled || scenario.apiPayload);
    if (timers.length) {
      timers[0].fn();
      for (let k = 0; k < 20 && !runtime.getRecoveryFinished(); k++) {
        await new Promise((r) => setImmediate(r));
      }
    }
  }

  if (mode === 'marker') {
    // The pre-existing terminal-error recovery option (#5224 / #7628).
    await _restoreSettledSession({}, { status: true, preserveVisibleOnShorterTerminalSnapshot: true });
  }

  const snap = snapshotMessages();
  console.log(JSON.stringify({
    mode,
    status: restoreStatuses[restoreStatuses.length - 1] || null,
    restoreStatuses,
    scheduled: timers.length > 0,
    recoveryFinished: runtime.getRecoveryFinished(),
    messages: snap.messages,
    terminalMarkerCount: snap.terminalMarkerCount,
    calls,
  }));
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    driver = tmp_path_factory.mktemp("issue6112_driver") / "driver.js"
    driver.write_text(_DRIVER, encoding="utf-8")
    # Keep the scenario on disk: a 4k-character tool row twice over would push
    # the scenario far past the Windows command-line budget.
    scenario = tmp_path_factory.mktemp("issue6112_scenario") / "scenario.json"
    return (str(driver), str(scenario))


def _run_scenario(driver_path, scenario: dict) -> dict:
    driver, scenario_path = driver_path
    Path(scenario_path).write_text(json.dumps(scenario), encoding="utf-8")
    command = [NODE, driver, str(MESSAGES_JS), scenario_path]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node driver failed: {result.stderr}")
    return json.loads(result.stdout.strip())


# ── scenario builders ─────────────────────────────────────────────────────────

ASSISTANT_TAIL = "unpersisted final reply"
CONNECTION_MARKER = (
    "**Connection interrupted:** The browser lost the live SSE connection before the response finished."
)


def _tool_text(length: int, filler: str = "t") -> str:
    text = (filler * (length - 8)) + "####END!"
    assert len(text) == length
    return text


def _clipped_tool_row(length: int, filler: str = "t") -> dict:
    """The bounded-server copy of an oversized tool result (real producer)."""
    row = {"role": "tool", "content": _tool_text(length, filler), "_ts": "tool1"}
    return _tool_message_for_limited_payload(dict(row))


def _visible_with_tool(length: int, filler: str = "t") -> list:
    return [
        {"role": "user", "content": "prompt 20", "_ts": "u20"},
        {"role": "assistant", "content": "answer 20", "_ts": "a20"},
        {"role": "user", "content": "prompt 21", "_ts": "u21"},
        {"role": "tool", "content": _tool_text(length, filler), "_ts": "tool1"},
        {"role": "assistant", "content": "answer 21", "_ts": "a21"},
        {"role": "user", "content": "prompt 23", "_ts": "u23"},
        {"role": "assistant", "content": ASSISTANT_TAIL, "_ts": "a23"},
    ]


def _settled_session(messages: list) -> dict:
    return {
        "session_id": "session-6112",
        "active_stream_id": None,
        "pending_user_message": None,
        "_messages_truncated": True,
        "_messages_offset": 40,
        "messages": messages,
    }


def _direct_or_retry_scenario(mode: str, visible: list, settled_messages: list) -> dict:
    scenario = {
        "mode": mode,
        "oldestIdx": 40,
        "messagesTruncated": True,
        "state": {
            "session": {"session_id": "session-6112", "message_count": 47},
            "messages": visible,
            "activeStreamId": "stream-6112",
        },
        "apiPayload": {"session": _settled_session(settled_messages)},
        "activeSid": "session-6112",
        "streamId": "stream-6112",
        "isActiveSession": True,
        "isSessionCurrentPane": True,
    }
    if mode == "retry":
        scenario["apiPayload"] = {
            "session": {
                "session_id": "session-6112",
                "active_stream_id": "stream-6112",
                "pending_user_message": None,
                "messages": settled_messages[:2],
            }
        }
        scenario["apiPayloadSettled"] = {"session": _settled_session(settled_messages)}
    return scenario


def _expected_tail(preserved: bool, settled_messages: list) -> list:
    if preserved:
        return settled_messages + [{"role": "assistant", "content": ASSISTANT_TAIL, "_ts": "a23"}]
    return settled_messages


def _observed(outcome: dict) -> list:
    return [(item["role"], item["content"]) for item in outcome["messages"]]


# ── the 4096/4097 boundary on the settled tool row ────────────────────────────

@pytest.mark.parametrize("mode", ["direct", "retry"])
def test_tool_row_at_the_clip_limit_keeps_the_visible_reply(driver_path, mode):
    """Exactly 4096 characters is not clipped, so the rows already compare:
    control for the boundary cases below."""
    length = 4096
    visible = _visible_with_tool(length)
    settled = [_tool_message_for_limited_payload(dict(m)) for m in visible[:-1]]
    assert not any(m.get("_content_truncated") for m in settled[3:4]), (
        "the 4096-character tool row must stay unclipped"
    )
    outcome = _run_scenario(driver_path, _direct_or_retry_scenario(mode, visible, settled))
    assert outcome["status"] == "restored"
    if mode == "retry":
        assert outcome["recoveryFinished"] is True
    assert _observed(outcome) == [
        (item["role"], item["content"]) for item in _expected_tail(True, settled)
    ], f"{mode}: the visible trailing reply must survive an unclipped tool row: {_observed(outcome)}"


@pytest.mark.parametrize("mode", ["direct", "retry"])
def test_clipped_tool_row_keeps_the_visible_reply(driver_path, mode):
    """One character past the limit the bounded response clips the tool row and
    declares its original length. The tool result did not change, so the
    restore must still keep the unpersisted trailing reply."""
    length = 4097
    visible = _visible_with_tool(length)
    settled = [_tool_message_for_limited_payload(dict(m)) for m in visible[:-1]]
    assert settled[3].get("_content_truncated") is True, "the 4097-character tool row must be clipped"
    assert settled[3].get("_content_original_chars") == length
    outcome = _run_scenario(driver_path, _direct_or_retry_scenario(mode, visible, settled))
    assert outcome["status"] == "restored"
    if mode == "retry":
        assert outcome["recoveryFinished"] is True
    assert _observed(outcome) == [
        (item["role"], item["content"]) for item in _expected_tail(True, settled)
    ], f"{mode}: a clipped but unchanged tool row must not drop the trailing reply: {_observed(outcome)}"


def test_clipped_tool_row_keeps_the_connection_interrupted_marker(driver_path):
    """Same boundary on the pre-existing preserveVisibleOnShorterTerminalSnapshot
    recovery (#5224 / #7628): the marker must survive a clipped tool row."""
    visible = _visible_with_tool(4097)[:4] + [
        {"role": "assistant", "content": "answer 21", "_ts": "a21"},
        {"role": "assistant", "content": CONNECTION_MARKER, "_ts": "err"},
    ]
    settled = [_tool_message_for_limited_payload(dict(m)) for m in visible[:-1]]
    assert settled[3].get("_content_truncated") is True
    outcome = _run_scenario(driver_path, {
        "mode": "marker",
        "oldestIdx": 40,
        "messagesTruncated": True,
        "state": {
            "session": {"session_id": "session-6112", "message_count": 47},
            "messages": visible,
            "activeStreamId": "stream-6112",
        },
        "apiPayload": {"session": _settled_session(settled)},
        "activeSid": "session-6112",
        "streamId": "stream-6112",
        "isActiveSession": True,
        "isSessionCurrentPane": True,
        "isSessionActivelyViewed": False,
    })
    assert outcome["status"] == "restored"
    assert outcome["terminalMarkerCount"] == 1, (
        f"the connection-interrupted marker must survive a clipped tool row: {_observed(outcome)}"
    )
    assert _observed(outcome) == [
        (item["role"], item["content"]) for item in settled + [{"role": "assistant", "content": CONNECTION_MARKER}]
    ]


def test_clipped_tool_row_with_a_different_result_adopts_the_snapshot(driver_path):
    """Negative control: the bounded tool result is genuinely different (a
    different tool output of the same declared size), so the restore must
    adopt the snapshot and drop the stale visible reply."""
    visible = _visible_with_tool(4097, filler="a")
    settled = _visible_with_tool(4097, filler="b")[:-1]
    settled = [_tool_message_for_limited_payload(dict(m)) for m in settled]
    assert settled[3].get("_content_truncated") is True
    assert settled[3].get("_content_original_chars") == 4097
    outcome = _run_scenario(driver_path, _direct_or_retry_scenario("direct", visible, settled))
    assert outcome["status"] == "restored"
    observed = _observed(outcome)
    assert observed == [(item["role"], item["content"]) for item in settled], (
        f"a genuinely different clipped tool result must replace the visible transcript: {observed}"
    )
    assert all(ASSISTANT_TAIL != content for _, content in observed)


def test_clipped_tool_row_with_a_shorter_declared_original_adopts_the_snapshot(driver_path):
    """Negative control on the declared length: the same retained prefix but a
    different pre-clip length is a different saved tool result."""
    visible = _visible_with_tool(4097)
    settled = [_tool_message_for_limited_payload(dict(m)) for m in visible[:-1]]
    settled[3] = dict(settled[3])
    settled[3]["_content_original_chars"] = 4098
    outcome = _run_scenario(driver_path, _direct_or_retry_scenario("direct", visible, settled))
    assert outcome["status"] == "restored"
    assert _observed(outcome) == [(item["role"], item["content"]) for item in settled], (
        "a different declared original length must be treated as a divergent tool result"
    )


def test_long_assistant_reply_tail_divergence_still_adopts_the_snapshot(driver_path):
    """The tool-row tolerance must not relax the full-content check for
    assistant replies: same length and same first 4096 chars, different tail."""
    visible = [
        {"role": "user", "content": "prompt 20", "_ts": "u20"},
        {"role": "assistant", "content": "a" * 4090 + "VISIBLE!!", "_ts": "a20"},
        {"role": "user", "content": "prompt 23", "_ts": "u23"},
        {"role": "assistant", "content": ASSISTANT_TAIL, "_ts": "a23"},
    ]
    settled = [
        {"role": "user", "content": "prompt 20", "_ts": "u20"},
        {"role": "assistant", "content": "a" * 4090 + "SERVER!!!", "_ts": "a20"},
        {"role": "user", "content": "prompt 23", "_ts": "u23"},
    ]
    outcome = _run_scenario(driver_path, _direct_or_retry_scenario("direct", visible, settled))
    assert outcome["status"] == "restored"
    observed = _observed(outcome)
    assert observed == [(item["role"], item["content"]) for item in settled], (
        f"a diverging long assistant reply must adopt the server snapshot: {observed}"
    )
