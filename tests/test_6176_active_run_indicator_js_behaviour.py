"""Behavioural tests for the active-run indicator dot — execute the actual
_updateActiveRunDot(), _isSessionEffectivelyStreaming(), and setBusy()
functions via Node.js against mocked DOM/S/INFLIGHT/sessions state.

Tests cover:
  - Dot shows on setBusy(true) and clears on setBusy(false)
  - Dot reflects server truth across sessions (_allSessions is_streaming)
  - Dot reflects local background streams in INFLIGHT
  - _purgeStaleInflightEntries repaints dot when background stream finishes
  - _applySessionListPayload repaints dot on list update
  - Deleted session (404) leaves S.busy false with no phantom stream id
  - Direct S.busy writes repaint dot
  - No sessionStorage state is written or read for run state
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent.resolve()
SESSIONS_JS_PATH = str(REPO_ROOT / "static" / "sessions.js")
UI_JS_PATH = str(REPO_ROOT / "static" / "ui.js")
COMMANDS_JS_PATH = str(REPO_ROOT / "static" / "commands.js")
MESSAGES_JS_PATH = str(REPO_ROOT / "static" / "messages.js")

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

# ── Node.js driver ──────────────────────────────────────────────────────────
_DRIVER_SRC = r"""
const fs = require('fs');
const sessionsSrc = fs.readFileSync(process.argv[2], 'utf8');
const uiSrc = fs.readFileSync(process.argv[3], 'utf8');
const commandsSrc = fs.readFileSync(process.argv[4], 'utf8');
const messagesSrc = fs.readFileSync(process.argv[5], 'utf8');

// ── Mock DOM element ──
function makeDot() {
    const attrs = {};
    return {
        className: 'active-run-dot-hidden',
        title: '',
        setAttribute: function(k, v) { attrs[k] = String(v); },
        getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
        removeAttribute: function(k) { delete attrs[k]; },
    };
}

// ── Mock global state S ──
global.S = {
    busy: false,
    session: null,
    activeStreamId: null,
    activeProfile: 'default',
};

// ── Mock INFLIGHT & LIVE_STREAMS maps ──
global.INFLIGHT = {};
global.LIVE_STREAMS = {};

// ── Mock _allSessions & server active-run cache ──
global._allSessions = [];
global._serverHasActiveRuns = null;

// ── Mock helpers used by _isSessionEffectivelyStreaming ──
global._hasPendingUserMessageSignal = function(s) {
    return Boolean(s && (s.pending_user_message || s.has_pending_user_message));
};
global._isSessionLocallyStreaming = function(s) {
    return false;
};

// ── Mock globals for _purgeStaleInflightEntries ──
global.clearInflightState = function(sid) {};
global._hasOwnedOpenLiveStream = function(sid) { return false; };
global._sessionListSourceById = null;
global._allSessionsScope = null;
global._sendInProgress = false;
global._sendInProgressSid = null;

// ── Mock document ──
const dot = makeDot();
global.document = {
    getElementById: function(id) {
        if (id === 'activeRunDot') return dot;
        return null;
    },
    addEventListener: function() {},
    querySelectorAll: function() { return []; },
    querySelector: function() { return null; },
};

// ── Mock sessionStorage (must remain untouched for run state) ──
let _storage = {};
global.sessionStorage = {
    getItem: function(k) { return _storage.hasOwnProperty(k) ? _storage[k] : null; },
    setItem: function(k, v) { _storage[k] = String(v); },
    removeItem: function(k) { delete _storage[k]; },
};

// ── Mock other globals touched by setBusy ──
global.updateSendBtn = function() {};
global._queueDrainSid = null;
global.setStatus = function() {};
global.setComposerStatus = function() {};
global.updateQueueBadge = function() {};
global.shiftQueuedSessionMessage = function() { return null; };
global._clearActivityElapsedTimer = function() {};

