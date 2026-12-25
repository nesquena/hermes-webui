"""All-profiles session list with a per-window profile filter.

The sidebar shows one tab per profile plus "All", next to the WebUI/CLI source
tabs. The selected tab is per window and lives in the URL
(``?sessions_profile=all|<profile>``), so a filtered view is a link that opens
already filtered, also on ``/session/<id>``. The server narrows an aggregate
list to one profile (``/api/sessions?all_profiles=1&sessions_profile=<name>``)
and returns ``profile_counts`` for the tabs.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pytest

import api.routes as routes

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


# ── Server: narrowing and per-profile counts ─────────────────────────────────

def _row(sid, profile, *, cli=False, archived=False, updated=100):
    source = "cli" if cli else "webui"
    return {
        "session_id": sid, "title": sid, "profile": profile,
        "source": source, "raw_source": source, "source_tag": source, "session_source": source,
        "is_cli_session": cli, "read_only": cli, "archived": archived,
        "message_count": 3, "actual_message_count": 3, "actual_user_message_count": 1,
        "updated_at": updated, "last_message_at": updated,
    }


WEBUI_ROWS = [
    _row("d1", "default", updated=110),
    _row("d2", "default", updated=109),
    _row("a1", "alpha", updated=108),
    _row("b1", "beta", updated=107),
    _row("b-arch", "beta", archived=True, updated=106),
]
CLI_ROWS = [_row("a-cli", "alpha", cli=True, updated=105)]


@pytest.fixture
def merged_rows(monkeypatch):
    def fake_cli(source_filter=None, all_profiles=False, **_kw):
        return [dict(r) for r in CLI_ROWS] if all_profiles else []

    monkeypatch.setattr(routes, "all_sessions", lambda diag=None, **_kw: [dict(r) for r in WEBUI_ROWS])
    monkeypatch.setattr(routes, "get_cli_sessions", fake_cli)
    monkeypatch.setattr(routes, "_reconcile_stale_stream_state_for_session_rows", lambda _s: False)
    monkeypatch.setattr(routes, "_prune_orphaned_webui_zero_message_sessions", lambda rows, **_k: rows)
    monkeypatch.setattr(routes, "_prune_orphaned_desktop_sidecar_sessions", lambda rows, **_k: rows, raising=False)


def _payload(**kw):
    args = dict(
        active_profile="default", all_profiles=True, show_cli_sessions=True,
        show_previous_messaging_sessions=False, show_cron_sessions=False, sidebar_source="webui",
    )
    args.update(kw)
    return routes._session_list_payload_to_response(routes._build_session_list_cache_payload(**args))


def test_aggregate_list_returns_per_profile_counts_for_the_source_tab(merged_rows):
    webui = _payload(sidebar_source="webui")
    assert webui["profile_counts"] == {"default": 2, "alpha": 1, "beta": 1}  # archived not counted
    assert {r["session_id"] for r in webui["sessions"]} == {"d1", "d2", "a1", "b1"}
    cli = _payload(sidebar_source="cli")
    assert cli["profile_counts"] == {"alpha": 1}


def test_sessions_profile_narrows_the_aggregate_to_one_profile(merged_rows):
    resp = _payload(scope_profile="alpha", sidebar_source="webui")
    assert [r["session_id"] for r in resp["sessions"]] == ["a1"]
    assert resp["sessions_profile"] == "alpha"
    # Counts still cover every profile, so the other tabs keep their numbers.
    assert resp["profile_counts"] == {"default": 2, "alpha": 1, "beta": 1}
    # Source tab counts describe the narrowed profile only.
    assert resp["webui_session_count"] == 1 and resp["cli_session_count"] == 1
    assert resp["other_profile_count"] == len(WEBUI_ROWS) + len(CLI_ROWS) - 2

    cli = _payload(scope_profile="alpha", sidebar_source="cli")
    assert [r["session_id"] for r in cli["sessions"]] == ["a-cli"]


def test_sessions_profile_counts_match_the_narrowed_list(merged_rows):
    counts = _payload(sidebar_source="webui")["profile_counts"]
    for profile, count in counts.items():
        narrowed = _payload(scope_profile=profile, sidebar_source="webui")
        assert len(narrowed["sessions"]) == count, profile


def test_active_profile_list_has_no_profile_counts(merged_rows):
    resp = _payload(all_profiles=False)
    assert "profile_counts" not in resp and "sessions_profile" not in resp
    assert {r["session_id"] for r in resp["sessions"]} == {"d1", "d2"}
    assert resp["other_profile_count"] == 3  # a1, b1, b-arch (CLI rows of others are not loaded)


def test_scope_profile_is_part_of_the_cache_key():
    base = dict(active_profile="default", all_profiles=True, show_cli_sessions=True,
                show_previous_messaging_sessions=False, show_cron_sessions=False)
    unscoped = routes._session_list_cache_key(**base)
    alpha = routes._session_list_cache_key(**base, scope_profile="alpha")
    beta = routes._session_list_cache_key(**base, scope_profile="beta")
    assert len({unscoped, alpha, beta}) == 3
    # Without a scope the key keeps its old shape (the cache module unpacks the
    # leading fields by position).
    assert unscoped[:3] == alpha[:3] and len(alpha) == len(unscoped) + 1


@pytest.mark.parametrize("query,expected", [("", None), ("sessions_profile=", None),
                                             ("sessions_profile=default", "default"),
                                             ("sessions_profile=alpha", "alpha")])
def test_sessions_profile_query_accepts_known_profiles(monkeypatch, query, expected):
    import api.window_profile as wp

    monkeypatch.setattr(wp, "_profile_exists", lambda name: name in ("default", "alpha"))
    assert routes._sessions_profile_query(urlparse("/api/sessions?all_profiles=1&" + query)) == expected


@pytest.mark.parametrize("value", ["ghost", "../x", "Alpha", "a" * 65, "all"])
def test_sessions_profile_query_fails_closed(monkeypatch, value):
    import api.window_profile as wp

    monkeypatch.setattr(wp, "_profile_exists", lambda name: name in ("default", "alpha"))
    with pytest.raises(ValueError):
        routes._sessions_profile_query(urlparse("/api/sessions?sessions_profile=" + value))


def _get(base_url, path):
    try:
        with urllib.request.urlopen(base_url + path, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_live_sessions_endpoint_validates_and_reports_profile_counts(base_url):
    from tests.conftest import TEST_STATE_DIR

    (TEST_STATE_DIR / "profiles" / "spf-alpha").mkdir(parents=True, exist_ok=True)
    status, body = _get(base_url, "/api/sessions?all_profiles=1&sessions_profile=spf-ghost")
    assert status == 400, body
    status, body = _get(base_url, "/api/sessions?all_profiles=1&sessions_profile=..%2Fx")
    assert status == 400, body
    status, body = _get(base_url, "/api/sessions?all_profiles=1&sessions_profile=spf-alpha")
    assert status == 200, body
    assert body["all_profiles"] is True and body["sessions_profile"] == "spf-alpha"
    assert isinstance(body["profile_counts"], dict)
    assert all(r.get("profile") == "spf-alpha" for r in body["sessions"])
    # Without all_profiles the parameter is ignored (the list is the request's profile).
    status, body = _get(base_url, "/api/sessions?sessions_profile=spf-ghost")
    assert status == 200 and "profile_counts" not in body


# ── Client: per-window filter in the URL, tabs, fetch scope ──────────────────

def _extract_block(start_marker: str, end_marker: str) -> str:
    start = SESSIONS_JS.index(start_marker)
    return SESSIONS_JS[start:SESSIONS_JS.index(end_marker, start)]


def _extract_function(name: str) -> str:
    m = re.search(r"\nfunction " + re.escape(name) + r"\(", SESSIONS_JS)
    assert m, name
    start = m.start() + 1
    depth = 0
    i = SESSIONS_JS.index("{", start)
    while True:
        ch = SESSIONS_JS[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return SESSIONS_JS[start:i + 1]
        i += 1


def _client_harness(url: str, stored_flag=None, body: str = "") -> dict:
    filter_block = _extract_block("const SESSIONS_PROFILE_PARAM = 'sessions_profile';",
                                  "_restoreShowAllProfiles();\n_restoreSessionSourceFilter();")
    tabs_block = _extract_block("function _sessionProfileTabGroups(){", "function _clearSessionSourceTabCounts() {")
    script = f"""
