"""#6542 re-review (2026-10-05) — specification for the two objective regressions.

Item 1: selecting the CLI tab must keep the requested selection while the
sidebar paints a cache that was fetched for another source, and an empty-tab
fallback may only be decided from a settled response whose scope is the
requested CLI view.

Item 2: the CLI view must keep source-scoped pagination, so newer WebUI
archives cannot starve an older CLI archive.
"""

import io
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import api.profiles as profiles
import api.routes as routes
import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = ROOT / "static" / "sessions.js"
NODE = shutil.which("node")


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


def _extract_function(source_text, function_name):
    marker = f"function {function_name}("
    start = source_text.index(marker)
    brace_start = source_text.index("{", start)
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


def _run_node(script):
    # Feed the harness through stdin: `node -e` hits the Windows command-line
    # limit (WinError 206) once the extracted preamble grows past ~32 KB.
    node = NODE or "node"
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed (rc={proc.returncode}):\n{proc.stderr[:4000]}")
    return json.loads(proc.stdout)


def _session_row(session_id, source, archived, updated_at, message_count=3):
    return {
        "session_id": session_id,
        "title": session_id,
        "profile": "default",
        "archived": archived,
        "message_count": message_count,
        "updated_at": updated_at,
        "last_message_at": updated_at,
        "source": source,
        "raw_source": source,
        "session_source": source,
        "source_tag": source,
    }


@pytest.fixture(autouse=True)
def _clear_cache():
    routes._session_list_cache_clear()
    yield
    routes._session_list_cache_clear()


def _install_common_monkeypatches(monkeypatch, rows):
    row_ids = {str(row["session_id"]) for row in rows if row.get("session_id")}
    monkeypatch.setattr(routes, "all_sessions", lambda diag=None: list(rows))
    monkeypatch.setattr(routes, "_reconcile_stale_stream_state_for_session_rows", lambda _rows: False)
    monkeypatch.setattr(routes, "_enrich_sidebar_lineage_metadata", lambda rows: None)
    monkeypatch.setattr(routes, "get_cli_sessions", lambda source_filter=None, all_profiles=False: [])
    monkeypatch.setattr(
        routes,
        "agent_session_rows_existing",
        lambda ids, profile=None: set(row_ids & {str(sid) for sid in ids}),
    )
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": True})
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")


# ---------------------------------------------------------------------------
# Item 1 — the requested CLI selection survives a paint of the WebUI cache,
# and the partitioner never rewrites the selection.
# ---------------------------------------------------------------------------