// ── Mock globals for _applySessionListPayload & production callers ──
global.window = { _showCliSessions: true };
global.ICONS = {};
global.__ = function() {};
global._otherProfileCount = 0;
global._archivedWebuiCount = 0;
global._archivedCliCount = 0;
global._serverWebuiSessionCount = null;
global._serverCliSessionCount = null;
global._serverTimeDelta = 0;
global._serverTz = null;
global._optimisticallyRemovedSessionIds = new Set();
global._allSessionsScope = null;
global._sidebarReferenceSessions = [];
global._allProjects = [];
global._sessionListLoadError = null;
global._sessionListHasLoadedOnce = true;
global._sessionListFirstRenderAnimated = true;
global._sessionListSkeletonActive = false;
global._sessionListRefreshAnimationPending = false;
global._lastSessionListRenderSig = null;
global._activeProject = null;
global.NO_PROJECT_FILTER = '__none__';
global._showAllProfiles = false;
global._sessionSourceFilter = 'webui';
global._renamingSid = null;
global._sessionActionMenu = null;
global._projectPickerTeardown = null;
global._cronPollGeneration = 0;
global._reconcileActiveSessionIdleStateFromList = rows => rows;
global._mergeOptimisticFirstTurnSessions = rows => rows;
global._sessionListRenderSignature = () => '';
global._syncSessionAttentionSoundState = () => {};
global._pruneLineageReportCacheToVisibleSessions = () => {};
global._markPollingCompletionUnreadTransitions = () => {};
global._recordSessionProfileCount = () => {};
global.startStreamingPoll = () => {};
global.stopStreamingPoll = () => {};
global.ensureSessionTimeRefreshPoll = () => {};
global.ensureActiveSessionExternalRefreshPoll = () => {};
global.ensureSessionEventsSSE = () => {};
global.animateNextSessionListRefresh = () => {};
global.renderSessionListFromCache = () => {};
global._repaintSidebarForBackgroundChurn = () => {};
global._repaintSidebarKeepingProjectPicker = () => {};
global._requestedSessionSidebarSource = () => 'webui';
global._sessionListExcludeHiddenEnabled = () => true;
global.clearOptimisticSessionStreaming = function() {};

// ── Extract a named function from source ──
function extractFunc(src, name) {
    const re = new RegExp('function\\s+' + name + '\\s*\\(');
    const start = src.search(re);
    if (start < 0) throw new Error(name + ' not found');
    let p = src.indexOf('(', start);
    let pDepth = 0;
    while (p < src.length) {
        if (src[p] === '(') pDepth++;
        else if (src[p] === ')') {
            pDepth--;
            if (pDepth === 0) break;
        }
        p++;
    }
    let i = src.indexOf('{', p);
    let depth = 1; i++;
    while (depth > 0 && i < src.length) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') depth--;
        i++;
    }
    return src.slice(start, i);
}

// Evaluate required functions
eval(extractFunc(sessionsSrc, '_isSessionEffectivelyStreaming'));
eval(extractFunc(sessionsSrc, '_updateActiveRunDot'));
eval(extractFunc(sessionsSrc, '_purgeStaleInflightEntries'));
eval(extractFunc(sessionsSrc, '_applySessionListPayload'));
eval(extractFunc(uiSrc, 'setBusy'));
eval(extractFunc(commandsSrc, '_steerOwnerIsCurrent'));
eval(extractFunc(commandsSrc, '_steerOwnerStreamIsCurrent'));
eval(extractFunc(commandsSrc, '_steerClearCurrentOwnerDeadRun'));
eval(extractFunc(messagesSrc, '_clearStaleBusyStateBeforeSend'));

// ── Read the command from argv[6] ──
const cmd = JSON.parse(process.argv[6]);

