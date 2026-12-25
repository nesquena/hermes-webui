"""#6552 composed selection -> refresh -> payload lifecycle tests.

Exercises the real selection, request-building, queue/generation, and
payload-application functions extracted from ``static/sessions.js`` in Node
via stdin, stubbing only ``api`` and DOM/render sinks.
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
    # Feed the harness through stdin: `node -e` hits the Windows command-line
    # limit (WinError 206) once the extracted preamble grows past ~32 KB.
    node = NODE or "node"
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed (rc={proc.returncode}):\n{proc.stderr[:4000]}")
    if not proc.stdout.strip():
        raise AssertionError(f"node harness produced no stdout:\n{proc.stderr[:4000]}")
    return json.loads(proc.stdout)


_HARNESS_PREAMBLE = """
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
global._renderSessionListGen = 0;
global._renderSessionListInFlight = null;
global._renderSessionListQueuedRequest = null;
global._renderSessionListActiveRequest = null;
global._profileSwitchListEmbargo = false;
// Keep the event loop alive until the composed chain reports, so a missing
// settlement surfaces as a timeout instead of a silent rc=0 with no output.
const keepAlive = setInterval(() => {{}}, 1000);

const cachePaints = [];
const sidebarPaints = [];
const loadErrors = [];

global.renderSessionListFromCache = () => {{
  cachePaints.push({{
    filter: global._sessionSourceFilter,
    scope: global._allSessionsScope ? {{ ...global._allSessionsScope }} : null,
  }});
}};
function recordSidebarPaint() {{
  sidebarPaints.push({{
    filter: global._sessionSourceFilter,
    scope: global._allSessionsScope ? {{ ...global._allSessionsScope }} : null,
    sessionIds: global._allSessions.map(s => s.session_id),
  }});
}}
global._repaintSidebarKeepingProjectPicker = recordSidebarPaint;
global._repaintSidebarForBackgroundChurn = recordSidebarPaint;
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
global._sessionListRenderSignature = () => '';
global._purgeStaleInflightEntries = () => {{}};
global._isSessionListUserInteracting = () => false;
global._schedulePendingSessionListApply = () => {{}};
global._showSessionListLoadError = err => {{ loadErrors.push(String(err)); }};

eval(extractFunc('_clearSessionSourceTabCounts'));
eval(extractFunc('_requestedSessionSidebarSource'));
eval(extractFunc('_sessionListExcludeHiddenEnabled'));
eval(extractFunc('_sessionArchivePagingFilterActive'));
eval(extractFunc('_sessionListQueryString'));
eval(extractFunc('_sessionSourceTabCount'));
eval(extractFunc('_setSessionSourceFilter'));
eval(extractFunc('_restoreSessionSourceFilter'));
eval(extractFunc('_mergeRenderSessionListOptions'));
eval(extractFunc('_normalizeRenderSessionListOptions'));
eval(extractFunc('_loadSidebarSessionListPayload'));
eval(extractFunc('_runRenderSessionListRefresh'));
eval(extractFunc('_drainRenderSessionListQueue'));
eval(extractFunc('renderSessionList'));
eval(extractFunc('_applySessionListPayload'));

