"""#8782: the #8245 follow-ups — a delegated child keeps its parent's sidebar group.

Four residuals of #8245 (delegated children follow their parent's group):

1. A child that became sidecar-backed stopped following its parent: the server
   files it by its raw source, so it left the CLI payload and reappeared in the
   WebUI group.
2. The client's fallback profile key did not match the server's
   (``_sidebar_profile_group_key`` folds None/''/'default'/renamed root into one
   group; the client keyed the raw ``profile || profile_name`` string).
3. Nesting and archived-parent references still matched children to parents by
   bare session id, so two profiles holding the same id could nest a child under
   another profile's parent.
4. (low) An archived child showed as a top-level row until its parent's archive
   page loaded.

The server-side tests drive the REAL payload builder over a REAL state.db and a
REAL persisted WebUI sidecar (no monkeypatched ``all_sessions``); the client-side
tests drive the REAL helpers from ``static/sessions.js`` under node.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SESSIONS_JS = REPO / "static" / "sessions.js"
NODE = shutil.which("node")

requires_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


# ---------------------------------------------------------------------------
# Server-side: a REAL sidecar for a child of a CLI parent.
# ---------------------------------------------------------------------------

_PROBE = r'''
import json, sqlite3, sys
from pathlib import Path
from api import models, routes

home, workspace, scenario = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
SCHEMA = """CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, title TEXT, model TEXT, started_at REAL,
  message_count INTEGER, parent_session_id TEXT, model_config TEXT, end_reason TEXT, ended_at REAL);
CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, timestamp REAL);"""
clock = [1800000000.0]


def add(db, sid, source, parent=None, delegate=None, end_reason=None):
    clock[0] += 10
    cfg = json.dumps({"_delegate_from": delegate}) if delegate else None
    db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?)",
               (sid, source, "Title " + sid, "m", clock[0], 2, parent, cfg, end_reason,
                clock[0] + 5 if end_reason else None))
    for role in ("user", "assistant"):
        db.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES (?,?,?,?)",
                   (sid, role, "x", clock[0]))
    return clock[0]


def sidecar(sid, parent=None, *, profile="default", source_tag="subagent", is_cli=False,
            read_only=True, archived=False, ts=None):
    s = models.Session(sid, title="Opened " + sid, workspace=workspace, profile=profile,
                       messages=[{"role": "user", "content": "x", "timestamp": ts},
                                 {"role": "assistant", "content": "x", "timestamp": ts}],
                       created_at=ts, updated_at=ts, parent_session_id=parent,
                       session_source="other" if source_tag == "subagent" else source_tag,
                       source_tag=source_tag, raw_source=source_tag, read_only=read_only,
                       is_cli_session=is_cli, archived=archived)
    s.save(touch_updated_at=False)


db = sqlite3.connect(home / "state.db")
db.executescript(SCHEMA)
# A CLI parent and its delegated child, exactly as Hermes Agent records them.
add(db, "ck", "cli")
ts = add(db, "ck-kid", "subagent", parent="ck", delegate="ck")
db.commit()
db.close()

if scenario == "foreign_profile_without_own_db":
    # A REAL second profile, created through the real creator, that owns NO
    # native state.db of its own. It holds a sidecar for the SAME session id
    # that the DEFAULT profile's database records under a CLI parent.
    from api import profiles as profiles_mod
    profiles_mod.create_profile_api("beta")
    beta_db = models._get_profile_home("beta") / "state.db"
    if beta_db.exists():
        beta_db.unlink()
    sidecar("ck-kid", "ck", profile="beta", ts=ts)
    models.clear_cli_sessions_cache()
    payload = routes._build_session_list_cache_payload(
        active_profile="default", all_profiles=True,
        show_cli_sessions=False, include_archived=False,
        show_previous_messaging_sessions=False, show_cron_sessions=False,
        show_claude_code_sessions=False, sidebar_source="webui",
    )
    print(json.dumps({
        "ids": [r["session_id"] for r in payload["sessions"]],
        "profiles": {r["session_id"]: r.get("profile") for r in payload["sessions"]},
        "read_only": {r["session_id"]: r.get("read_only") for r in payload["sessions"]},
        "webui_session_count": payload["webui_session_count"],
        "beta_db_exists": beta_db.exists(),
    }))
    raise SystemExit(0)

if scenario in ("sidecar", "sidecar_archived"):
    # The user opened the delegated child: a WebUI-owned sidecar now exists.
    sidecar("ck-kid", "ck", archived=(scenario == "sidecar_archived"), ts=ts)
elif scenario == "sidecar_archived_parent_later_page":
    # Both the parent and the child are archived, and the parent is OLDER than
    # the child, so the archived pager (newest first) puts the CHILD on page 1
    # and the parent on a later page.
    sidecar("ck", None, source_tag="cli", is_cli=True, read_only=False, archived=True,
            ts=ts - 100)
    sidecar("ck-kid", "ck", archived=True, ts=ts)

models.clear_cli_sessions_cache()

out = {}
for show_cli in (True, False):
    for group in ("webui", "cli"):
        payload = routes._build_session_list_cache_payload(
            active_profile="default", all_profiles=False,
            show_cli_sessions=show_cli, include_archived=False,
            show_previous_messaging_sessions=False, show_cron_sessions=False,
            show_claude_code_sessions=False, sidebar_source=group,
        )
        out["cli=%s %s" % (show_cli, group)] = {
            "ids": [r["session_id"] for r in payload["sessions"]],
            "buckets": {r["session_id"]: r.get("sidebar_is_cli_session")
                        for r in payload["sessions"]},
            "webui_session_count": payload["webui_session_count"],
            "cli_session_count": payload["cli_session_count"],
        }
if scenario == "sidecar_archived_parent_later_page":
    # The archived tab, paged: the child's archived parent lands on a LATER
    # archive page, so it is not on this page.
    page = routes._build_session_list_cache_payload(
        active_profile="default", all_profiles=False, show_cli_sessions=True,
        include_archived=True, archived_limit=1,
        show_previous_messaging_sessions=False, show_cron_sessions=False,
        show_claude_code_sessions=False, sidebar_source="cli",
    )
    out["archived_page"] = {
        "ids": [r["session_id"] for r in page["sessions"]],
        "refs": [r["session_id"] for r in page.get("sidebar_reference_sessions", [])],
        "archived_count": page["archived_count"],
    }
print(json.dumps(out))
'''


def _payloads(scenario: str, tmp_path: Path) -> dict:
    """Run the probe in an isolated HOME with a real state.db and a real sidecar."""
    home = tmp_path / "home"
    state = tmp_path / "webui"
    (state / "sessions").mkdir(parents=True)
    home.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "HERMES_HOME": str(home),
            "HERMES_BASE_HOME": str(home),
            "HERMES_WEBUI_STATE_DIR": str(state),
            "HERMES_WEBUI_ISOLATED_PROFILE": "0",
            "HERMES_DISABLE_LAZY_INSTALLS": "1",
            "HERMES_WEBUI_TEST_NETWORK_BLOCK": "1",
            "PYTHONPATH": str(REPO),
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(home), str(tmp_path), scenario],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_sidecar_backed_child_stays_in_its_parents_cli_group(tmp_path):
    """#8782 (1): opening a delegated child gives it a WebUI sidecar. The server
    then filed it by its raw source, so it left the CLI payload and reappeared
    in the WebUI group. The sidecar-backed child must still travel with its CLI
    parent: it must be in the CLI bucket, absent from the WebUI bucket, and the
    two counters must agree with the buckets."""
    payloads = _payloads("sidecar", tmp_path)

    cli_on = payloads["cli=True cli"]
    assert sorted(cli_on["ids"]) == ["ck", "ck-kid"], cli_on
    assert cli_on["buckets"]["ck-kid"] is True, cli_on
    assert cli_on["webui_session_count"] == 0, cli_on
    assert cli_on["cli_session_count"] == 2, cli_on

    cli_on_webui = payloads["cli=True webui"]
    assert "ck-kid" not in cli_on_webui["ids"], cli_on_webui
    assert cli_on_webui["webui_session_count"] == 0, cli_on_webui
    assert cli_on_webui["cli_session_count"] == 2, cli_on_webui


def test_a_sidecar_backed_child_leaves_the_webui_group_when_the_cli_group_is_hidden(tmp_path):
    """#8782 (1): with the CLI group hidden, the CLI parent leaves the payload
    entirely. Its delegated child must follow it out instead of staying behind
    as a WebUI conversation that can never render (the parent's group is
    hidden, so the child renders nowhere)."""
    payloads = _payloads("sidecar", tmp_path)

    cli_off_webui = payloads["cli=False webui"]
    assert "ck-kid" not in cli_off_webui["ids"], (
        f"a CLI-owned child must not stay in the WebUI group: {cli_off_webui}")
    assert cli_off_webui["webui_session_count"] == 0, cli_off_webui
    assert cli_off_webui["cli_session_count"] == 0, cli_off_webui

    cli_off_cli = payloads["cli=False cli"]
    assert "ck-kid" not in cli_off_cli["ids"], cli_off_cli


def test_a_profile_without_its_own_db_keeps_its_sidecar_backed_child(tmp_path):
    """#8782 (1) negative: a named profile that owns NO native ``state.db`` must
    leave its own lineage and host source UNKNOWN — it must never borrow the
    request's active database.

    The sidecar is owned by a second profile created through the real profile
    creator, and it carries the SAME session id the default profile's database
    records under a CLI parent. Resolving that profile through the generic
    resolver fell back to the active profile's database, so ANOTHER owner's
    lineage and host source decided this profile's bucket and removed its row
    from the payload entirely (``sessions=[]``, ``webui_session_count=0``).

    The owner-strict resolver keeps the row, with its read-only and
    source-ownership flags intact."""
    out = _payloads("foreign_profile_without_own_db", tmp_path)

    assert out["beta_db_exists"] is False, out
    assert out["ids"] == ["ck-kid"], (
        f"another profile's database must not remove this profile's sidecar: {out}")
    assert out["profiles"]["ck-kid"] == "beta", out
    assert out["read_only"]["ck-kid"] is True, out
    assert out["webui_session_count"] == 1, out


@requires_node
def test_an_archived_child_gets_a_reference_row_for_its_later_page_parent(tmp_path):
    """#8782 (4): an archived child's parent can sit on a LATER archive page.
    The browser then has no parent row to nest under, so the server publishes
    the parent's reference row with the page. The counts stay the same either
    way.

    The client side is driven with the REAL response shape: the page's rows
    arrive as the matched sessions and the hidden ancestor arrives in the
    SEPARATE ``sidebar_reference_sessions`` collection (it is NOT part of the
    page). The assertions check the profile-QUALIFIED keys, because
    ``rendered`` is keyed by ``profile:session_id``."""
    payloads = _payloads("sidecar_archived_parent_later_page", tmp_path)
    page = payloads["archived_page"]
    assert page["ids"] == ["ck-kid"], page
    # The parent is NOT on this page (it is on a later one); the reference row
    # is what tells the browser the child has a hidden archived ancestor.
    assert page["refs"] == ["ck"], page
    assert page["archived_count"] == 2, page

    # With the archived view OPEN, archived rows are meant to be listed, so the
    # child stays a top-level archived row until its parent's page loads; the
    # reference row must reach the render's suppression context.
    out = _run("""
