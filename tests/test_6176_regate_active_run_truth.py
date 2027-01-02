"""Regression coverage for #6176 re-review: profile-wide active-run truth.

Covers:
  - ``/api/sessions`` exposes a profile-wide ``has_active_runs`` flag that is
    True when a session in the *other* sidebar source bucket (or a cron /
    pending row) is active, including through the bounded cache projection.
  - ``_applySessionListPayload`` stashes the server flag and repaints the dot;
    ``_updateActiveRunDot`` consumes it and gates stale ``INFLIGHT`` entries
    behind an open ``LIVE_STREAMS`` connection (readyState === 1).
  - The idle dot clears ``title`` / ``aria-label`` and sets ``aria-hidden``;
    the active dot sets them.
  - The scope-mismatch error reset clears the stashed server truth and
    repaints the dot.
  - Direct ``S.busy`` write callers extracted from production repaint the dot.
"""

import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import api.profiles as profiles
import api.routes as routes
import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = ROOT / "static" / "sessions.js"
COMMANDS_JS = ROOT / "static" / "commands.js"
MESSAGES_JS = ROOT / "static" / "messages.js"
NODE = shutil.which("node")


# ── Backend: /api/sessions profile-wide has_active_runs ─────────────────────


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


def _handle_sessions(url):
    handler = _FakeHandler()
    routes.handle_get(handler, urlparse(url))
    return handler


@pytest.fixture(autouse=True)
def _clear_cache():
    routes._session_list_cache_clear()
    before_sessions = dict(routes.SESSIONS)
    with routes._RUNNING_CRON_LOCK:
        before_crons = dict(routes._RUNNING_CRON_JOBS)
    yield
    routes._session_list_cache_clear()
    routes.SESSIONS.clear()
    routes.SESSIONS.update(before_sessions)
    with routes._RUNNING_CRON_LOCK:
        routes._RUNNING_CRON_JOBS.clear()
        routes._RUNNING_CRON_JOBS.update(before_crons)


def _row(
    sid,
    *,
    cli=False,
    streaming=False,
    cron=False,
    pending=False,
    archived=False,
):
    return {
        "session_id": sid,
        "title": sid,
        "profile": "default",
        "archived": archived,
        "message_count": 2,
        "updated_at": 1000,
        "last_message_at": 1000,
        "source": "cli" if cli else "webui",
        "raw_source": "cli" if cli else "webui",
        "session_source": "cli" if cli else "webui",
        "source_tag": "cli" if cli else "webui",
        "is_streaming": streaming,
        "cron_running": cron,
        "has_pending_user_message": pending,
        "pending_user_message": "queued" if pending else None,
    }


def _install_rows(monkeypatch, rows):
    row_ids = {str(row["session_id"]) for row in rows if row.get("session_id")}
    monkeypatch.setattr(routes, "all_sessions", lambda diag=None: list(rows))
    monkeypatch.setattr(
        routes, "_reconcile_stale_stream_state_for_session_rows", lambda _rows: False
    )
    monkeypatch.setattr(
        routes, "_enrich_sidebar_lineage_metadata", lambda _rows: None
    )
    monkeypatch.setattr(
        routes, "get_cli_sessions", lambda source_filter=None, all_profiles=False: []
    )
    monkeypatch.setattr(
        routes,
        "agent_session_rows_existing",
        lambda ids, profile=None: set(row_ids & {str(sid) for sid in ids}),
    )
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": True})
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")


def _live_session(*, profile="default", pending=None, stream_id=None):
    return SimpleNamespace(
        profile=profile,
        pending_user_message=pending,
        active_stream_id=stream_id,
        pending_started_at=None,
        updated_at=None,
        last_message_at=None,
    )


def test_has_active_runs_true_for_webui_view_with_streaming_cli_row(monkeypatch):
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows)
    routes.SESSIONS["cli-1"] = _live_session(stream_id="st-cli-1")
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: {"st-cli-1"})

    body = _handle_sessions(
        "http://example.com/api/sessions?sidebar_source=webui"
    ).json_body()

    assert [r["session_id"] for r in body["sessions"]] == ["webui-1"]
    assert body["has_active_runs"] is True


def test_has_active_runs_true_for_cli_view_with_streaming_webui_row(monkeypatch):
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows)
    routes.SESSIONS["webui-1"] = _live_session(stream_id="st-webui-1")
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: {"st-webui-1"})

    body = _handle_sessions(
        "http://example.com/api/sessions?sidebar_source=cli"
    ).json_body()

    assert [r["session_id"] for r in body["sessions"]] == ["cli-1"]
    assert body["has_active_runs"] is True