const WEBUI_ROW = {{
  session_id: 'webui-1',
  title: 'WebUI',
  session_source: 'webui',
  raw_source: 'webui',
  source_tag: 'webui',
  message_count: 3,
  updated_at: 100,
  last_message_at: 100,
}};
const CLI_ROW = {{
  session_id: 'cli-1',
  title: 'CLI',
  session_source: 'cli',
  raw_source: 'cli',
  source_tag: 'cli',
  message_count: 2,
  updated_at: 200,
  last_message_at: 200,
}};
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_case_a_composed_positive_cli_path():
    """Case A: WebUI cache -> click CLI -> single CLI request -> CLI payload settles."""
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _HARNESS_PREAMBLE.format(js=js) + """
global._allSessions = [WEBUI_ROW];
global._allSessionsScope = {
  profile: 'default',
  allProfiles: false,
  sidebarSource: 'webui',
  excludeHidden: true,
};
global._sessionSourceFilter = 'webui';
global._serverCliSessionCount = null;

const apiCalls = [];
global.api = async (path) => {
  apiCalls.push(path);
  if (path.startsWith('/api/projects')) {
    return { projects: [] };
  }
  if (path.startsWith('/api/sessions?sidebar_source=cli')) {
    return {
      sessions: [CLI_ROW],
      sidebar_reference_sessions: [],
      other_profile_count: 0,
      archived_count: 0,
      active_profile: 'default',
      webui_session_count: 1,
      cli_session_count: 1,
    };
  }
  if (path.startsWith('/api/sessions?sidebar_source=webui')) {
    return {
      sessions: [WEBUI_ROW],
      sidebar_reference_sessions: [],
      other_profile_count: 0,
      archived_count: 0,
      active_profile: 'default',
      webui_session_count: 1,
      cli_session_count: 0,
    };
  }
  throw new Error('Unexpected api path: ' + path);
};

(async () => {
  _setSessionSourceFilter('cli');
  const inFlight = global._renderSessionListInFlight;
  if (!inFlight) throw new Error('Expected _renderSessionListInFlight to be set');
  // Bound the wait: a superseded chain that never settles must fail on this
  // flag instead of hanging the harness.
  const settled = await Promise.race([
    inFlight.then(() => true),
    new Promise(resolve => setTimeout(() => resolve(false), 3000)),
  ]);
  const pagingQS = _sessionListQueryString();
  console.log(JSON.stringify({
    settled,
    apiCalls,
    filter: global._sessionSourceFilter,
    stored: storage['hermes-session-source-filter'] || null,
    scopeSource: global._allSessionsScope ? global._allSessionsScope.sidebarSource : null,
    serverCliCount: global._serverCliSessionCount,
    sessionIds: global._allSessions.map(s => s.session_id),
    pagingQS,
    loadErrors,
  }));
  clearInterval(keepAlive);
})().catch(err => { console.error(err); process.exit(1); });
"""
    body = _run_node(script)

    assert body["settled"] is True
    assert body["loadErrors"] == []
    session_calls = [p for p in body["apiCalls"] if p.startswith("/api/sessions")]
    project_calls = [p for p in body["apiCalls"] if p.startswith("/api/projects")]
    assert len(session_calls) == 1
    assert session_calls[0].startswith("/api/sessions?sidebar_source=cli")
    assert len(project_calls) == 1
    assert body["filter"] == "cli"
    assert body["stored"] == "cli"
    assert body["scopeSource"] == "cli"
    assert body["serverCliCount"] == 1
    assert body["sessionIds"] == ["cli-1"]
    assert body["pagingQS"].startswith("?sidebar_source=cli")


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_case_b_supersession_of_wrong_source_response():
    """Case B: in-flight WebUI refresh is superseded by CLI click and never settles."""
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _HARNESS_PREAMBLE.format(js=js) + """
global._allSessions = [];
global._allSessionsScope = null;
global._sessionSourceFilter = 'webui';
global._serverCliSessionCount = null;

const apiCalls = [];
let resolveWebuiSessions = null;
let resolveCliSessions = null;

global.api = (path) => {
  apiCalls.push(path);
  if (path.startsWith('/api/projects')) {
    return Promise.resolve({ projects: [] });
  }
  if (path.startsWith('/api/sessions?sidebar_source=webui')) {
    return new Promise(resolve => { resolveWebuiSessions = resolve; });
  }
  if (path.startsWith('/api/sessions?sidebar_source=cli')) {
    return new Promise(resolve => { resolveCliSessions = resolve; });
  }
  return Promise.reject(new Error('Unexpected api path: ' + path));
};

(async () => {
  const inFlight = renderSessionList({ deferWhileInteracting: false });
  if (!resolveWebuiSessions) throw new Error('Expected WebUI /api/sessions request to be in flight');

  _setSessionSourceFilter('cli');

  resolveWebuiSessions({
    sessions: [WEBUI_ROW],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    webui_session_count: 1,
    cli_session_count: 0,
  });

  for (let i = 0; i < 10 && !resolveCliSessions; i++) {
    await Promise.resolve();
  }
  if (!resolveCliSessions) throw new Error('Expected queued CLI /api/sessions request to start');

  resolveCliSessions({
    sessions: [CLI_ROW],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    webui_session_count: 1,
    cli_session_count: 1,
  });

  await inFlight;

  const settledFilter = global._sessionSourceFilter;
  const settledScopeSource = global._allSessionsScope ? global._allSessionsScope.sidebarSource : null;
  const settledSessionIds = global._allSessions.map(s => s.session_id);
  const paintsBeforeDirectGuardCheck = sidebarPaints.slice();

  // Also verify _applySessionListPayload honors _requestedSidebarSource when a
  // WebUI-stamped payload is applied while the live filter is already CLI.
  _applySessionListPayload({
    sessions: [WEBUI_ROW],
    sidebar_reference_sessions: [],
    other_profile_count: 0,
    archived_count: 0,
    active_profile: 'default',
    webui_session_count: 1,
    cli_session_count: 0,
    _requestedSidebarSource: 'webui',
  }, { projects: [] }, {});

  console.log(JSON.stringify({
    apiCalls,
    settledFilter,
    settledStored: storage['hermes-session-source-filter'] || null,
    settledScopeSource,
    settledSessionIds,
    paints: paintsBeforeDirectGuardCheck,
    stampedScopeSource: global._allSessionsScope ? global._allSessionsScope.sidebarSource : null,
    filterAfterStampedWebuiPayload: global._sessionSourceFilter,
    loadErrors,
  }));
  clearInterval(keepAlive);
})().catch(err => { console.error(err); process.exit(1); });
"""
    body = _run_node(script)

    assert body["loadErrors"] == []
    session_calls = [p for p in body["apiCalls"] if p.startswith("/api/sessions")]
    assert len(session_calls) == 2
    assert session_calls[0].startswith("/api/sessions?sidebar_source=webui")
    assert session_calls[1].startswith("/api/sessions?sidebar_source=cli")
    assert body["settledFilter"] == "cli"
    assert body["settledStored"] == "cli"
    assert body["settledScopeSource"] == "cli"
    assert body["settledSessionIds"] == ["cli-1"]
    assert all("webui-1" not in paint["sessionIds"] for paint in body["paints"])
    assert body["stampedScopeSource"] == "webui"
    assert body["filterAfterStampedWebuiPayload"] == "cli"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_case_c_empty_cli_tab_fallback_lifecycle():
    """Case C: control — empty CLI payload falls back to WebUI and refetches WebUI."""
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _HARNESS_PREAMBLE.format(js=js) + """
global._allSessions = [WEBUI_ROW];
global._allSessionsScope = {
  profile: 'default',
  allProfiles: false,
  sidebarSource: 'webui',
  excludeHidden: true,
};
global._sessionSourceFilter = 'webui';
global._serverCliSessionCount = null;

const apiCalls = [];
global.api = async (path) => {
  apiCalls.push(path);
  if (path.startsWith('/api/projects')) {
    return { projects: [] };
  }
  if (path.startsWith('/api/sessions?sidebar_source=cli')) {
    return {
      sessions: [],
      sidebar_reference_sessions: [],
      other_profile_count: 0,
      archived_count: 0,
      active_profile: 'default',
      webui_session_count: 1,
      cli_session_count: 0,
    };
  }
  if (path.startsWith('/api/sessions?sidebar_source=webui')) {
    return {
      sessions: [WEBUI_ROW],
      sidebar_reference_sessions: [],
      other_profile_count: 0,
      archived_count: 0,
      active_profile: 'default',
      webui_session_count: 1,
      cli_session_count: 0,
    };
  }
  throw new Error('Unexpected api path: ' + path);
};

(async () => {
  _setSessionSourceFilter('cli');
  const inFlight = global._renderSessionListInFlight;
  if (!inFlight) throw new Error('Expected _renderSessionListInFlight to be set');
  await inFlight;
  console.log(JSON.stringify({
    apiCalls,
    filter: global._sessionSourceFilter,
    stored: storage['hermes-session-source-filter'] || null,
    scopeSource: global._allSessionsScope ? global._allSessionsScope.sidebarSource : null,
    sessionIds: global._allSessions.map(s => s.session_id),
    loadErrors,
  }));
  clearInterval(keepAlive);
})().catch(err => { console.error(err); process.exit(1); });
"""
    body = _run_node(script)

    assert body["loadErrors"] == []
    session_calls = [p for p in body["apiCalls"] if p.startswith("/api/sessions")]
    assert len(session_calls) == 2
    assert session_calls[0].startswith("/api/sessions?sidebar_source=cli")
    assert session_calls[1].startswith("/api/sessions?sidebar_source=webui")
    assert body["filter"] == "webui"
    assert body["stored"] == "webui"
    assert body["scopeSource"] == "webui"
    assert body["sessionIds"] == ["webui-1"]