global._showArchived = true;
global._activeProject = NO_PROJECT_FILTER;
global._sessionSourceFilter = 'cli';
const child = {session_id:'ck-kid', profile:'default', parent_session_id:'ck',
  relationship_type:'child_session', raw_source:'subagent', source_tag:'subagent',
  session_source:'other', is_cli_session:false, read_only:true, archived:true,
  message_count:3, last_message_at:101, updated_at:101, sidebar_is_cli_session:true};
const ref = {session_id:'ck', profile:'default', archived:true, session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true, message_count:5,
  last_message_at:100, updated_at:100, sidebar_is_cli_session:true};
// The REAL response shape: the page holds only the child; the hidden archived
// ancestor arrives in the separate reference collection.
global._sidebarReferenceSessions = [ref];
const part = _partitionSidebarSessionRows([child], null);
const scopedRefs = _scopedSidebarReferenceRows(true, part.projectIdFor);
const out = _renderSidebarRowsFromRawSessions(part.sessionsRaw,
  [...part.cliReferenceRaw, ...scopedRefs]);
const key = r => (r.profile||'default')+':'+r.session_id;
const rendered = {};
for (const row of out) {
  rendered[key(row)] = null;
  for (const c of (row._child_sessions||[])) rendered[key(c)] = key(row);
}
console.log(JSON.stringify({rendered, top: out.map(key), scopedRefs: scopedRefs.map(key)}));
""")
    assert out["scopedRefs"] == ["default:ck"], (
        f"the hidden archived ancestor must reach the render's reference set: {out}")
    # The page carries only the child, so it has no loaded parent row to nest
    # under and stays top-level in the archived view.
    assert out["top"] == ["default:ck-kid"], out
    assert out["rendered"]["default:ck-kid"] is None, (
        f"the child has no loaded parent on this page, so it stays top-level: {out}")


@requires_node
def test_a_reference_row_suppresses_a_live_child_of_a_hidden_archived_parent():
    """#8782 (4): the reference row earns its place by suppressing a child whose
    archived ancestor is NOT in the current view.

    A live (non-archived) child whose parent is archived is listed in the
    normal view while its parent is not. The reference row tells the render
    that the child has a hidden archived ancestor, so the child must not be
    listed at all — otherwise it would render as a parentless top-level row."""
    out = _run("""