def test_has_active_runs_false_when_profile_has_no_active_run(monkeypatch):
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows)

    body = _handle_sessions(
        "http://example.com/api/sessions?sidebar_source=webui"
    ).json_body()

    assert body["has_active_runs"] is False


@pytest.mark.parametrize("signal", ["cron_running", "has_pending_user_message"])
def test_has_active_runs_covers_non_streaming_run_signals(monkeypatch, signal):
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows)
    if signal == "cron_running":
        with routes._RUNNING_CRON_LOCK:
            routes._RUNNING_CRON_JOBS["job-1"] = 1000.0
    else:
        routes.SESSIONS["cli-1"] = _live_session(pending="queued")

    body = _handle_sessions(
        "http://example.com/api/sessions?sidebar_source=webui"
    ).json_body()

    assert body["has_active_runs"] is True


def test_has_active_runs_survives_cache_projection(monkeypatch):
    rows = [_row("webui-1"), _row("cli-1", cli=True)]
    _install_rows(monkeypatch, rows)
    routes.SESSIONS["cli-1"] = _live_session(stream_id="st-cli-1")
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: {"st-cli-1"})
    url = "http://example.com/api/sessions?sidebar_source=webui"

    first = _handle_sessions(url).json_body()
    second = _handle_sessions(url).json_body()

    assert first["has_active_runs"] is True
    assert second["has_active_runs"] is True


# ── JS driver helpers ───────────────────────────────────────────────────────

requires_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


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


def _run_node(tmp_path, script):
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


_DOT_DOC = """
const __attrs = Object.assign({}, __INITIAL_ATTRS__);
const dot = {
    className: __INITIAL_CLASS__,
    title: __INITIAL_TITLE__,
    setAttribute: function(k, v) { __attrs[k] = String(v); },
    getAttribute: function(k) {
        return Object.prototype.hasOwnProperty.call(__attrs, k) ? __attrs[k] : null;
    },
    removeAttribute: function(k) { delete __attrs[k]; },
};
global.document = {
    getElementById: function(id) { return id === 'activeRunDot' ? dot : null; },
    addEventListener: function() {},
    querySelectorAll: function() { return []; },
    querySelector: function() { return null; },
};
function __dotView() {
    return {
        className: dot.className,
        title: dot.title,
        ariaHidden: Object.prototype.hasOwnProperty.call(__attrs, 'aria-hidden')
            ? __attrs['aria-hidden'] : null,
        ariaLabel: Object.prototype.hasOwnProperty.call(__attrs, 'aria-label')
            ? __attrs['aria-label'] : null,
    };
}
"""

_DOT_GLOBALS = """
global.S = { busy: __S_BUSY__, session: null, activeStreamId: null };
global.INFLIGHT = __INFLIGHT__;
global.LIVE_STREAMS = __LIVE_STREAMS__;
global._allSessions = __ALL_SESSIONS__;
global._serverHasActiveRuns = __SERVER_FLAG__;
global._hasPendingUserMessageSignal = function(s) {
    return Boolean(s && (s.pending_user_message || s.has_pending_user_message));
};
global._isSessionLocallyStreaming = function(s) { return false; };
global.window = {};
"""


def _run_dot_case(
    tmp_path,
    *,
    s_busy=False,
    inflight=None,
    live_streams=None,
    all_sessions=None,
    server_flag=None,
    initial_class="active-run-dot-hidden",
    initial_title="",
    initial_attrs=None,
):
    src = SESSIONS_JS.read_text(encoding="utf-8")
    eff_fn = _extract_function(src, "_isSessionEffectivelyStreaming")
    dot_fn = _extract_function(src, "_updateActiveRunDot")
    script = "".join(
        [
            _DOT_DOC.replace("__INITIAL_ATTRS__", json.dumps(initial_attrs or {}))
            .replace("__INITIAL_CLASS__", json.dumps(initial_class))
            .replace("__INITIAL_TITLE__", json.dumps(initial_title)),
            _DOT_GLOBALS.replace("__S_BUSY__", "true" if s_busy else "false")
            .replace("__INFLIGHT__", json.dumps(inflight or {}))
            .replace("__LIVE_STREAMS__", json.dumps(live_streams or {}))
            .replace("__ALL_SESSIONS__", json.dumps(all_sessions or []))
            .replace("__SERVER_FLAG__", json.dumps(server_flag)),
            eff_fn,
            "\n",
            dot_fn,
            "\n_updateActiveRunDot();\n",
            "console.log(JSON.stringify(__dotView()));\n",
        ]
    )
    return _run_node(tmp_path, script)