// Apply initial state
if (cmd.S_busy !== undefined) S.busy = cmd.S_busy;
if (cmd.S_session !== undefined) S.session = cmd.S_session;
if (cmd.S_activeStreamId !== undefined) S.activeStreamId = cmd.S_activeStreamId;
if (cmd.INFLIGHT !== undefined) INFLIGHT = cmd.INFLIGHT;
if (cmd.LIVE_STREAMS !== undefined) LIVE_STREAMS = cmd.LIVE_STREAMS;
if (cmd._allSessions !== undefined) _allSessions = cmd._allSessions;
if (cmd._serverHasActiveRuns !== undefined) _serverHasActiveRuns = cmd._serverHasActiveRuns;
if (cmd.storageSeed !== undefined && Array.isArray(cmd.storageSeed)) {
    cmd.storageSeed.forEach(function(e) {
        sessionStorage.setItem(e.k, e.v);
    });
}

let result = {};

if (cmd.action === 'updateActiveRunDot') {
    _updateActiveRunDot();
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
}

if (cmd.action === 'setBusy') {
    setBusy(cmd.busyValue);
    result.S_busy = S.busy;
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
    result.storageUsed = sessionStorage.getItem('hermes-webui-active-run') !== null;
}

if (cmd.action === 'purgeStaleInflightEntries') {
    _purgeStaleInflightEntries();
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
    result.inflightKeys = Object.keys(INFLIGHT);
}

if (cmd.action === 'applySessionListPayload') {
    _applySessionListPayload(cmd.sessData || { sessions: [] }, cmd.projData || { projects: [] }, cmd.opts || {});
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
    result.serverHasActiveRuns = _serverHasActiveRuns;
}

if (cmd.action === 'steerClearCurrentOwnerDeadRun') {
    const changed = _steerClearCurrentOwnerDeadRun(cmd.sid, cmd.streamId);
    result.changed = changed;
    result.S_busy = S.busy;
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
}

if (cmd.action === 'clearStaleBusyStateBeforeSend') {
    const cleared = _clearStaleBusyStateBeforeSend(cmd.opts || {});
    result.cleared = cleared;
    result.S_busy = S.busy;
    result.dotClassName = dot.className;
    result.dotTitle = dot.title;
}