_PARTITION_PREAMBLE = """
const src = {js!r};
function extractFunc(name) {{
  const re = new RegExp('function\\\\s+' + name + '\\\\s*\\\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {{
    if (src[i] === '{{') depth++;
    else if (src[i] === '}}') depth--;
    i++;
  }}
  return src.slice(start, i);
}}
eval(src.match(/const _MESSAGING_RAW_SOURCES = [^;]*;/)[0].replace('const ', 'global.'));
eval(extractFunc('_isMessagingSession'));
eval(extractFunc('_isWebUiSourceSession'));
eval(extractFunc('_isExternalSession'));
eval(extractFunc('_isCliSession'));
function _hasUnreadForSession(s){{ return !!(s && s.has_unread); }}
global._isCliSession=_isCliSession; global._isExternalSession=_isExternalSession;
global._isMessagingSession=_isMessagingSession; global._hasUnreadForSession=_hasUnreadForSession;
global.INFLIGHT = {{}};
global.NO_PROJECT_FILTER = '__none__';
global._archivedCliCount = 0; global._archivedWebuiCount = 0;
global._serverWebuiSessionCount = null; global._serverCliSessionCount = null;
global._sidebarReferenceSessions = [];
global._allSessions = [];
global._selectedSessions = new Set();
global._sessionSelectMode = false;
global.S = {{ session: null, busy: false, activeStreamId: null }};
global._showArchived = false;
global._activeProject = null;
global._showAllProfiles = false;
global.SESSION_ARCHIVED_PAGE_SIZE = 100;
global.SESSION_ARCHIVED_MAX_LOADED_LIMIT = 2000;
global._archivedRowsLoadedLimit = 100;
eval(extractFunc('_isSessionLocallyStreaming'));
eval(extractFunc('_hasPendingUserMessageSignal'));
eval(extractFunc('_isSessionEffectivelyStreaming'));
eval(extractFunc('_isChildSession'));
eval(extractFunc('_isForkWithResolvableParent'));
eval(extractFunc('_sessionLineageKey'));
eval(extractFunc('_sidebarLineageKeyForRow'));
eval(extractFunc('_collapseSessionLineageForSidebar'));
eval(extractFunc('_attachChildSessionsToSidebarRows'));
eval(extractFunc('_sessionAttentionState'));
eval(extractFunc('_sidebarRowHasVisibleMessages'));
eval(extractFunc('_isDelegatedSubagentRow'));
eval(extractFunc('_sidebarProjectResolver'));
eval(extractFunc('_sidebarRowsById'));
eval(extractFunc('_isDelegatedSubagentChild'));
eval(extractFunc('_sidebarSameProfileForLineage'));
eval(extractFunc('_sidebarDisplayBucketIsCli'));
eval(extractFunc('_partitionSidebarSessionRows'));
eval(extractFunc('_scopedSidebarReferenceRows'));
eval(extractFunc('_renderSidebarRowsFromRawSessions'));
eval(extractFunc('_requestedSessionSidebarSource'));
eval(extractFunc('_sessionListExcludeHiddenEnabled'));
eval(extractFunc('_sessionArchivePagingFilterActive'));
eval(extractFunc('_sessionListQueryString'));
eval(extractFunc('_restoreSessionSourceFilter'));
eval(extractFunc('_setSessionSourceFilter'));
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_selection_survives_webui_cache_paint_and_query_stays_source_scoped():
    """Composed: WebUI cache on screen, server says 1 CLI row, user picks CLI.

    The synchronous cache paint runs the real partitioner over the stale
    WebUI-only rows; the selection must survive it and the next request must
    carry sidebar_source=cli.
    """
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _PARTITION_PREAMBLE.format(js=js) + """
const WEBUI_ROW = { session_id:'webui-1', title:'WebUI', session_source:'webui', raw_source:'webui', source_tag:'webui', message_count:3, updated_at:100, last_message_at:100 };
global.window = { _showCliSessions: true };
global._sessionSourceFilter = 'webui';
global._allSessions = [WEBUI_ROW];
global._allSessionsScope = { profile:'default', allProfiles:false, sidebarSource:'webui', excludeHidden:true };
global._serverCliSessionCount = 1;
global._serverWebuiSessionCount = 1;
const storage = {};
global.localStorage = {
  getItem(k){ return Object.prototype.hasOwnProperty.call(storage,k) ? storage[k] : null; },
  setItem(k,v){ storage[k] = String(v); },
  removeItem(k){ delete storage[k]; },
};
const paints = [];
global.renderSessionListFromCache = () => {
  const p = _partitionSidebarSessionRows(global._allSessions, null);
  paints.push({ cli: p.cliSessionCount, rows: p.sessionsRaw.length, filter: global._sessionSourceFilter });
};
let nextQueryString = null;
global.renderSessionList = () => { nextQueryString = _sessionListQueryString(); return Promise.resolve(); };
// Partitioner purity on its own: a WebUI-only cache is not proof that CLI is empty.
global._sessionSourceFilter = 'cli';
const purePart = _partitionSidebarSessionRows(global._allSessions, null);
const purityFilter = global._sessionSourceFilter;
const purityCliCount = purePart.cliSessionCount;
// Composed tab transition.
global._sessionSourceFilter = 'webui';
_setSessionSourceFilter('cli');
console.log(JSON.stringify({
  purityFilter, purityCliCount,
  filterAfterClick: global._sessionSourceFilter,
  stored: storage['hermes-session-source-filter'] || null,
  paints,
  nextQueryString,
}));
"""
    body = _run_node(script)

    assert body["purityCliCount"] == 0
    assert body["purityFilter"] == "cli", "the partitioner must not rewrite the requested selection"
    assert body["paints"] == [{"cli": 0, "rows": 0, "filter": "cli"}]
    assert body["filterAfterClick"] == "cli", "a stale WebUI cache is not an authoritative empty CLI tab"
    assert body["stored"] == "cli"
    assert body["nextQueryString"].startswith("?sidebar_source=cli")


# ---------------------------------------------------------------------------
# Item 1 — the empty-tab fallback is decided from the settled, scope-matched
# response (positive server count wins).
# ---------------------------------------------------------------------------

_APPLY_PREAMBLE = """
const src = {js!r};
function extractFunc(name) {{
  const re = new RegExp('function\\\\s+' + name + '\\\\s*\\\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {{
    if (src[i] === '{{') depth++;
    else if (src[i] === '}}') depth--;
    i++;
  }}
  return src.slice(start, i);
}}
global.window = {{ _showCliSessions: true }};
global._otherProfileCount = 0;
global._archivedWebuiCount = 0;
global._archivedCliCount = 0;
global._serverWebuiSessionCount = null;
global._serverCliSessionCount = null;
global._serverTimeDelta = 0;
global._serverTz = null;
global._optimisticallyRemovedSessionIds = new Set();
global._allSessions = [];
global._allSessionsScope = null;
global._allProjects = [];
global._sessionListLoadError = null;
global._sessionListHasLoadedOnce = false;
global._sessionListFirstRenderAnimated = true;
global._sessionListSkeletonActive = false;
global._sessionListRefreshAnimationPending = false;
global._lastSessionListRenderSig = null;
global._activeProject = null;
global.NO_PROJECT_FILTER = '__none__';
global._showAllProfiles = false;
global._showArchived = false;
global._renamingSid = null;
global._sessionActionMenu = null;
global.S = {{ activeProfile: 'default' }};
const storage = {{}};
global.localStorage = {{
  getItem(k) {{ return Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null; }},
  setItem(k, v) {{ storage[k] = String(v); }},
  removeItem(k) {{ delete storage[k]; }},
}};
const refreshes = [];
global.renderSessionList = (opts) => {{ refreshes.push(opts || null); return Promise.resolve(); }};
global._reconcileActiveSessionIdleStateFromList = rows => rows;
global._mergeOptimisticFirstTurnSessions = rows => rows;
global._sessionListRenderSignature = () => '';
global._purgeStaleInflightEntries = () => {{}};
global._syncSessionAttentionSoundState = () => {{}};
global._pruneLineageReportCacheToVisibleSessions = () => {{}};
global._markPollingCompletionUnreadTransitions = () => {{}};
global._recordSessionProfileCount = () => {{}};
global._isSessionEffectivelyStreaming = () => false;
global.startStreamingPoll = () => {{}};
global.stopStreamingPoll = () => {{}};
global.ensureSessionTimeRefreshPoll = () => {{}};
global.ensureActiveSessionExternalRefreshPoll = () => {{}};
global.ensureSessionEventsSSE = () => {{}};
global.animateNextSessionListRefresh = () => {{}};
global.renderSessionListFromCache = () => {{}};
global._repaintSidebarForBackgroundChurn = () => {{}};
eval(extractFunc('_clearSessionSourceTabCounts'));
eval(extractFunc('_sessionSourceTabCount'));
eval(extractFunc('_sessionListExcludeHiddenEnabled'));
eval(extractFunc('_sessionArchivePagingFilterActive'));
eval(extractFunc('_requestedSessionSidebarSource'));
eval(extractFunc('_applySessionListPayload'));
function applyCase(filter, requestedSource, payload) {{
  global._sessionSourceFilter = filter;
  refreshes.length = 0;
  for (const k of Object.keys(storage)) delete storage[k];
  global._allSessionsScope = null;
  payload._requestedSidebarSource = requestedSource;
  _applySessionListPayload(payload, {{ projects: [] }}, {{}});
  return {{
    filter: global._sessionSourceFilter,
    stored: storage['hermes-session-source-filter'] || null,
    scopeSource: global._allSessionsScope ? global._allSessionsScope.sidebarSource : null,
    cliCount: global._serverCliSessionCount,
    refreshes: refreshes.length,
  }};
}}
const emptyPayload = {{
  sessions: [],
  sidebar_reference_sessions: [],
  other_profile_count: 0,
  archived_count: 0,
  active_profile: 'default',
  webui_session_count: 4,
  cli_session_count: 0,
}};
const positivePayload = {{
  sessions: [{{ session_id:'cli-1', session_source:'cli', raw_source:'cli', source_tag:'cli', message_count:2, updated_at:5, last_message_at:5 }}],
  sidebar_reference_sessions: [],
  other_profile_count: 0,
  archived_count: 0,
  active_profile: 'default',
  webui_session_count: 4,
  cli_session_count: 1,
}};
const emptyCli = applyCase('cli', 'cli', emptyPayload);
const positiveCli = applyCase('cli', 'cli', positivePayload);
const foreignCache = applyCase('cli', 'webui', emptyPayload);
console.log(JSON.stringify({{ emptyCli, positiveCli, foreignCache }}));
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_empty_cli_tab_fallback_uses_settled_server_count_only():
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _APPLY_PREAMBLE.format(js=js)
    body = _run_node(script)

    # A settled CLI response with zero CLI rows: the documented empty-tab fallback.
    assert body["emptyCli"]["cliCount"] == 0
    assert body["emptyCli"]["filter"] == "webui"
    assert body["emptyCli"]["stored"] == "webui"
    assert body["emptyCli"]["refreshes"] == 1

    # Positive server count: the CLI selection is preserved, no fallback, no refetch.
    assert body["positiveCli"]["cliCount"] == 1
    assert body["positiveCli"]["filter"] == "cli"
    assert body["positiveCli"]["stored"] is None
    assert body["positiveCli"]["refreshes"] == 0
    assert body["positiveCli"]["scopeSource"] == "cli"

    # A payload fetched for ANOTHER source never rewrites the requested selection.
    assert body["foreignCache"]["scopeSource"] == "webui"
    assert body["foreignCache"]["filter"] == "cli"
    assert body["foreignCache"]["refreshes"] == 0