@requires_node
def test_dot_uses_server_has_active_runs_when_current_bucket_is_idle(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=False,
        inflight={},
        live_streams={},
        all_sessions=[{"session_id": "ses-idle", "is_streaming": False}],
        server_flag=True,
    )
    assert out["className"] == "active-run-dot"
    assert out["title"] == "Agent is running"


@requires_node
def test_dot_ignores_stale_inflight_without_open_live_stream(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=False,
        inflight={"ses-bg": {}},
        live_streams={},
        all_sessions=[],
        server_flag=False,
        initial_class="active-run-dot",
        initial_title="Agent is running",
        initial_attrs={"aria-label": "Agent is running"},
    )
    assert out["className"] == "active-run-dot-hidden"


@requires_node
def test_dot_ignores_closed_live_stream_connection(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=False,
        inflight={"ses-bg": {}},
        live_streams={"ses-bg": {"streamId": "s1", "source": {"readyState": 2}}},
        all_sessions=[],
        server_flag=False,
        initial_class="active-run-dot",
        initial_title="Agent is running",
    )
    assert out["className"] == "active-run-dot-hidden"


@requires_node
def test_dot_lights_for_open_live_stream_connection(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=False,
        inflight={},
        live_streams={"ses-bg": {"streamId": "s1", "source": {"readyState": 1}}},
        all_sessions=[],
        server_flag=False,
    )
    assert out["className"] == "active-run-dot"
    assert out["title"] == "Agent is running"


@requires_node
def test_idle_dot_clears_title_and_aria_label(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=False,
        inflight={},
        live_streams={},
        all_sessions=[],
        server_flag=False,
        initial_class="active-run-dot",
        initial_title="Agent is running",
        initial_attrs={"aria-label": "Agent is running"},
    )
    assert out["className"] == "active-run-dot-hidden"
    assert out["title"] == ""
    assert out["ariaLabel"] is None
    assert out["ariaHidden"] == "true"


@requires_node
def test_active_dot_sets_title_and_aria_label(tmp_path):
    out = _run_dot_case(
        tmp_path,
        s_busy=True,
        inflight={},
        live_streams={},
        all_sessions=[],
        server_flag=False,
        initial_class="active-run-dot-hidden",
        initial_title="",
        initial_attrs={"aria-hidden": "true"},
    )
    assert out["className"] == "active-run-dot"
    assert out["title"] == "Agent is running"
    assert out["ariaLabel"] == "Agent is running"
    assert out["ariaHidden"] != "true"


# ── _applySessionListPayload + error reset drive the production functions ────

_APPLY_DRIVER = """
const fs = require('fs');
const sessionsSrc = fs.readFileSync(__SESSIONS_PATH__, 'utf8');
function extractFunc(src, name) {
    const re = new RegExp('function\\\\s+' + name + '\\\\s*\\\\(');
    const start = src.search(re);
    if (start < 0) throw new Error(name + ' not found');
    let i = src.indexOf('{', start);
    let depth = 1; i++;
    while (depth > 0 && i < src.length) {
        if (src[i] === '{') depth++;
        else if (src[i] === '}') depth--;
        i++;
    }
    if (depth !== 0) throw new Error('unbalanced ' + name);
    return src.slice(start, i);
}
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
global._clearSessionSourceTabCounts = () => {};
global._sessionListQueryString = () => '';
global._isSessionListUserInteracting = () => false;
global._requestedSessionSidebarSource = () => 'webui';
global._sessionListExcludeHiddenEnabled = () => true;
global._showSessionListLoadError = () => {};
global.$ = function() { return { value: '' }; };
global._loadSidebarSessionListPayload = async function() {
    throw new Error('simulated /api/sessions failure');
};
const repaints = [];
global.renderSessionListFromCache = () => { repaints.push('cache'); };
global._repaintSidebarForBackgroundChurn = () => { repaints.push('background'); };
global._repaintSidebarKeepingProjectPicker = () => { repaints.push('keep'); };
__DOT_DOC__
__FUNCS__
const out = {};
const view = () => ({
    dot: __dotView(),
    serverFlag: typeof _serverHasActiveRuns === 'undefined' ? null : _serverHasActiveRuns,
    sessionsLen: Array.isArray(_allSessions) ? _allSessions.length : -1,
});
_applySessionListPayload({
    sessions: [],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    has_active_runs: true,
}, { projects: [] });
out.afterApplyActive = view();
_applySessionListPayload({
    sessions: [],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    has_active_runs: false,
}, { projects: [] });
out.afterApplyIdle = view();
_applySessionListPayload({
    sessions: [],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    has_active_runs: true,
}, { projects: [] });
out.afterApplyActiveAgain = view();
global.S.activeProfile = 'other';
_runRenderSessionListRefresh({ deferWhileInteracting: false }, 1).then(() => {
    out.afterScopeMismatchError = view();
    out.repaints = repaints.slice();
    console.log(JSON.stringify(out));
});
"""