const store = {{}};
{"store['hermes-show-all-profiles'] = " + json.dumps(stored_flag) + ";" if stored_flag is not None else ""}
global.localStorage = {{
  getItem: k => (k in store ? store[k] : null),
  setItem: (k, v) => {{ store[k] = String(v); }},
  removeItem: k => {{ delete store[k]; }},
}};
let href = {json.dumps(url)};
global.window = {{
  get location() {{ return {{ href }}; }},
  history: {{ state: null, replaceState: (_s, _t, next) => {{ href = new URL(next, href).href; }} }},
}};
global.S = {{ activeProfile: 'alpha', activeProfileIsDefault: false }};
global.t = (key, n) => key === 'sessions_profile_all' ? `All (${{n}})` : key;
function _profileMatchesActiveProfile(profile, active) {{ return String(profile||'default') === String(active||'default'); }}
class El {{
  constructor(tag) {{ this.tag = tag; this.children = []; this.dataset = {{}}; this.attrs = {{}}; this.className = ''; this.textContent = ''; }}
  appendChild(c) {{ this.children.push(c); return c; }}
  setAttribute(k, v) {{ this.attrs[k] = v; }}
}}
global.document = {{ createElement: tag => new El(tag) }};
let renders = 0;
global.renderSessionList = () => {{ renders++; return Promise.resolve(); }};
global.setTimeout = fn => {{ fn(); return 1; }};
const SHOW_ALL_PROFILES_STORAGE_KEY = 'hermes-show-all-profiles';
let _showAllProfiles = false;
{filter_block}
{tabs_block}
{_extract_function('_sessionListQueryString').replace("_requestedSessionSidebarSource()", "'webui'").replace("if(_sessionListExcludeHiddenEnabled()) qs.set('exclude_hidden','1');", "").replace("if(_showArchived){", "if(false){")}
_restoreShowAllProfiles();
const out = {{}};
{body}
out.href = href;
out.store = store;
console.log(JSON.stringify(out));
"""
    res = subprocess.run([NODE], input=script, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def _tabs_summary():
    return """
