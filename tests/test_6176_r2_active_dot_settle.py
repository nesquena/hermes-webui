"""#6176 round 2 (review 2026-12-19T03:18:09Z): active-run dot follows the
viewed session settling locally.

Drives the production functions (``_applySessionListPayload``,
``_updateActiveRunDot``, ``setBusy``, ``_clearSessionSourceTabCounts`` and
``closeLiveStream``) through a Node harness:

  - the viewed session settling locally clears the dot immediately, without
    waiting for another /api/sessions poll;
  - a sibling row still streaming keeps the dot lit;
  - a live run outside the returned rows (``has_other_active_runs``) keeps the
    dot lit after the viewed session settles;
  - ``_clearSessionSourceTabCounts()`` resets the stashed server truth;
  - ``closeLiveStream()`` repaints the dot after deleting the live stream.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = ROOT / "static" / "sessions.js"
UI_JS = ROOT / "static" / "ui.js"
MESSAGES_JS = ROOT / "static" / "messages.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _extract_function(source_text, function_name):
    marker = f"function {function_name}("
    start = source_text.index(marker)
    if source_text[max(0, start - 6) : start] == "async ":
        start -= 6
    paren_start = source_text.index("(", start)
    depth = 0
    index = paren_start
    while index < len(source_text):
        char = source_text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        index += 1
    brace_start = source_text.index("{", index)
    depth = 0
    for index in range(brace_start, len(source_text)):
        char = source_text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source_text[start : index + 1]
    raise AssertionError(f"Could not extract {function_name}")


_PREAMBLE = """
const __attrs = {};
const dot = {
    className: 'active-run-dot-hidden',
    title: '',
    setAttribute: function(k, v) { __attrs[k] = String(v); },
    getAttribute: function(k) { return Object.prototype.hasOwnProperty.call(__attrs, k) ? __attrs[k] : null; },
    removeAttribute: function(k) { delete __attrs[k]; },
};
global.document = {
    getElementById: function(id) { return id === 'activeRunDot' ? dot : null; },
    addEventListener: function() {},
    querySelectorAll: function() { return []; },
    querySelector: function() { return null; },
};
global.window = { _showCliSessions: true };
global.S = { busy: false, session: null, activeStreamId: null, activeProfile: 'default' };
global.INFLIGHT = {};
global.LIVE_STREAMS = {};
global._allSessions = [];
global._serverHasActiveRuns = null;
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
global._renderSessionListGen = 1;
global._profileSwitchListEmbargo = false;
global._pendingSessionListPayload = null;
global._contentSearchResults = [];
global._SESSION_LIST_BOOT_TIMEOUT_MS = 30000;
global._hasPendingUserMessageSignal = function(s) {
    return Boolean(s && (s.pending_user_message || s.has_pending_user_message));
};
global._isSessionLocallyStreaming = function(s) { return false; };
global._reconcileActiveSessionIdleStateFromList = rows => rows;
global._mergeOptimisticFirstTurnSessions = rows => rows;
global._sessionListRenderSignature = () => '';
global._purgeStaleInflightEntries = () => {};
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
global._sessionListQueryString = () => '';
global._isSessionListUserInteracting = () => false;
global._requestedSessionSidebarSource = () => 'webui';
global._sessionListExcludeHiddenEnabled = () => true;
global._showSessionListLoadError = () => {};
global.$ = function() { return { value: '' }; };
global.renderSessionListFromCache = () => {};
global._repaintSidebarForBackgroundChurn = () => {};
global._repaintSidebarKeepingProjectPicker = () => {};
global.updateSendBtn = () => {};
global._clearActivityElapsedTimer = () => {};
global.setStatus = () => {};
global.setComposerStatus = () => {};
global.updateQueueBadge = () => {};
global.shiftQueuedSessionMessage = () => null;
global._queueDrainSid = null;
global._resumeSessionStreamAfterLiveChat = () => {};
global.saveInflightState = () => {};
global.snapshotLiveTurnHtmlForSession = () => {};
global._clearLiveRunStatusTimer = () => {};
global.hideLiveRunStatus = () => {};
global.clearInflightState = () => {};
"""


def _run(tmp_path, scenario):
    sessions_src = SESSIONS_JS.read_text(encoding="utf-8")
    ui_src = UI_JS.read_text(encoding="utf-8")
    messages_src = MESSAGES_JS.read_text(encoding="utf-8")
    funcs = "\n".join(
        [
            _extract_function(sessions_src, "_isSessionEffectivelyStreaming"),
            _extract_function(sessions_src, "_updateActiveRunDot"),
            _extract_function(sessions_src, "_applySessionListPayload"),
            _extract_function(sessions_src, "_clearSessionSourceTabCounts"),
            _extract_function(ui_src, "setBusy"),
            _extract_function(messages_src, "closeLiveStream"),
        ]
    )
    script = _PREAMBLE + "\n" + funcs + "\n" + scenario + "\n"
    path = tmp_path / "driver.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(path)], capture_output=True, text=True, timeout=60
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"node driver failed (rc={proc.returncode}):\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _payload(sessions, *, has_active_runs, has_other_active_runs=False):
    return {
        "sessions": sessions,
        "sidebar_reference_sessions": [],
        "other_profile_count": 0,
        "archived_count": 0,
        "active_profile": "default",
        "has_active_runs": has_active_runs,
        "has_other_active_runs": has_other_active_runs,
    }


_VIEWED_STREAMING = {
    "session_id": "ses-1",
    "title": "ses-1",
    "archived": False,
    "is_streaming": True,
    "active_stream_id": "st-1",
    "profile": "default",
    "message_count": 2,
    "updated_at": 1000,
}

_SIBLING_STREAMING = {
    "session_id": "ses-2",
    "title": "ses-2",
    "archived": False,
    "is_streaming": True,
    "active_stream_id": "st-2",
    "profile": "default",
    "message_count": 2,
    "updated_at": 1000,
}


def _settle_scenario(payload):
    return (
        "global.S.session = { session_id: 'ses-1', active_stream_id: 'st-1' };\n"
        "global.S.busy = true;\n"
        "global.S.activeStreamId = 'st-1';\n"
        "global.INFLIGHT = { 'ses-1': { streamId: 'st-1', messages: [] } };\n"
        "global.LIVE_STREAMS = { 'ses-1': { streamId: 'st-1', source: { readyState: 1, close: function() {} } } };\n"
        f"_applySessionListPayload({json.dumps(payload)}, {{ projects: [] }});\n"
        "const afterApply = dot.className;\n"
        "global.LIVE_STREAMS = {};\n"
        "delete global.INFLIGHT['ses-1'];\n"
        "setBusy(false);\n"
        "console.log(JSON.stringify({ afterApply: afterApply, afterSettle: dot.className, serverFlag: _serverHasActiveRuns, otherFlag: typeof _serverHasOtherActiveRuns === 'undefined' ? null : _serverHasOtherActiveRuns }));\n"
    )


def test_dot_clears_immediately_when_the_viewed_session_settles(tmp_path):
    out = _run(
        tmp_path,
        _settle_scenario(_payload([_VIEWED_STREAMING], has_active_runs=True)),
    )
    assert out["afterApply"] == "active-run-dot"
    assert out["afterSettle"] == "active-run-dot-hidden"


def test_dot_stays_lit_while_a_returned_sibling_row_streams(tmp_path):
    out = _run(
        tmp_path,
        _settle_scenario(
            _payload([_VIEWED_STREAMING, _SIBLING_STREAMING], has_active_runs=True)
        ),
    )
    assert out["afterSettle"] == "active-run-dot"


def test_dot_stays_lit_when_a_run_outside_the_returned_rows_is_active(tmp_path):
    out = _run(
        tmp_path,
        _settle_scenario(
            _payload(
                [_VIEWED_STREAMING],
                has_active_runs=True,
                has_other_active_runs=True,
            )
        ),
    )
    assert out["afterSettle"] == "active-run-dot"


_IDLE_ROW = {
    "session_id": "ses-1",
    "title": "ses-1",
    "archived": False,
    "is_streaming": False,
    "profile": "default",
    "message_count": 2,
    "updated_at": 1000,
}


def test_clear_session_source_tab_counts_resets_stashed_server_truth(tmp_path):
    scenario = (
        f"_applySessionListPayload({json.dumps(_payload([_IDLE_ROW], has_active_runs=True))}, {{ projects: [] }});\n"
        "const beforeFlag = _serverHasActiveRuns;\n"
        "const beforeDot = dot.className;\n"
        "_clearSessionSourceTabCounts();\n"
        "try { _updateActiveRunDot(); } catch (_) {}\n"
        "console.log(JSON.stringify({ beforeFlag: beforeFlag, beforeDot: beforeDot, afterFlag: _serverHasActiveRuns, afterDot: dot.className }));\n"
    )
    out = _run(tmp_path, scenario)
    assert out["beforeFlag"] is True
    assert out["beforeDot"] == "active-run-dot"
    assert out["afterFlag"] is not True
    assert out["afterDot"] == "active-run-dot-hidden"


def test_close_live_stream_repaints_dot_after_delete(tmp_path):
    scenario = (
        "global.S.busy = false;\n"
        "global._serverHasActiveRuns = false;\n"
        "global._allSessions = [];\n"
        "global.INFLIGHT = {};\n"
        "global.LIVE_STREAMS = { 'ses-1': { streamId: 'st-1', source: { readyState: 1, close: function() {} } } };\n"
        "_updateActiveRunDot();\n"
        "const before = dot.className;\n"
        "closeLiveStream('ses-1');\n"
        "console.log(JSON.stringify({ before: before, after: dot.className, liveKeys: Object.keys(LIVE_STREAMS) }));\n"
    )
    out = _run(tmp_path, scenario)
    assert out["before"] == "active-run-dot"
    assert out["liveKeys"] == []
    assert out["after"] == "active-run-dot-hidden"