def _apply_driver_script():
    src = SESSIONS_JS.read_text(encoding="utf-8")
    funcs = "\n".join(
        [
            _extract_function(src, "_isSessionEffectivelyStreaming"),
            _extract_function(src, "_updateActiveRunDot"),
            _extract_function(src, "_applySessionListPayload"),
            _extract_function(src, "_runRenderSessionListRefresh"),
        ]
    )
    dot_doc = (
        _DOT_DOC.replace("__INITIAL_ATTRS__", "{}")
        .replace("__INITIAL_CLASS__", json.dumps("active-run-dot-hidden"))
        .replace("__INITIAL_TITLE__", json.dumps(""))
    )
    return _APPLY_DRIVER.replace("__SESSIONS_PATH__", json.dumps(str(SESSIONS_JS))).replace(
        "__DOT_DOC__", dot_doc
    ).replace("__FUNCS__", funcs)


@requires_node
def test_apply_session_list_payload_stashes_server_truth(tmp_path):
    out = _run_node(tmp_path, _apply_driver_script())
    assert out["afterApplyActive"]["dot"]["className"] == "active-run-dot"
    assert out["afterApplyActive"]["serverFlag"] is True
    assert out["afterApplyIdle"]["dot"]["className"] == "active-run-dot-hidden"
    assert out["afterApplyIdle"]["serverFlag"] is False
    assert out["afterApplyActiveAgain"]["dot"]["className"] == "active-run-dot"


@requires_node
def test_scope_mismatch_error_reset_clears_server_truth_and_repaints(tmp_path):
    out = _run_node(tmp_path, _apply_driver_script())
    assert out["afterApplyActiveAgain"]["dot"]["className"] == "active-run-dot"
    after = out["afterScopeMismatchError"]
    assert after["sessionsLen"] == 0
    assert not after["serverFlag"]
    assert after["dot"]["className"] == "active-run-dot-hidden"
    assert "background" in out["repaints"]


# ── Direct S.busy write callers extracted from production ───────────────────

_CALLER_DOC = """
const __attrs = {};
const dot = {
    className: __INITIAL_CLASS__,
    title: __INITIAL_TITLE__,
    setAttribute: function(k, v) { __attrs[k] = String(v); },
    getAttribute: function(k) {
        return Object.prototype.hasOwnProperty.call(__attrs, k) ? __attrs[k] : null;
    },
    removeAttribute: function(k) { delete __attrs[k]; },
};
global.document = {
    getElementById: function(id) { return id === 'activeRunDot' ? dot : null; },
    addEventListener: function() {},
    querySelectorAll: function() { return []; },
    querySelector: function() { return null; },
};
"""