const tabs = _renderSessionProfileTabs();
out.tabs = tabs ? tabs.children.map(b => [b.dataset.sessionsProfile, b.textContent, b.attrs['aria-pressed']]) : null;
"""


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_link_with_filter_opens_already_filtered():
    out = _client_harness("http://h/session/abc?sessions_profile=beta", body="""
out.filter = _sessionProfileFilter;
out.showAll = _showAllProfiles;
out.query = _sessionListQueryString();
""")
    assert out["filter"] == "beta" and out["showAll"] is True
    assert "all_profiles=1" in out["query"] and "sessions_profile=beta" in out["query"]
    assert out["href"] == "http://h/session/abc?sessions_profile=beta"


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_tabs_render_per_profile_counts_and_all():
    out = _client_harness("http://h/", body="""
_applySessionProfileTabPayload({ all_profiles: true, other_profile_count: 3,
  profile_counts: { default: 2, alpha: 4, beta: 1 } });
""" + _tabs_summary())
    assert out["tabs"] == [
        ["alpha", "alpha (4)", "true"],      # the window's own profile first, selected by default
        ["beta", "beta (1)", "false"],
        ["default", "default (2)", "false"],
        ["all", "All (7)", "false"],
    ]


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_choosing_tabs_updates_this_windows_url_only():
    out = _client_harness("http://h/session/abc?x=1", body="""