# ---------------------------------------------------------------------------
# Item 2 — source-scoped paging keeps an older CLI archive reachable.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_cli_view_pages_the_cli_bucket_so_older_cli_archives_survive(monkeypatch):
    rows = [
        _session_row(f"webui-arch-{index}", "webui", True, 5000 - index)
        for index in range(2000)
    ]
    rows.append(_session_row("cli-live", "cli", False, 1200))
    rows.append(_session_row("cli-old-archive", "cli", True, 10))
    _install_common_monkeypatches(monkeypatch, rows)

    # The request is built by the REAL query-string helper of a CLI view.
    js = SESSIONS_JS.read_text(encoding="utf-8")
    script = _PARTITION_PREAMBLE.format(js=js) + """
global.window = { _showCliSessions: true };
global._sessionSourceFilter = 'cli';
global._showArchived = true;
global._archivedRowsLoadedLimit = 100;
const scopedQuery = _sessionListQueryString();
global._showCliSessions = false;
global._sessionSourceFilter = 'webui';
const controlQuery = _sessionListQueryString();
console.log(JSON.stringify({ scopedQuery, controlQuery }));
"""
    queries = _run_node(script)

    scoped = _handle_sessions(
        "http://example.com/api/sessions" + queries["scopedQuery"] + "&include_archived=1&archived_limit=2000"
    ).json_body()
    scoped_ids = [row["session_id"] for row in scoped["sessions"]]
    assert "cli-old-archive" in scoped_ids, "source-scoped paging must keep the CLI archive reachable"
    assert "cli-live" in scoped_ids
    assert scoped["cli_session_count"] == 2

    # Control: omitting the source (the shape this PR introduced) truncates every
    # bucket globally, so 2,000 newer WebUI archives starve the CLI one.
    routes._session_list_cache_clear()
    unscoped = _handle_sessions(
        "http://example.com/api/sessions?include_archived=1&archived_limit=2000"
    ).json_body()
    unscoped_ids = [row["session_id"] for row in unscoped["sessions"]]
    assert "cli-old-archive" not in unscoped_ids
    assert "cli-live" in unscoped_ids
