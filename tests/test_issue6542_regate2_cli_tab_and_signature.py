"""#6552 re-review (2026-12-14T09:21:39Z): CLI-tab fallback and render-signature.

Two edge-case defects called out by the maintainer on the reviewed head
``4795464bf``:

1. ``_applySessionListPayload`` bounces ``_sessionSourceFilter`` from ``cli``
   back to ``webui`` whenever ``cli_session_count === 0``, but on the server
   (``api/routes.py``) that count only covers *active* CLI rows when
   ``include_archived`` is false: archived CLI chats are reported separately in
   ``archived_cli_count``. With every CLI session archived the user can never
   reach the CLI tab's "Show N archived" toggle.
2. ``_sessionListRenderSignature()`` omits ``window._showCliSessions`` while
   ``renderSessionListFromCache()`` gates the source tabs on it, so toggling the
   preference with identical rows and ``cli_session_count === 0`` produces an
   identical signature and the repaint is skipped.

Both functions are extracted from the production ``static/sessions.js`` and
driven in Node via stdin (``node -e`` blows the Windows command-line limit).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = ROOT / "static" / "sessions.js"
NODE = shutil.which("node")


def _run_node(script):
    node = NODE or "node"
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed (rc={proc.returncode}):\n{proc.stderr[:4000]}")
    if not proc.stdout.strip():
        raise AssertionError(f"node harness produced no stdout:\n{proc.stderr[:4000]}")
    return json.loads(proc.stdout)


_HARNESS_HEAD = """
const src = {js!r};
function extractFunc(name) {{
  const re = new RegExp('(?:async\\\\s+)?function\\\\s+' + name + '\\\\s*\\\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let p = src.indexOf('(', start);
  let pDepth = 1; p++;
  while (pDepth > 0 && p < src.length) {{
    if (src[p] === '(') pDepth++;
    else if (src[p] === ')') pDepth--;
    p++;
  }}
  let i = src.indexOf('{{', p);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {{
    if (src[i] === '{{') depth++;
    else if (src[i] === '}}') depth--;
    i++;
  }}
  return src.slice(start, i);
}}

global.window = {{ _showCliSessions: true }};
const storage = {{}};
global.localStorage = {{
  getItem(k) {{ return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; }},
  setItem(k, v) {{ storage[k] = String(v); }},
  removeItem(k) {{ delete storage[k]; }},
}};
global.$ = () => ({{ value: '' }});
global.S = {{ session: null, busy: false, activeStreamId: null, activeProfile: 'default' }};
global.NO_PROJECT_FILTER = '__none__';
global.SESSION_ARCHIVED_PAGE_SIZE = 100;
global.SESSION_ARCHIVED_MAX_LOADED_LIMIT = 2000;
global._SESSION_LIST_BOOT_TIMEOUT_MS = 90000;
global._archivedRowsLoadedLimit = 100;
global._showArchived = false;
global._activeProject = null;
global._showAllProfiles = false;
global._selectedSessions = new Set();
global._sessionSelectMode = false;
global._sessionSourceFilter = 'webui';
global._otherProfileCount = 0;
global._archivedWebuiCount = 0;
global._archivedCliCount = 0;
global._serverWebuiSessionCount = null;
global._serverCliSessionCount = null;
global._serverTimeDelta = 0;
global._serverTz = null;
global._optimisticallyRemovedSessionIds = new Set();
global._sidebarReferenceSessions = [];
global._allSessions = [];
global._allSessionsScope = null;
global._allProjects = [];
global._sessionListLoadError = null;
global._sessionListHasLoadedOnce = false;
global._sessionListFirstRenderAnimated = true;
global._sessionListSkeletonActive = false;
global._sessionListRefreshAnimationPending = false;
global._lastSessionListRenderSig = null;
global._renamingSid = null;
global._sessionActionMenu = null;
global._projectPickerTeardown = null;
global._pendingSessionListPayload = null;
global._contentSearchResults = [];
global._cronPollGeneration = 0;

const repaints = [];
const listRenders = [];
function recordRepaint() {{
  repaints.push({{
    filter: global._sessionSourceFilter,
    showCli: !!(global.window && global.window._showCliSessions),
    sessionIds: global._allSessions.map(s => s.session_id),
  }});
}}
global._repaintSidebarKeepingProjectPicker = recordRepaint;
global._repaintSidebarForBackgroundChurn = recordRepaint;
global.renderSessionList = opts => {{ listRenders.push(String(opts || '')); return Promise.resolve(); }};
global.renderSessionListFromCache = () => {{}};
global._reconcileActiveSessionIdleStateFromList = rows => rows;
global._mergeOptimisticFirstTurnSessions = rows => rows;
global._recordSessionProfileCount = () => {{}};
global._syncSessionAttentionSoundState = () => {{}};
global._pruneLineageReportCacheToVisibleSessions = () => {{}};
global._markPollingCompletionUnreadTransitions = () => {{}};
global._isSessionEffectivelyStreaming = () => false;
global.startStreamingPoll = () => {{}};
global.stopStreamingPoll = () => {{}};
global.ensureSessionTimeRefreshPoll = () => {{}};
global.ensureActiveSessionExternalRefreshPoll = () => {{}};
global.ensureSessionEventsSSE = () => {{}};
global.animateNextSessionListRefresh = () => {{}};
global._purgeStaleInflightEntries = () => {{}};
global._isSessionListUserInteracting = () => false;
global._schedulePendingSessionListApply = () => {{}};
global._showSessionListLoadError = () => {{}};
// Support symbol read by the real _sessionListRenderSignature(): without it the
// product's try/catch returns null and the render-skip path never engages, which
// would make every signature assertion vacuous.
global._activeSessionIdForSidebar = () => null;

eval(extractFunc('_sessionListExcludeHiddenEnabled'));
eval(extractFunc('_sessionListRenderSignature'));
eval(extractFunc('_applySessionListPayload'));

const WEBUI_ROW = {{
  session_id: 'webui-1', title: 'WebUI', session_source: 'webui', raw_source: 'webui',
  source_tag: 'webui', message_count: 3, updated_at: 100, last_message_at: 100,
}};

function cliPayload(extra) {{
  return Object.assign({{
    sessions: [],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 2,
    archived_webui_count: 0,
    archived_cli_count: 2,
    active_profile: 'default',
    webui_session_count: 1,
    cli_session_count: 0,
    _requestedSidebarSource: 'cli',
  }}, extra || {{}});
}}
"""


def _script(body):
    js = SESSIONS_JS.read_text(encoding="utf-8")
    return _HARNESS_HEAD.format(js=js) + body


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cli_tab_survives_when_only_archived_cli_sessions_exist():
    body = """
global._sessionSourceFilter = 'cli';
global.window._showCliSessions = true;
_applySessionListPayload(cliPayload(), { projects: [] }, {});
console.log(JSON.stringify({
  filter: global._sessionSourceFilter,
  stored: storage['hermes-session-source-filter'] || null,
  archivedCli: global._archivedCliCount,
  serverCli: global._serverCliSessionCount,
  scopeSource: global._allSessionsScope ? global._allSessionsScope.sidebarSource : null,
  listRenders,
}));
"""
    out = _run_node(_script(body))
    assert out["archivedCli"] == 2
    assert out["serverCli"] == 0
    assert out["filter"] == "cli", "the CLI tab was bounced to WebUI although archived CLI sessions exist"
    assert out["stored"] != "webui"
    assert out["scopeSource"] == "cli"
    assert out["listRenders"] == []


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cli_tab_still_falls_back_when_no_cli_session_exists_at_all():
    body = """
global._sessionSourceFilter = 'cli';
global.window._showCliSessions = true;
_applySessionListPayload(cliPayload({ archived_count: 0, archived_cli_count: 0 }), { projects: [] }, {});
console.log(JSON.stringify({
  filter: global._sessionSourceFilter,
  stored: storage['hermes-session-source-filter'] || null,
  repaints: repaints.length,
}));
"""
    out = _run_node(_script(body))
    assert out["filter"] == "webui", "a genuinely empty CLI tab must still fall back to WebUI"
    assert out["stored"] == "webui"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cli_tab_stays_when_active_cli_sessions_exist():
    body = """
global._sessionSourceFilter = 'cli';
global.window._showCliSessions = true;
_applySessionListPayload(cliPayload({
  archived_count: 0, archived_cli_count: 0, cli_session_count: 1,
  sessions: [{ session_id: 'cli-1', title: 'CLI', session_source: 'cli', raw_source: 'cli', source_tag: 'cli', message_count: 2, updated_at: 200, last_message_at: 200 }],
}), { projects: [] }, {});
console.log(JSON.stringify({
  filter: global._sessionSourceFilter,
  stored: storage['hermes-session-source-filter'] || null,
}));
"""
    out = _run_node(_script(body))
    assert out["filter"] == "cli"
    assert out["stored"] is None


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_render_signature_changes_when_show_cli_sessions_toggles():
    body = """
global._allSessions = [WEBUI_ROW];
global._serverWebuiSessionCount = 1;
global._serverCliSessionCount = 0;
global._archivedWebuiCount = 0;
global._archivedCliCount = 0;
global._sessionSourceFilter = 'webui';
global.window._showCliSessions = false;
const off = _sessionListRenderSignature();
const offAgain = _sessionListRenderSignature();
global.window._showCliSessions = true;
const on = _sessionListRenderSignature();
console.log(JSON.stringify({ off, offAgain, on, sameOnOff: off === on, stable: off === offAgain }));
"""
    out = _run_node(_script(body))
    assert out["stable"], "the signature must be stable for two identical calls (polls still skip)"
    assert not out["sameOnOff"], "toggling window._showCliSessions must invalidate the render-skip signature"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_payload_repaint_not_skipped_when_show_cli_sessions_toggles():
    body = """
global._allSessions = [WEBUI_ROW];
global._sessionListHasLoadedOnce = true;
global._sessionSourceFilter = 'webui';
global.window._showCliSessions = false;
const payload = {
  sessions: [WEBUI_ROW],
  sidebar_reference_sessions: [],
  other_profile_count: 0,
  archived_count: 0,
  archived_webui_count: 0,
  archived_cli_count: 0,
  active_profile: 'default',
  webui_session_count: 1,
  cli_session_count: 0,
  _requestedSidebarSource: 'webui',
};
_applySessionListPayload(payload, { projects: [] }, {});
const afterFirst = repaints.length;
global.window._showCliSessions = true;
_applySessionListPayload(payload, { projects: [] }, {});
console.log(JSON.stringify({ afterFirst, afterToggle: repaints.length, repaints }));
"""
    out = _run_node(_script(body))
    assert out["afterFirst"] == 1
    assert out["afterToggle"] == 2, (
        "identical rows plus a show_cli_sessions toggle skipped the repaint, leaving the source tabs stale"
    )


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_identical_poll_still_skips_repaint():
    body = """
global._allSessions = [WEBUI_ROW];
global._sessionListHasLoadedOnce = true;
global._sessionSourceFilter = 'webui';
global.window._showCliSessions = true;
const payload = {
  sessions: [WEBUI_ROW],
  sidebar_reference_sessions: [],
  other_profile_count: 0,
  archived_count: 0,
  archived_webui_count: 0,
  archived_cli_count: 0,
  active_profile: 'default',
  webui_session_count: 1,
  cli_session_count: 0,
  _requestedSidebarSource: 'webui',
};
_applySessionListPayload(payload, { projects: [] }, {});
_applySessionListPayload(payload, { projects: [] }, {});
console.log(JSON.stringify({ repaints: repaints.length }));
"""
    out = _run_node(_script(body))
    assert out["repaints"] == 1, "an unchanged poll must still skip the DOM rebuild"