@requires_node
def test_steer_dead_run_clear_repaints_dot_from_production_caller(tmp_path):
    commands_src = COMMANDS_JS.read_text(encoding="utf-8")
    sessions_src = SESSIONS_JS.read_text(encoding="utf-8")
    funcs = "\n".join(
        [
            _extract_function(sessions_src, "_isSessionEffectivelyStreaming"),
            _extract_function(sessions_src, "_updateActiveRunDot"),
            _extract_function(commands_src, "_steerOwnerIsCurrent"),
            _extract_function(commands_src, "_steerOwnerStreamIsCurrent"),
            _extract_function(commands_src, "_steerClearCurrentOwnerDeadRun"),
        ]
    )
    script = "".join(
        [
            _CALLER_DOC.replace("__INITIAL_CLASS__", json.dumps("active-run-dot")).replace(
                "__INITIAL_TITLE__", json.dumps("Agent is running")
            ),
            """
const fs = require('fs');
global.S = {
    busy: true,
    activeStreamId: 'stream-1',
    session: { session_id: 'ses-1', active_stream_id: 'stream-1' },
};
global.INFLIGHT = { 'ses-1': {} };
global.LIVE_STREAMS = {};
global._allSessions = [];
global._serverHasActiveRuns = false;
global.clearInflightState = function() {};
global.setStatus = function() {};
global.setComposerStatus = function() {};
global._clearActivityElapsedTimer = function() {};
global.clearOptimisticSessionStreaming = function() {};
global.updateSendBtn = function() {};
global._hasPendingUserMessageSignal = function(s) {
    return Boolean(s && (s.pending_user_message || s.has_pending_user_message));
};
global._isSessionLocallyStreaming = function(s) { return false; };
""",
            funcs,
            """
const changed = _steerClearCurrentOwnerDeadRun('ses-1', 'stream-1');
console.log(JSON.stringify({
    changed: changed,
    busy: S.busy,
    dotClass: dot.className,
    dotTitle: dot.title,
}));
""",
        ]
    )
    out = _run_node(tmp_path, script)
    assert out["changed"] is True
    assert out["busy"] is False
    assert out["dotClass"] == "active-run-dot-hidden"


@requires_node
def test_clear_stale_busy_before_send_repaints_dot_from_production_caller(tmp_path):
    messages_src = MESSAGES_JS.read_text(encoding="utf-8")
    sessions_src = SESSIONS_JS.read_text(encoding="utf-8")
    funcs = "\n".join(
        [
            _extract_function(sessions_src, "_isSessionEffectivelyStreaming"),
            _extract_function(sessions_src, "_updateActiveRunDot"),
            _extract_function(messages_src, "_clearStaleBusyStateBeforeSend"),
        ]
    )
    script = "".join(
        [
            _CALLER_DOC.replace("__INITIAL_CLASS__", json.dumps("active-run-dot")).replace(
                "__INITIAL_TITLE__", json.dumps("Agent is running")
            ),
            """
global.S = { busy: true, activeStreamId: null, session: { session_id: 'ses-1' } };
global.INFLIGHT = {};
global.LIVE_STREAMS = {};
global._allSessions = [];
global._serverHasActiveRuns = false;
global.clearInflightState = function() {};
global.setComposerStatus = function() {};
global.setStatus = function() {};
global.updateSendBtn = function() {};
global.clearOptimisticSessionStreaming = function() {};
global._hasPendingUserMessageSignal = function(s) {
    return Boolean(s && (s.pending_user_message || s.has_pending_user_message));
};
global._isSessionLocallyStreaming = function(s) { return false; };
""",
            funcs,
            """
const cleared = _clearStaleBusyStateBeforeSend({});
console.log(JSON.stringify({
    cleared: cleared,
    busy: S.busy,
    dotClass: dot.className,
}));
""",
        ]
    )
    out = _run_node(tmp_path, script)
    assert out["cleared"] is True
    assert out["busy"] is False
    assert out["dotClass"] == "active-run-dot-hidden"


def test_reconcile_idle_body_runs_without_update_dot_helper(tmp_path):
    """Harnesses that extract one function (``loadSession``, ``newSession``,
    ``_reconcileActiveSessionIdleStateFromList``) run it without the module-level
    ``_updateActiveRunDot`` helper; the busy repaint must be a no-op, not a
    ReferenceError that aborts the body mid-way."""
    fn = _extract_function(
        SESSIONS_JS.read_text(encoding="utf-8"),
        "_reconcileActiveSessionIdleStateFromList",
    )
    script = f"""
const S = {{ session: {{ session_id: 'ses-1', active_stream_id: 'turn-1' }}, busy: true, activeStreamId: 'turn-1' }};
const INFLIGHT = {{ 'ses-1': {{ streamId: 'turn-1', messages: [] }} }};
const LIVE_STREAMS = {{}};
const _sessionStreamingById = new Map();
function _sendInProgressFor() {{ return false; }}
function _isServerIdleSessionRow() {{ return true; }}
function _hasOwnedOpenLiveStream() {{ return false; }}
function _forgetObservedStreamingSession() {{}}
{fn}
const changed = _reconcileActiveSessionIdleStateFromList([
    {{ session_id: 'ses-1', is_streaming: false, active_stream_id: null }},
]);
console.log(JSON.stringify({{ changed: changed, busy: S.busy, retained: !!INFLIGHT['ses-1'] }}));
"""
    out = _run_node(tmp_path, script)
    assert out == {"changed": True, "busy": False, "retained": False}
