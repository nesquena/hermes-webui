"""Regression coverage for #6583: sidebar opt-out for delegated subagent rows.

Review 2026-12-08 (nesquena-hermes) on ``feat/hide-subagent-sessions`` kept the
settings-persistence request open and narrowed the contract to #6373:

* ``show_subagent_sessions`` must be a real persisted boolean (default True) —
  registered in ``_SETTINGS_DEFAULTS`` and ``_SETTINGS_BOOL_KEYS`` so the POST
  response carries it and a reload keeps ``false``.
* With the preference off, delegated subagent (``delegate_task``) child rows do
  not render — not as nested rows under their parent and not as orphan rows —
  while the parent row still shows the child's streaming/unread/attention state
  and the child data itself stays in the sidebar partition (direct access keeps
  working).
* Fork and compression-lineage rows are not delegated subagents and remain
  visible.
* The copied description must not promise that hidden children stay visible in
  the parent's expansion (#6373 says nested rows hide too).
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SESSIONS_JS = (ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
PANELS_JS = (ROOT / "static" / "panels.js").read_text(encoding="utf-8")
I18N_JS = (ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
INDEX_HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
BOOT_JS = (ROOT / "static" / "boot.js").read_text(encoding="utf-8")

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


# ── Settings persistence (api/config.py) ──────────────────────────────────

def test_show_subagent_sessions_is_default_true_boolean_setting():
    import api.config as config

    assert config._SETTINGS_DEFAULTS.get("show_subagent_sessions") is True
    assert "show_subagent_sessions" in config._SETTINGS_BOOL_KEYS


def test_show_subagent_sessions_round_trips_false_and_reloads(monkeypatch, tmp_path):
    import api.config as config

    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)

    assert config.load_settings()["show_subagent_sessions"] is True

    saved = config.save_settings({"show_subagent_sessions": False})
    assert saved["show_subagent_sessions"] is False
    assert json.loads(settings_path.read_text(encoding="utf-8"))["show_subagent_sessions"] is False
    assert config.load_settings()["show_subagent_sessions"] is False

    saved = config.save_settings({"show_subagent_sessions": 1})
    assert saved["show_subagent_sessions"] is True
    assert config.load_settings()["show_subagent_sessions"] is True


# ── Settings UI wiring (index.html / panels.js / boot.js) ────────────────

def test_preferences_render_the_subagent_sessions_toggle():
    assert 'id="settingsShowSubagentSessions"' in INDEX_HTML
    assert 'data-i18n="settings_label_subagent_sessions"' in INDEX_HTML
    assert 'data-i18n="settings_desc_subagent_sessions"' in INDEX_HTML
    assert "payload.show_subagent_sessions=showSubagentCb.checked" in PANELS_JS
    assert "showSubagentCb.checked=settings.show_subagent_sessions!==false" in PANELS_JS
    assert "body.show_subagent_sessions=showSubagentSessions!==false" in PANELS_JS


def test_every_apply_saved_settings_ui_call_carries_the_subagent_flag():
    """Both saveSettings() paths must forward the checkbox state; omitting it
    makes `showSubagentSessions!==false` coerce `undefined` to True and flips a
    saved False back on after the Save button."""
    calls = re.findall(r"_applySavedSettingsUi\(saved, body, \{([^}]*)\}", PANELS_JS)
    assert len(calls) >= 2, "expected both saveSettings() _applySavedSettingsUi calls"
    for args in calls:
        assert "showSubagentSessions" in args, args
    assert "window._showSubagentSessions=showSubagentSessions!==false;" in PANELS_JS


def test_boot_mirrors_the_persisted_preference_with_default_on():
    assert "window._showSubagentSessions=s.show_subagent_sessions!==false;" in BOOT_JS
    assert "window._showSubagentSessions=true;" in BOOT_JS


# ── i18n copy ─────────────────────────────────────────────────────────────

EXPECTED_EN_DESC = (
    "Surface delegated subagent (child) sessions in the sidebar. When disabled, "
    "delegated subagent sessions spawned by delegate_task are hidden from the sidebar; "
    "opening a child session directly still works."
)


def test_subagent_sessions_description_does_not_promise_parent_expansion():
    lines = [ln for ln in I18N_JS.splitlines() if "settings_desc_subagent_sessions:" in ln]
    assert lines, "settings_desc_subagent_sessions key missing"
    en_line = lines[0]
    assert EXPECTED_EN_DESC in en_line, en_line
    for ln in lines:
        assert "through their parent" not in ln.lower(), ln


def test_subagent_sessions_copy_is_present_in_every_locale_block():
    baseline = I18N_JS.count("settings_desc_kanban_sessions:")
    assert baseline >= 8
    assert I18N_JS.count("settings_label_subagent_sessions:") == baseline
    assert I18N_JS.count("settings_desc_subagent_sessions:") == baseline


def test_render_signature_tracks_the_subagent_visibility_toggle():
    start = SESSIONS_JS.index("function _sessionListRenderSignature(")
    end = SESSIONS_JS.index("\nfunction ", start + 1)
    body = SESSIONS_JS[start:end]
    assert "window._showSubagentSessions" in body


# ── Sidebar rendering (production helpers under node) ─────────────────────

_PREAMBLE_HEAD = r"""
const src = __SESSIONS_JS__;
function extractFunc(name) {
  const re = new RegExp('function\\s+' + name + '\\s*\\(');
  const start = src.search(re);
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
eval(src.match(/const _MESSAGING_RAW_SOURCES = [^;]*;/)[0].replace('const ', 'global.'));
eval(extractFunc('_isMessagingSession'));
eval(extractFunc('_isWebUiSourceSession'));
eval(extractFunc('_isExternalSession'));
eval(extractFunc('_isCliSession'));
function _hasUnreadForSession(s){ return !!(s && s.has_unread); }
global._isCliSession=_isCliSession; global._isExternalSession=_isExternalSession;
global._isMessagingSession=_isMessagingSession; global._hasUnreadForSession=_hasUnreadForSession;
global.INFLIGHT = {};
global.NO_PROJECT_FILTER = '__no_project__';
global.window = {};
global._archivedCliCount = 0; global._archivedWebuiCount = 0;
global._serverWebuiSessionCount = null; global._serverCliSessionCount = null;
global._sidebarReferenceSessions = [];
global.S = { session: null, busy: false, activeStreamId: null };
eval(extractFunc('_isSessionLocallyStreaming'));
eval(extractFunc('_hasPendingUserMessageSignal'));
eval(extractFunc('_isSessionEffectivelyStreaming'));
eval(extractFunc('_isChildSession'));
eval(extractFunc('_isResetSuccessor'));
eval(extractFunc('_isForkWithResolvableParent'));
eval(extractFunc('_sessionTimestampMs'));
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
// Compatibility shim: the partition helper referenced this private alias while
// the visibility filter lived there; it is never required by the attach step.
if (typeof global._isDelegatedSubagentSession !== 'function') {
  global._isDelegatedSubagentSession = function(s){ return _isDelegatedSubagentRow(s); };
}
function renderSidebar(showSubagent, rows) {
  global.window = { _showSubagentSessions: showSubagent };
  global._activeProject = null;
  global._showArchived = false;
  global._sessionSourceFilter = 'webui';
  global._sidebarReferenceSessions = [];
  global.S = { session: null, busy: false, activeStreamId: null };
  const part = _partitionSidebarSessionRows(rows, null);
  const out = _renderSidebarRowsFromRawSessions(part.sessionsRaw, part.webuiReferenceRaw);
  const children = {};
  const rowsById = {};
  for (const r of out) {
    children[r.session_id] = (r._child_sessions || []).map(c => c.session_id);
    rowsById[r.session_id] = {
      count: r._child_session_count || 0,
      streaming: !!r._child_session_streaming,
      unread: !!r._child_session_has_unread,
      attention: r._child_session_attention || null,
      latest: r._child_session_latest_at || 0,
      segments: (r._lineage_segments || []).map(seg => seg.session_id),
      orphan: !!r._orphan_child_session,
    };
  }
  return {
    top: out.map(r => r.session_id),
    children,
    rows: rowsById,
    sessionsRaw: part.sessionsRaw.map(s => s.session_id),
    webuiReferenceRaw: part.webuiReferenceRaw.map(s => s.session_id),
  };
}
const WEBUI_PARENT = { session_id:'webui_parent', title:'WebUI Parent', session_source:'webui',
  raw_source:'webui', source_tag:'webui', is_cli_session:false, message_count:5,
  last_message_at:100, updated_at:100 };
const DELEGATED_CHILD = { session_id:'delegated_child', title:'Subagent: research',
  parent_session_id:'webui_parent', relationship_type:'child_session',
  raw_source:'subagent', source_tag:'subagent', session_source:'other', source:'subagent',
  is_cli_session:false, is_streaming:true, has_unread:true, message_count:3,
  last_message_at:400, updated_at:400, attention:{kind:'approval', count:1, severity:'high'} };
const DELEGATED_ORPHAN = { session_id:'delegated_orphan', title:'Subagent: orphan',
  parent_session_id:'ghost_parent', relationship_type:'child_session',
  raw_source:'subagent', source_tag:'subagent', session_source:'other', source:'subagent',
  is_cli_session:false, message_count:3, last_message_at:300, updated_at:300 };
const FORK_CHILD = { session_id:'fork_child', title:'Fork', parent_session_id:'webui_parent',
  session_source:'fork', raw_source:'webui', source_tag:'webui', message_count:2,
  last_message_at:150, updated_at:150 };
const COMPRESSION_SNAPSHOT = { session_id:'compress_snapshot', title:'Compressed',
  pre_compression_snapshot:true, session_source:'webui', raw_source:'webui',
  source_tag:'webui', message_count:4, last_message_at:200, updated_at:200 };
const COMPRESSION_TIP = { session_id:'compress_tip', title:'Compressed tip',
  parent_session_id:'compress_snapshot', session_source:'webui', raw_source:'webui',
  source_tag:'webui', message_count:2, last_message_at:250, updated_at:250 };
"""


def _run_node(scenario: str) -> dict:
    assert NODE is not None
    source = _PREAMBLE_HEAD.replace("__SESSIONS_JS__", json.dumps(SESSIONS_JS)) + scenario
    result = subprocess.run(
        [NODE],
        input=source,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


@needs_node
def test_default_on_nests_the_delegated_child_under_its_parent():
    out = _run_node(
        "console.log(JSON.stringify(renderSidebar(true, [WEBUI_PARENT, DELEGATED_CHILD])));"
    )
    assert out["top"] == ["webui_parent"], out
    assert out["children"]["webui_parent"] == ["delegated_child"], out
    assert out["rows"]["webui_parent"]["count"] == 1, out


@needs_node
def test_disabled_hides_nested_child_and_keeps_parent_attention_and_progress():
    out = _run_node(
        "console.log(JSON.stringify(renderSidebar(false, [WEBUI_PARENT, DELEGATED_CHILD])));"
    )
    assert out["top"] == ["webui_parent"], out
    assert out["children"].get("webui_parent", []) == [], out
    parent = out["rows"]["webui_parent"]
    assert parent["count"] == 0, parent
    assert parent["streaming"] is True, parent
    assert parent["unread"] is True, parent
    assert parent["attention"] and parent["attention"].get("kind") == "approval", parent
    assert parent["latest"] == 400, parent


@needs_node
def test_disabled_hides_orphan_delegated_child_rows():
    out = _run_node(
        "console.log(JSON.stringify({"
        "on: renderSidebar(true, [DELEGATED_ORPHAN]),"
        "off: renderSidebar(false, [DELEGATED_ORPHAN])"
        "}));"
    )
    assert out["on"]["top"] == ["delegated_orphan"], out["on"]
    assert out["on"]["rows"]["delegated_orphan"]["orphan"] is True, out["on"]
    assert out["off"]["top"] == [], out["off"]


@needs_node
def test_disabled_keeps_fork_and_compression_rows_visible():
    out = _run_node(
        "console.log(JSON.stringify(renderSidebar(false, "
        "[WEBUI_PARENT, DELEGATED_CHILD, FORK_CHILD, COMPRESSION_SNAPSHOT, COMPRESSION_TIP])));"
    )
    assert sorted(out["top"]) == ["compress_tip", "webui_parent"], out
    assert out["children"].get("webui_parent") == ["fork_child"], out
    assert out["rows"]["compress_tip"]["segments"] == ["compress_tip", "compress_snapshot"], out


@needs_node
def test_disabled_is_presentation_only_and_keeps_child_rows_in_the_partition():
    out = _run_node(
        "console.log(JSON.stringify(renderSidebar(false, [WEBUI_PARENT, DELEGATED_CHILD])));"
    )
    assert "delegated_child" in out["sessionsRaw"], out
    assert "delegated_child" in out["webuiReferenceRaw"], out


@needs_node
def test_toggling_the_preference_swaps_nested_visibility_for_the_same_payload():
    out = _run_node(
        "console.log(JSON.stringify({"
        "on: renderSidebar(true, [WEBUI_PARENT, DELEGATED_CHILD]),"
        "off: renderSidebar(false, [WEBUI_PARENT, DELEGATED_CHILD]),"
        "backOn: renderSidebar(true, [WEBUI_PARENT, DELEGATED_CHILD])"
        "}));"
    )
    assert out["on"]["children"]["webui_parent"] == ["delegated_child"], out["on"]
    assert out["off"]["children"].get("webui_parent", []) == [], out["off"]
    assert out["backOn"]["children"]["webui_parent"] == ["delegated_child"], out["backOn"]
    for state in ("on", "off", "backOn"):
        assert out[state]["top"] == ["webui_parent"], (state, out[state])


# ── 2026-12-19 review follow-ups (HTML copy, autosave repaint, Save guard) ──


def test_index_html_subagent_description_matches_locale_copy():
    """The inline fallback copy in index.html is shown before i18n applies; it
    must not promise the parent-expansion behaviour the locale copy dropped."""
    assert "through their parent" not in INDEX_HTML
    lines = [ln for ln in INDEX_HTML.splitlines() if 'data-i18n="settings_desc_subagent_sessions"' in ln]
    assert lines, "settings_desc_subagent_sessions fallback copy missing from index.html"
    assert EXPECTED_EN_DESC in lines[0], lines[0]


def test_subagent_field_sits_at_top_level_not_under_cli_sessions():
    """show_subagent_sessions is independent of show_cli_sessions, so its field
    must be flush with the other top-level settings fields (no margin-left)."""
    lines = [ln for ln in INDEX_HTML.splitlines() if 'id="settingsShowSubagentSessionsField"' in ln]
    assert lines, "settingsShowSubagentSessionsField missing from index.html"
    assert "margin-left" not in lines[0], lines[0]
    assert 'class="settings-field"' in lines[0], lines[0]


def test_save_settings_missing_checkbox_keeps_the_default_on():
    """A missing checkbox must not coerce undefined to a saved false."""
    assert "const showSubagentSessions=!!($('settingsShowSubagentSessions')||{}).checked;" not in PANELS_JS
    assert "const showSubagentSessions=(($('settingsShowSubagentSessions')||{}).checked)!==false;" in PANELS_JS


_PANELS_PREAMBLE = r"""
const src = __PANELS_JS__;
function extractAsyncFunc(name) {
  const re = new RegExp('function\\s+' + name + '\\s*\\(');
  const m = src.search(re);
  if (m < 0) throw new Error(name + ' not found');
  const start = (src.slice(Math.max(0, m - 6), m) === 'async ') ? m - 6 : m;
  let i = src.indexOf('{', m);
  let depth = 1; i++;
  while (depth > 0 && i < src.length) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') depth--;
    i++;
  }
  return src.slice(start, i);
}
global.window = global;
global.document = { documentElement: { dataset: {} } };
global.$ = function(){ return null; };
global._settingsDirty = false;
global._settingsHermesDefaultModelOnOpen = '';
global._settingsHermesDefaultModelProviderOnOpen = null;
global._settingsPreferencesAutosaveRetryPayload = null;
global._setPreferencesAutosaveStatus = function(){};
const calls = { cache: 0, list: 0 };
global.renderSessionList = function(){ calls.list++; return Promise.resolve(); };
global.renderSessionListFromCache = function(){ calls.cache++; };
global._enqueueSettingsPost = function(req){ return Promise.resolve(JSON.parse(req.body)); };
eval(extractAsyncFunc('_autosavePreferencesSettings'));
"""


def _run_panels_node(scenario: str) -> dict:
    assert NODE is not None
    source = _PANELS_PREAMBLE.replace("__PANELS_JS__", json.dumps(PANELS_JS)) + scenario
    result = subprocess.run(
        [NODE],
        input=source,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


@needs_node
def test_autosave_repaints_sidebar_only_when_the_subagent_value_changes():
    """_preferencesPayloadFromUi() sends show_subagent_sessions on every
    autosave, so an unchanged value must not refetch /api/sessions."""
    out = _run_panels_node(
        "(async()=>{\n"
        "const r={};\n"
        "window._showSubagentSessions=true; calls.cache=0; calls.list=0;\n"
        "await _autosavePreferencesSettings({show_subagent_sessions:true});\n"
        "r.same={cache:calls.cache,list:calls.list,flag:window._showSubagentSessions};\n"
        "await _autosavePreferencesSettings({show_subagent_sessions:false});\n"
        "r.flipOff={cache:calls.cache,list:calls.list,flag:window._showSubagentSessions};\n"
        "await _autosavePreferencesSettings({show_subagent_sessions:true});\n"
        "r.flipOn={cache:calls.cache,list:calls.list,flag:window._showSubagentSessions};\n"
        "global.renderSessionListFromCache=undefined;\n"
        "await _autosavePreferencesSettings({show_subagent_sessions:false});\n"
        "r.fallback={cache:calls.cache,list:calls.list,flag:window._showSubagentSessions};\n"
        "console.log(JSON.stringify(r));\n"
        "})();"
    )
    assert out["same"] == {"cache": 0, "list": 0, "flag": True}, out
    assert out["flipOff"] == {"cache": 1, "list": 0, "flag": False}, out
    assert out["flipOn"] == {"cache": 2, "list": 0, "flag": True}, out
    assert out["fallback"] == {"cache": 2, "list": 1, "flag": False}, out