global._showArchived = false;
global._activeProject = NO_PROJECT_FILTER;
global._sessionSourceFilter = 'cli';
const child = {session_id:'ck-kid', profile:'default', parent_session_id:'ck',
  relationship_type:'child_session', raw_source:'subagent', source_tag:'subagent',
  session_source:'other', is_cli_session:false, read_only:true, archived:false,
  message_count:3, last_message_at:101, updated_at:101, sidebar_is_cli_session:true};
const ref = {session_id:'ck', profile:'default', archived:true, session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true, message_count:5,
  last_message_at:100, updated_at:100, sidebar_is_cli_session:true};
global._sidebarReferenceSessions = [ref];
const part = _partitionSidebarSessionRows([child], null);
const scopedRefs = _scopedSidebarReferenceRows(true, part.projectIdFor);
const out = _renderSidebarRowsFromRawSessions(part.sessionsRaw,
  [...part.cliReferenceRaw, ...scopedRefs]);
const key = r => (r.profile||'default')+':'+r.session_id;
const rendered = {};
for (const row of out) {
  rendered[key(row)] = null;
  for (const c of (row._child_sessions||[])) rendered[key(c)] = key(row);
}
console.log(JSON.stringify({rendered, top: out.map(key), scopedRefs: scopedRefs.map(key),
  sessionsRaw: part.sessionsRaw.map(key)}));
""")
    assert out["sessionsRaw"] == ["default:ck-kid"], (
        f"the live child must survive the partition: {out}")
    assert out["scopedRefs"] == ["default:ck"], (
        f"the archived ancestor must reach the reference set: {out}")
    assert out["rendered"] == {} and out["top"] == [], (
        f"a child with a hidden archived ancestor must not be listed: {out}")


@requires_node
def test_an_archived_child_nests_under_its_loaded_parent():
    """#8782 (4) control: once the parent IS on the page, the child nests under
    it instead of standing as a top-level row. This control must keep passing —
    archived children are not broadly hidden."""
    out = _run("""