_applySessionProfileTabPayload({ all_profiles: true, profile_counts: { alpha: 1, beta: 1 } });
let tabs = _renderSessionProfileTabs();
tabs.children.find(b => b.dataset.sessionsProfile === 'all').onclick();
out.afterAll = [_sessionProfileFilter, window.location.href, _sessionListQueryString()];
tabs.children.find(b => b.dataset.sessionsProfile === 'beta').onclick();
out.afterBeta = [_sessionProfileFilter, window.location.href, _sessionListQueryString()];
tabs.children.find(b => b.dataset.sessionsProfile === 'alpha').onclick();
out.afterOwn = [_sessionProfileFilter, window.location.href, _showAllProfiles];
out.renders = renders;
""")
    assert out["afterAll"][0] == "all"
    assert out["afterAll"][1] == "http://h/session/abc?x=1&sessions_profile=all"
    assert "all_profiles=1" in out["afterAll"][2] and "sessions_profile=" not in out["afterAll"][2]
    assert out["afterBeta"][:2] == ["beta", "http://h/session/abc?x=1&sessions_profile=beta"]
    assert "sessions_profile=beta" in out["afterBeta"][2]
    # The window's own profile is the default view: the parameter is dropped.
    assert out["afterOwn"] == ["", "http://h/session/abc?x=1", False]
    assert out["renders"] == 3
    assert out["store"] == {}  # nothing shared across windows


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_default_view_fetches_counts_once_other_profiles_exist():
    out = _client_harness("http://h/", body="""
out.before = _sessionListQueryString();
_applySessionProfileTabPayload({ all_profiles: false, other_profile_count: 2 });
out.after = _sessionListQueryString();
out.renders = renders;
out.showAll = _showAllProfiles;
""")
    assert "all_profiles" not in out["before"]
    # The list stays narrowed to the window's profile; the aggregate only adds counts.
    assert "all_profiles=1" in out["after"] and "sessions_profile=alpha" in out["after"]
    assert out["renders"] == 1 and out["showAll"] is False


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_single_profile_or_isolated_mode_shows_no_tabs():
    out = _client_harness("http://h/?sessions_profile=beta", body="""
_applySessionProfileTabPayload({ all_profiles: false, other_profile_count: 0 });
""" + _tabs_summary())
    assert out["tabs"] is None


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("stored,url,expected", [
    ("1", "http://h/", "all"),                         # old shared preference migrates once
    ("1", "http://h/?sessions_profile=beta", "beta"),  # the URL wins
    ("0", "http://h/", ""),
])
def test_old_shared_preference_is_migrated_and_removed(stored, url, expected):
    out = _client_harness(url, stored_flag=stored, body="out.filter = _sessionProfileFilter;")
    assert out["filter"] == expected
    assert out["store"] == {}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_malformed_filter_in_the_url_is_dropped():
    out = _client_harness("http://h/?sessions_profile=..%2Fx", body="out.filter = _sessionProfileFilter;")
    assert out["filter"] == "" and out["href"] == "http://h/"


def test_session_urls_keep_the_filter_parameter():
    # In-app navigation to /session/<id> rebuilds the URL from the current one,
    # keeping unrelated parameters, so the filter survives opening a session.
    body = _extract_function("_sessionUrlForSid")
    for dropped in ("'session'", "'session_id'", "'q'", "'prompt'", "'send'", "'exact'"):
        assert f"current.searchParams.delete({dropped})" in body
    assert "sessions_profile" not in body


def test_profile_tabs_sit_next_to_the_source_tabs():
    render = _extract_block("if(window._showCliSessions || cliSessionCount>0){", "// Show/hide archived toggle")
    assert render.index("session-source-tabs") < render.index("_renderSessionProfileTabs()")


# ── Review fixes: stale filter after a deleted profile; cache scope per tab ──

def _extract_async_function(name: str) -> str:
    m = re.search(r"\nasync function " + re.escape(name) + r"\(", SESSIONS_JS)
    assert m, name
    start = m.start() + 1
    depth = 0
    i = SESSIONS_JS.index("{", start)
    while True:
        ch = SESSIONS_JS[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return SESSIONS_JS[start:i + 1]
        i += 1


def _refresh_harness(url: str, failure: dict, cached_scope=None) -> dict:
    """Run _runRenderSessionListRefresh with the list request failing."""
    refresh = _extract_async_function("_runRenderSessionListRefresh")
    return _client_harness(url, body=f"""