process.stdout.write(JSON.stringify(result));
"""


@pytest.fixture(scope="module")
def driver_path(tmp_path_factory):
    p = tmp_path_factory.mktemp("active_run_driver") / "driver.js"
    p.write_text(_DRIVER_SRC, encoding="utf-8")
    return str(p)


def _run(driver_path, cmd):
    """Execute the driver with the given command object."""
    result = subprocess.run(
        [NODE, driver_path, SESSIONS_JS_PATH, UI_JS_PATH, COMMANDS_JS_PATH, MESSAGES_JS_PATH, json.dumps(cmd)],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node driver failed (rc={result.returncode}):\n{result.stderr}")
    return json.loads(result.stdout)


# ══════════════════════════════════════════════════════════════════════════════
# _updateActiveRunDot() — single-source-of-truth for dot visibility
# ══════════════════════════════════════════════════════════════════════════════


class TestUpdateActiveRunDotBehaviour:
    """_updateActiveRunDot() sets the dot's className and title based on
    S.busy, the INFLIGHT map, and _allSessions streaming state."""

    def test_dot_shows_when_s_busy_is_true(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": True,
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot", \
            f"Dot must show when S.busy=true, got {out}"
        assert out["dotTitle"] == "Agent is running"

    def test_dot_hides_when_s_busy_is_false_and_inflight_empty(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden", \
            f"Dot must hide when S.busy=false and INFLIGHT empty, got {out}"

    def test_dot_ignores_stale_inflight_without_open_live_stream(self, driver_path):
        """Stale INFLIGHT without an open LIVE_STREAMS connection must NOT light the dot."""
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {"stream-abc": {}},
            "LIVE_STREAMS": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden", \
            f"Dot must stay hidden when INFLIGHT has entries without open LIVE_STREAMS, got {out}"

    def test_dot_shows_when_live_streams_has_open_connection_even_if_s_busy_false(self, driver_path):
        """An open LIVE_STREAMS connection (readyState === 1) lights the dot even when S.busy is false."""
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {},
            "LIVE_STREAMS": {"ses-bg": {"streamId": "stream-abc", "source": {"readyState": 1}}},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot", \
            f"Dot must show when LIVE_STREAMS has open connection, got {out}"
        assert out["dotTitle"] == "Agent is running"

    def test_dot_shows_when_both_s_busy_and_inflight_have_runs(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": True,
            "INFLIGHT": {"stream-1": {}, "stream-2": {}},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot", \
            f"Dot must show when both S.busy and INFLIGHT indicate runs, got {out}"

    def test_inflight_undefined_is_handled_gracefully(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": None,
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden"

    def test_inflight_null_treated_as_no_runs(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": True,
        })
        assert out["dotClassName"] == "active-run-dot"

    def test_dot_shows_when_sibling_session_is_streaming(self, driver_path):
        """Server truth: another session row in _allSessions reporting is_streaming=true
        lights the dot even if local S.busy is false and INFLIGHT is empty."""
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {},
            "_allSessions": [
                {"session_id": "ses-idle", "is_streaming": False},
                {"session_id": "ses-active", "is_streaming": True},
            ],
        })
        assert out["dotClassName"] == "active-run-dot", \
            f"Dot must show when a sibling session in _allSessions is streaming, got {out}"
        assert out["dotTitle"] == "Agent is running"

    def test_dot_hides_when_all_sessions_idle(self, driver_path):
        """When all sessions in _allSessions are idle, local busy false, INFLIGHT empty, dot hides."""
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {},
            "_allSessions": [
                {"session_id": "ses-1", "is_streaming": False},
                {"session_id": "ses-2", "is_streaming": False},
            ],
        })
        assert out["dotClassName"] == "active-run-dot-hidden", \
            f"Dot must hide when all sessions are idle, got {out}"

    def test_dot_handles_empty_all_sessions(self, driver_path):
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden"


# ══════════════════════════════════════════════════════════════════════════════
# setBusy() — the single chokepoint that drives update
# ══════════════════════════════════════════════════════════════════════════════


class TestSetBusyChokepointBehaviour:
    """setBusy(v) is the single chokepoint that updates the active-run dot
    without writing client sessionStorage snapshots."""

    def test_setbusy_true_shows_dot(self, driver_path):
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": True,
            "S_session": {"session_id": "ses-1"},
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot", "setBusy(true) must show the dot"
        assert out["dotTitle"] == "Agent is running"
        assert out["storageUsed"] is False, "setBusy must not write to sessionStorage"

    def test_setbusy_false_hides_dot(self, driver_path):
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": False,
            "S_session": {"session_id": "ses-1"},
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden", \
            "setBusy(false) must hide the dot when no background runs"
        assert out["storageUsed"] is False, "setBusy must not write to sessionStorage"

    def test_setbusy_false_keeps_dot_when_live_stream_is_open(self, driver_path):
        """When a background session still has an open LIVE_STREAMS connection,
        calling setBusy(false) on foreground session must NOT hide the dot."""
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": False,
            "S_session": {"session_id": "ses-1"},
            "INFLIGHT": {},
            "LIVE_STREAMS": {"ses-bg": {"streamId": "stream-bg", "source": {"readyState": 1}}},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot", \
            "setBusy(false) must NOT hide dot when LIVE_STREAMS has an open connection"

    def test_setbusy_false_keeps_dot_when_sibling_is_streaming(self, driver_path):
        """When another session row reports streaming, setBusy(false) on current session
        keeps the dot lit."""
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": False,
            "S_session": {"session_id": "ses-1"},
            "INFLIGHT": {},
            "_allSessions": [{"session_id": "ses-other", "is_streaming": True}],
        })
        assert out["dotClassName"] == "active-run-dot", \
            "setBusy(false) must NOT hide dot when a sibling session is streaming"

    def test_setbusy_does_not_write_to_session_storage(self, driver_path):
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": True,
            "S_session": {"session_id": "ses-1"},
            "S_activeStreamId": "stream-123",
        })
        assert out["storageUsed"] is False, "sessionStorage must never receive active run entries"


# ══════════════════════════════════════════════════════════════════════════════
# Background Purge and List Reconciliation
# ══════════════════════════════════════════════════════════════════════════════


class TestPurgeStaleInflightRepaintBehaviour:
    """_purgeStaleInflightEntries() repaints so a dot lit by a finished run clears."""

    def test_purge_clears_dot_when_stale_background_stream_purged(self, driver_path):
        # Server reports ses-bg is no longer streaming (is_streaming=false)
        out = _run(driver_path, {
            "action": "purgeStaleInflightEntries",
            "S_busy": False,
            "INFLIGHT": {"ses-bg": {}},
            "LIVE_STREAMS": {},
            "_allSessions": [{"session_id": "ses-bg", "is_streaming": False}],
        })
        assert "ses-bg" not in out["inflightKeys"], "Purge must remove non-streaming INFLIGHT entry"
        assert out["dotClassName"] == "active-run-dot-hidden", \
            "Purge must repaint so dot clears when stale background run ends"

    def test_purge_preserves_dot_if_active_stream_still_running(self, driver_path):
        out = _run(driver_path, {
            "action": "purgeStaleInflightEntries",
            "S_busy": False,
            "INFLIGHT": {"ses-active": {}},
            "LIVE_STREAMS": {},
            "_allSessions": [{"session_id": "ses-active", "is_streaming": True}],
        })
        assert "ses-active" in out["inflightKeys"], "Streaming entry must not be purged"
        assert out["dotClassName"] == "active-run-dot", "Dot must stay lit while stream runs"


class TestApplySessionListRepaintBehaviour:
    """_applySessionListPayload() repaints on every accepted session list update."""

    def test_apply_session_list_lights_dot_on_streaming_session(self, driver_path):
        out = _run(driver_path, {
            "action": "applySessionListPayload",
            "S_busy": False,
            "INFLIGHT": {},
            "LIVE_STREAMS": {},
            "sessData": {
                "sessions": [{"session_id": "ses-sibling", "is_streaming": True}],
                "active_profile": "default",
                "has_active_runs": True,
            },
        })
        assert out["dotClassName"] == "active-run-dot"
        assert out["serverHasActiveRuns"] is True

    def test_apply_session_list_lights_dot_from_profile_wide_has_active_runs(self, driver_path):
        out = _run(driver_path, {
            "action": "applySessionListPayload",
            "S_busy": False,
            "INFLIGHT": {},
            "LIVE_STREAMS": {},
            "sessData": {
                "sessions": [{"session_id": "ses-idle", "is_streaming": False}],
                "active_profile": "default",
                "has_active_runs": True,
            },
        })
        assert out["dotClassName"] == "active-run-dot"
        assert out["serverHasActiveRuns"] is True

    def test_apply_session_list_clears_dot_when_all_sessions_idle(self, driver_path):
        out = _run(driver_path, {
            "action": "applySessionListPayload",
            "S_busy": False,
            "INFLIGHT": {},
            "LIVE_STREAMS": {},
            "sessData": {
                "sessions": [{"session_id": "ses-sibling", "is_streaming": False}],
                "active_profile": "default",
                "has_active_runs": False,
            },
        })
        assert out["dotClassName"] == "active-run-dot-hidden"
        assert out["serverHasActiveRuns"] is False


# ══════════════════════════════════════════════════════════════════════════════
# Deleted Session & Server Truth (no phantom restore)
# ══════════════════════════════════════════════════════════════════════════════


class TestDeletedSessionRecoveryBehaviour:
    """A mid-run refresh of a deleted (404) session never restores busy=true or a phantom stream."""

    def test_deleted_session_leaves_s_busy_false_no_phantom_stream(self, driver_path):
        # Opening a deleted session without snapshot restore starts with S.busy=false
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "S_activeStreamId": None,
            "INFLIGHT": {},
            "_allSessions": [],
        })
        assert out["dotClassName"] == "active-run-dot-hidden"

    def test_fresh_snapshot_of_404_deleted_session_leaves_busy_false_next_send_starts(self, driver_path):
        """A fresh snapshot of a 404/deleted session leaves S.busy false with no phantom
        stream id, and the next send starts without queueing behind phantom run."""
        # Seed sessionStorage with stale active run as if a mid-run refresh occurred
        out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": False,  # Cold boot / deleted session sets busy=false
            "S_session": {"session_id": "ses-deleted"},
            "S_activeStreamId": None,
            "INFLIGHT": {},
            "_allSessions": [],
            "storageSeed": [{
                "k": "hermes-webui-active-run",
                "v": json.dumps({"busy": True, "activeStreamId": "stream-phantom", "activeSessionId": "ses-deleted", "timestamp": 123456789}),
            }],
        })
        assert out["S_busy"] is False, "S.busy must be false for deleted/idle session"
        assert out["dotClassName"] == "active-run-dot-hidden", "Dot must remain hidden"
        # Simulate next send: setBusy(true) starts cleanly without phantom queueing
        send_out = _run(driver_path, {
            "action": "setBusy",
            "busyValue": True,
            "S_session": {"session_id": "ses-fresh"},
            "S_activeStreamId": "stream-fresh",
            "INFLIGHT": {"stream-fresh": {}},
            "_allSessions": [],
        })
        assert send_out["S_busy"] is True
        assert send_out["dotClassName"] == "active-run-dot"

    def test_stale_storage_has_no_effect_on_busy(self, driver_path):
        # Even if stale sessionStorage has a previous snapshot, nothing reads it
        out = _run(driver_path, {
            "action": "updateActiveRunDot",
            "S_busy": False,
            "S_activeStreamId": None,
            "INFLIGHT": {},
            "_allSessions": [],
            "storageSeed": [{
                "k": "hermes-webui-active-run",
                "v": json.dumps({"busy": True, "activeStreamId": "stream-phantom", "timestamp": 123456789}),
            }],
        })
        assert out["dotClassName"] == "active-run-dot-hidden", \
            "Stale sessionStorage entry must not restore or light the dot"


# ══════════════════════════════════════════════════════════════════════════════
# Direct S.busy Writes Repaint
# ══════════════════════════════════════════════════════════════════════════════


class TestDirectBusyWritesRepaintBehaviour:
    """Production callers that write S.busy directly without setBusy() repaint the dot."""

    def test_steer_clear_current_owner_dead_run_repaints_dot(self, driver_path):
        out = _run(driver_path, {
            "action": "steerClearCurrentOwnerDeadRun",
            "sid": "ses-1",
            "streamId": "stream-1",
            "S_busy": True,
            "S_activeStreamId": "stream-1",
            "S_session": {"session_id": "ses-1", "active_stream_id": "stream-1"},
            "INFLIGHT": {"ses-1": {}},
            "LIVE_STREAMS": {},
            "_allSessions": [],
            "_serverHasActiveRuns": False,
        })
        assert out["changed"] is True
        assert out["S_busy"] is False
        assert out["dotClassName"] == "active-run-dot-hidden"

    def test_clear_stale_busy_before_send_repaints_dot(self, driver_path):
        out = _run(driver_path, {
            "action": "clearStaleBusyStateBeforeSend",
            "S_busy": True,
            "S_activeStreamId": None,
            "S_session": {"session_id": "ses-1"},
            "INFLIGHT": {},
            "LIVE_STREAMS": {},
            "_allSessions": [],
            "_serverHasActiveRuns": False,
        })
        assert out["cleared"] is True
        assert out["S_busy"] is False
        assert out["dotClassName"] == "active-run-dot-hidden"