global._showArchived = true;
global._activeProject = NO_PROJECT_FILTER;
global._sessionSourceFilter = 'cli';
const child = {session_id:'ck-kid', profile:'default', parent_session_id:'ck',
  relationship_type:'child_session', raw_source:'subagent', source_tag:'subagent',
  session_source:'other', is_cli_session:false, read_only:true, archived:true,
  message_count:3, last_message_at:101, updated_at:101, sidebar_is_cli_session:true};
const parent = {session_id:'ck', profile:'default', archived:true, session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true, message_count:5,
  last_message_at:100, updated_at:100, sidebar_is_cli_session:true};
global._sidebarReferenceSessions = [];
const part = _partitionSidebarSessionRows([child, parent], null);
const out = _renderSidebarRowsFromRawSessions(part.sessionsRaw,
  [...part.cliReferenceRaw, ..._scopedSidebarReferenceRows(true, part.projectIdFor)]);
const key = r => (r.profile||'default')+':'+r.session_id;
const rendered = {};
for (const row of out) {
  rendered[key(row)] = null;
  for (const c of (row._child_sessions||[])) rendered[key(c)] = key(row);
}
console.log(JSON.stringify({rendered, top: out.map(key)}));
""")
    assert out["top"] == ["default:ck"], out
    assert out["rendered"]["default:ck-kid"] == "default:ck", (
        f"a loaded parent must keep its child nested under it: {out}")


# ---------------------------------------------------------------------------
# Server-side: archived-parent references must be profile-scoped.
# ---------------------------------------------------------------------------


def _routes():
    import api.routes as routes  # noqa: F401 (ensures the repo import path is set up)
    return routes


def _sidebar_row(sid, profile, *, archived=False, parent=None):
    row = {"session_id": sid, "profile": profile, "archived": archived}
    if parent:
        row["parent_session_id"] = parent
    return row


def test_archived_parent_reference_keeps_its_own_profile():
    """#8782 (3): the hidden-archived reference rows are matched to a visible
    child by BARE session id. With All profiles on, two profiles can hold the
    same id, so alpha's child resolved beta's same-id archived parent: the
    reference row belonged to another profile, and the client then nested (or
    hid) the child under the wrong parent. The lookup must be scoped to the
    child's own profile group."""
    routes = _routes()
    visible = [_sidebar_row("c", "alpha", parent="p")]
    archived = [
        _sidebar_row("p", "alpha", archived=True),
        _sidebar_row("p", "beta", archived=True),
    ]
    refs = routes._hidden_archived_sidebar_reference_sessions(visible, archived)
    assert [(r["session_id"], r.get("profile")) for r in refs] == [("p", "alpha")], refs


# ---------------------------------------------------------------------------
# Client-side: the REAL helpers from static/sessions.js under node.
# ---------------------------------------------------------------------------

_CLIENT_PREAMBLE = r"""
const src = %s;
function extractFunc(name) {
  const start = src.search(new RegExp('function\\s+' + name + '\\s*\\('));
  if (start < 0) throw new Error(name + ' not found');
  let i = src.indexOf('{', start) + 1, depth = 1;
  while (depth > 0 && i < src.length) { if (src[i] === '{') depth++; else if (src[i] === '}') depth--; i++; }
  return src.slice(start, i);
}
function _isCliSession(s){ return !!(s && (s.is_cli_session || s.session_source==='cli')); }
function _isExternalSession(s){ return !!(s && (s.is_cli_session || s.session_source === 'messaging')); }
function _isMessagingSession(s){ return !!(s && s.session_source==='messaging'); }
function _hasUnreadForSession(s){ return !!(s && s.has_unread); }
function _sessionDisplayTitle(s){ return s && s.title; }
Object.assign(global, {_isCliSession, _isExternalSession, _isMessagingSession, _hasUnreadForSession, _sessionDisplayTitle});
global.INFLIGHT = {};
global.NO_PROJECT_FILTER = '__no_project__';
global.window = {};
global._archivedCliCount = 0; global._archivedWebuiCount = 0;
global._sidebarReferenceSessions = [];
global.S = { session: null, busy: false, activeStreamId: null };
global._showArchived = false;
global._sessionSourceFilter = 'webui';
for (const fn of ['_isSessionLocallyStreaming','_hasPendingUserMessageSignal','_isSessionEffectivelyStreaming',
  '_isChildSession','_isForkWithResolvableParent','_sessionLineageKey','_sidebarLineageKeyForRow',
  '_collapseSessionLineageForSidebar','_attachChildSessionsToSidebarRows','_sessionAttentionState',
  '_sidebarRowHasVisibleMessages','_isDelegatedSubagentRow','_sidebarProjectResolver','_sidebarRowsById','_sidebarHasUnprojectedRows',
  '_isDelegatedSubagentChild','_sidebarSameProfileForLineage','_sidebarDisplayBucketIsCli',
  '_partitionSidebarSessionRows','_scopedSidebarReferenceRows','_renderSidebarRowsFromRawSessions']) {
  eval.call(global, extractFunc(fn));
}
"""