let _pendingSessionListPayload=null, _contentSearchResults=[], _sessionListHasLoadedOnce=true;
const _SESSION_LIST_BOOT_TIMEOUT_MS=1000;
let _renderSessionListGen=1, _profileSwitchListEmbargo=false, _sessionListSkeletonActive=true;
let _allSessions=[{{session_id:'cached'}}], _sidebarReferenceSessions=[];
let _allSessionsScope={json.dumps(cached_scope)};
const calls={{errors:0, repaint:0, cleared:0, rerender:[], requested:[]}};
const $=()=>({{value:''}});
const _requestedSessionSidebarSource=()=>'webui';
const _sessionListExcludeHiddenEnabled=()=>false;
const _isSessionListUserInteracting=()=>false;
const _applySessionListPayload=()=>{{ calls.applied=true; }};
const _showSessionListLoadError=()=>{{ calls.errors++; }};
const _repaintSidebarForBackgroundChurn=()=>{{ calls.repaint++; }};
const _repaintSidebarKeepingProjectPicker=()=>{{ calls.repaint++; }};
const _clearSessionSourceTabCounts=()=>{{ calls.cleared++; }};
const _loadSidebarSessionListPayload=async(qs)=>{{
  calls.requested.push(qs);
  const err=new Error({json.dumps(failure['message'])}); err.status={failure['status']}; throw err;
}};
renderSessionList=(opts)=>{{ calls.rerender.push(opts); return Promise.resolve(); }};
{refresh}
(async()=>{{
  await _runRenderSessionListRefresh({{deferWhileInteracting:true}}, 1);
  out.calls=calls; out.filter=_sessionProfileFilter; out.showAll=_showAllProfiles;
  out.allSessions=_allSessions.map(s=>s.session_id); out.scope=_allSessionsScope;
  out.query=_sessionListQueryString(); out.href=window.location.href;
  console.log(JSON.stringify(out));
}})();
""")


UNKNOWN_PROFILE = {"status": 400, "message": "Unknown sessions_profile"}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_deleted_profile_filter_is_dropped_and_default_list_loaded():
    out = _refresh_harness("http://h/session/abc?x=1&sessions_profile=ghost", UNKNOWN_PROFILE)
    assert "sessions_profile=ghost" in out["calls"]["requested"][0]
    assert out["filter"] == "" and out["showAll"] is False
    assert out["href"] == "http://h/session/abc?x=1"  # removed from this window's URL
    assert "sessions_profile=ghost" not in out["query"]
    assert out["calls"]["rerender"] == [{"deferWhileInteracting": False}]
    assert out["calls"]["errors"] == 0


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
@pytest.mark.parametrize("url,failure", [
    ("http://h/?sessions_profile=all", UNKNOWN_PROFILE),          # All is never "unknown"
    ("http://h/", UNKNOWN_PROFILE),                               # no filter to drop: no loop
    ("http://h/?sessions_profile=beta", {"status": 400, "message": "Bad request"}),
    ("http://h/?sessions_profile=beta", {"status": 500, "message": "Unknown sessions_profile"}),
])
def test_other_failures_keep_the_filter_and_show_the_error(url, failure):
    before = _client_harness(url, body="out.filter=_sessionProfileFilter;")["filter"]
    out = _refresh_harness(url, failure)
    assert out["filter"] == before
    assert out["calls"]["rerender"] == []
    assert out["calls"]["errors"] == 1


def _scope(profile_filter):
    return {"profile": "alpha", "allProfiles": True, "profileFilter": profile_filter,
            "sidebarSource": "webui", "excludeHidden": False}


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_failed_tab_does_not_show_another_tabs_cached_rows():
    # Rows of tab "beta" are cached; tab "gamma" is selected and its request fails.
    out = _refresh_harness("http://h/?sessions_profile=gamma", {"status": 503, "message": "down"},
                           cached_scope=_scope("beta"))
    assert out["allSessions"] == []
    assert out["scope"]["profileFilter"] == "gamma"
    assert out["calls"]["cleared"] == 1


@pytest.mark.skipif(NODE is None, reason="node not on PATH")
def test_failed_refresh_of_the_same_tab_keeps_its_cached_rows():
    out = _refresh_harness("http://h/?sessions_profile=beta", {"status": 503, "message": "down"},
                           cached_scope=_scope("beta"))
    assert out["allSessions"] == ["cached"]
    assert out["calls"]["cleared"] == 0 and out["calls"]["repaint"] == 1


def test_loaded_cache_scope_records_the_profile_filter():
    block = SESSIONS_JS[SESSIONS_JS.index("  _allSessionsScope = {"):]
    block = block[:block.index("};")]
    assert "profileFilter: _sessionProfileFilter," in block