def _run(scenario: str) -> dict:
    assert NODE is not None
    source = (_CLIENT_PREAMBLE % json.dumps(SESSIONS_JS.read_text(encoding="utf-8"))) + scenario
    result = subprocess.run(
        [NODE], input=source, cwd=str(REPO), capture_output=True, text=True,
        encoding="utf-8", timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


@requires_node
def test_the_client_fallback_profile_key_matches_the_servers_group_key():
    """#8782 (2): the client's fallback profile key used the raw
    ``profile || profile_name`` string, while the server's
    ``_sidebar_profile_group_key`` folds None, '', 'default' and a renamed root
    into ONE group. A parent tagged '' and a child tagged 'default' are the same
    profile for the server, so the client must resolve the child against that
    parent too — otherwise the client and the server disagree about the child's
    bucket.

    The disagreement is only observable when the bare-id fallback cannot paper
    over it: another profile must hold a same-id parent, so the bare-id map
    resolves THAT row instead of the child's own profile's parent. The server
    resolves the child's parent inside the child's profile group, so the
    child's bucket is the ROOT parent's (CLI); the client resolved the other
    profile's (WebUI) parent and kept the child's own WebUI bucket."""
    out = _run("""
global._activeProject = NO_PROJECT_FILTER;
const base = { message_count:5, last_message_at:100, updated_at:100 };
// The root profile's parent: no profile tag at all. The child says 'default'.
// The server folds both onto the root group, so the child follows THIS parent.
const rootParent = Object.assign({}, base, {session_id:'p1', profile:'', session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true});
const child = {session_id:'c1', profile:'default', parent_session_id:'p1',
  relationship_type:'child_session', raw_source:'subagent', source_tag:'subagent',
  session_source:'other', is_cli_session:false, read_only:true, message_count:3,
  last_message_at:101, updated_at:101};
// Another profile holds a same-id parent, inserted FIRST so the bare-id map
// resolves it. It is a WebUI parent, so following it would keep the child in
// the WebUI group — the disagreement the server does not have.
const foreignParent = Object.assign({}, base, {session_id:'p1', profile:'alpha',
  session_source:'webui', raw_source:'webui', source_tag:'webui', is_cli_session:false});
const rows = _sidebarRowsById([[foreignParent, rootParent, child]]);
const memo = new Map();
console.log(JSON.stringify({
  cli: _sidebarDisplayBucketIsCli(child, rows, memo),
  parentCli: _sidebarDisplayBucketIsCli(rootParent, rows, memo),
  foreignCli: _sidebarDisplayBucketIsCli(foreignParent, rows, memo),
}));
""")
    # The root group's parent is a CLI row; the other profile's same-id parent
    # is a WebUI row. The child belongs to the root group, so it follows the
    # CLI parent.
    assert out["parentCli"] is True, out
    assert out["foreignCli"] is False, out
    assert out["cli"] is True, (
        f"the client must resolve a '' parent for a 'default' child: {out}")



@requires_node
def test_a_foreign_profiles_archived_parent_does_not_hide_the_child():
    """#8782 (3): the attach step resolves a child's archived ancestor by BARE
    session id. With All-profiles on, another profile can hold the same id, so
    the OTHER profile's archived parent hid this profile's child: the child
    disappeared from the sidebar entirely, even though its own parent is not
    archived at all.

    The lookup must be scoped to the child's own profile group."""
    out = _run("""
global._activeProject = NO_PROJECT_FILTER;
const base = { message_count:5, last_message_at:100, updated_at:100 };
const child = {session_id:'shared_c', profile:'alpha', parent_session_id:'shared_p',
  relationship_type:'child_session', raw_source:'subagent', source_tag:'subagent',
  session_source:'other', is_cli_session:false, read_only:true, message_count:3,
  last_message_at:101, updated_at:101};
// beta's archived parent shares the id. It is NOT alpha's parent: alpha's own
// parent is not archived, so alpha's child must still be listed.
const foreignRef = Object.assign({}, base, {session_id:'shared_p', profile:'beta', archived:true,
  session_source:'cli', raw_source:'cli', source_tag:'cli', is_cli_session:true});
const out = _attachChildSessionsToSidebarRows([child], [child], [foreignRef], null);
const key = r => (r.profile||'default')+':'+r.session_id;
const rendered = {};
for (const row of out) {
  rendered[key(row)] = null;
  for (const c of (row._child_sessions||[])) rendered[key(c)] = key(row);
}
console.log(JSON.stringify({rendered, top: out.map(key)}));
""")
    assert "alpha:shared_c" in out["rendered"], (
        f"another profile's archived parent must not hide this child: {out}")
    assert out["rendered"]["alpha:shared_c"] is None, (
        f"the child must render as a top-level row in its own profile: {out}")


@requires_node
def test_the_client_nests_a_child_under_its_own_profiles_same_id_parent():
    """#8782 (3): the client attached a child to its parent by BARE session id.
    With All profiles on, two profiles can hold the same ids, so beta's child
    attached under alpha's same-id parent (the reverse also holds). The lookup
    must be scoped to the child's own profile group.

    Both parents sit in the CLI group, so both tabs list them: the child's own
    parent must be the one it renders under."""
    out = _run("""
global._activeProject = NO_PROJECT_FILTER;
const base = { message_count:5, last_message_at:100, updated_at:100 };
// alpha: a CLI parent 'shared_p' with a delegated child 'shared_c'.
// beta:  a CLI parent 'shared_p' with a delegated child 'shared_c'.
// Both parents are CLI, so both land in the CLI tab together and the bare-id
// lookup can hand a child the other profile's parent.
const aP = Object.assign({}, base, {session_id:'shared_p', profile:'alpha', session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true});
const bP = Object.assign({}, base, {session_id:'shared_p', profile:'beta', session_source:'cli',
  raw_source:'cli', source_tag:'cli', is_cli_session:true});
const child = {session_id:'shared_c', parent_session_id:'shared_p', relationship_type:'child_session',
  raw_source:'subagent', source_tag:'subagent', session_source:'other', is_cli_session:false,
  read_only:true, message_count:3, last_message_at:101, updated_at:101};
const aC = Object.assign({}, child, {profile:'alpha'});
const bC = Object.assign({}, child, {profile:'beta'});
global._allSessions = [aP, aC, bP, bC];
global._sessionSourceFilter = 'cli';
const part = _partitionSidebarSessionRows([aP, aC, bP, bC], null);
const out = _renderSidebarRowsFromRawSessions(part.sessionsRaw,
  [...part.cliReferenceRaw, ..._scopedSidebarReferenceRows(true, part.projectIdFor)]);
const key = r => (r.profile||'default')+':'+r.session_id;
const rendered = {};
for (const row of out) {
  rendered[key(row)] = null;
  for (const c of (row._child_sessions||[])) rendered[key(c)] = key(row);
}
console.log(JSON.stringify({rendered,
  cliRaw: part.cliSessionsRaw.map(key).sort()}));
""")
    assert out["rendered"].get("alpha:shared_c") == "alpha:shared_p", out
    assert out["rendered"].get("beta:shared_c") == "beta:shared_p", out
