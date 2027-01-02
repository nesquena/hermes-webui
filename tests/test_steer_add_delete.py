"""Real-JS regression tests for the steer add/delete lifecycle + status badge (Joe, 2026-12-20).

Joe's directives:
- "Need tests for adding add deleting steers."
- "immediately display a badge right above the steers saying 'Steer processing'"
- "What ever number got handled should be removed from the 'Pending Steer' list."
- The top-right processed badge "should be moved down right on top of 'pending
  steer area' and it should replace the 'Steer Processing' badge we displayed."

The existing test_steer_display.py mirrors the JS logic in Python and never runs
the code the app executes (greptile "Tests skip the app" review on PR #9701). These
tests extract the REAL functions from static/commands.js and run them through node,
so they fail on the pre-fix tree and pass only on the fixed tree.
"""

import json
import subprocess
from pathlib import Path

import pytest

from tests._jsfn import function_body, node_config

REPO = Path(__file__).resolve().parents[1]
CMDS_JS = (REPO / "static" / "commands.js").read_text(encoding="utf-8")
NODE, NODE_AVAILABLE = node_config()


def _run_node(source: str) -> dict:
    if not NODE_AVAILABLE:
        pytest.skip("node not available")
    proc = subprocess.run([NODE, "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


_FUNCS = [
    "_steerCompositeKey",
    "_newSteerId",
    "_steerIsDeleted",
    "_steerPendingList",
    "_showSteerIndicator",
    "_removePendingSteerById",
    "_removeSteerIndicator",
    "_markSteerDelivered",
    "_steerIsRendered",
    "_steerSavedSteerRowMatches",
    "_renderPendingSteerArea",
    "_reappendSteerIndicator",
]


def _steer_harness(ops_js: str) -> str:
    fns = "\n".join(function_body(CMDS_JS, name) for name in _FUNCS)
    return f"""
    const window = {{ _steerPending: [] }};
    const S = {{ session: {{ session_id: 'sess-1' }}, messages: [], activeStreamId: null, pendingFiles: [] }};
    const _steerDeletedTombstones = new Map();
    const _els = {{}};
    const _timers = [];
    function setTimeout(fn, ms){{ _timers.push({{fn, ms}}); return _timers.length; }}
    function clearTimeout(h){{ if(h >= 1 && h <= _timers.length) _timers.splice(h - 1, 1); }}
    function _fireTimers(){{ while(_timers.length){{ const t = _timers.shift(); try{{ t.fn(); }} catch(_e){{}} }} }}
    function _mkEl(tag){{
      const el = {{
        tag, id:'', className:'', textContent:'', dataset:{{}}, style:{{}},
        firstChild:null, children:[], _html:'',
        appendChild(c){{ this.children.push(c); if(!this.firstChild) this.firstChild=c; return c; }},
        insertBefore(c,ref){{ this.children.unshift(c); this.firstChild=c; return c; }},
        remove(){{ this._removed=true; if(_els[this.id]===this) delete _els[this.id]; }},
        addEventListener(){{}}, setAttribute(){{}}, focus(){{}},
        querySelector(){{return null;}}, querySelectorAll(){{return [];}}
      }};
      Object.defineProperty(el, 'innerHTML', {{
        get(){{ return this._html; }},
        set(v){{ this._html=v; if(v==='') this.children.length=0; }}
      }});
      return el;
    }};
    const document = {{
      getElementById(id){{ if(!_els[id]){{ _els[id]=_mkEl('div'); _els[id].id=id; }} return _els[id]; }},
      createElement(tag){{ return _mkEl(tag); }},
      addEventListener(){{}}
    }};
    function fetch(){{ return Promise.resolve({{ ok:true, json:()=>Promise.resolve({{deleted_steers:[]}}) }}); }}
    function requestAnimationFrame(fn){{ fn(); }}
    function _stripSteerOobWrapper(t){{ return t; }}
    // Mirrors production: reads the CURRENT session off S so a chat switch in the
    // ops actually changes what _renderPendingSteerArea renders.
    function _currentSessionId(){{ return (typeof S!=='undefined'&&S&&S.session)?S.session.session_id:null; }}
    function _currentStreamId(){{ return null; }}
    function _steerSegCount(){{ return 0; }}
    function _setupSteerResponseWatch(){{}}
    function _removeSteerFromStreamMessages(k){{}}
    function _applySteerDeleteFilter(){{ return false; }}
    function renderMessages(){{}}
    {fns}
    let _result = null;
    {ops_js}
    console.log(JSON.stringify({{
      pending: window._steerPending.map(s => ({{
        id: s.id, text: s.text, permanent: s.permanent,
        delivered: s.delivered || false, sessionId: s.sessionId
      }})),
      tombstoned: Array.from(_steerDeletedTombstones.keys()),
      result: _result
    }}));
    """


def _delete_harness(ops_js: str) -> str:
    """Use the real stream-removal and ID-aware delete-filter functions."""
    source = _steer_harness(ops_js)
    real_remove = function_body(CMDS_JS, "_removeSteerFromStreamMessages")
    start = CMDS_JS.index("window._applySteerDeleteFilter=function")
    end = CMDS_JS.index("(function _wrapRenderMessagesSteerDeleteFilter", start)
    real_filter = CMDS_JS[start:end]
    source = source.replace(
        "function _removeSteerFromStreamMessages(k){}", real_remove
    )
    source = source.replace(
        "function _applySteerDeleteFilter(){ return false; }",
        real_filter + "\nfunction _applySteerDeleteFilter(){ return window._applySteerDeleteFilter(); }",
    )
    return source


# --- add / delete lifecycle -------------------------------------------------

def test_imported_pending_entry_promotes_with_session_scoped_drain_flag():
    """An imported pending row and its drain flag share one session+ID identity."""
    m = _run_node(_steer_harness("""
      window._steerPending.push({id:'steer-1',text:'Steer 1',sessionId:'sess-1',permanent:false});
      window._steerDrainPromotedIds = new Set(['sess-1:steer-1']);
      S.messages.push({role:'user', content:'Steer 1', display_kind:'steer', session_id:'sess-1', steer_id:'steer-1'});
      S.busy = true;
      _reappendSteerIndicator();
    """))
    assert m["pending"] == [], m


def test_acceptance_reuses_pending_entry_by_steer_id():
    """Optimistic send plus acceptance for the same ID must not double-display."""
    m = _run_node(_steer_harness("""
      const first=_showSteerIndicator('Steer 1',{freshSend:true,sessionId:'sess-1'});
      _showSteerIndicator('Steer 1',{fromAcceptance:true,sessionId:'sess-1',steerId:first.id});
    """))
    assert len(m["pending"]) == 1, m
    assert m["pending"][0]["text"] == "Steer 1"


def test_steer_add_multiple_distinct():
    """Two distinct steers each get their own pending row."""
    m = _run_node(_steer_harness(
        "_showSteerIndicator('Steer 1', {sessionId:'sess-1'}); _showSteerIndicator('Steer 2', {sessionId:'sess-1'});"
    ))
    assert len(m["pending"]) == 2
    assert [p["text"] for p in m["pending"]] == ["Steer 1", "Steer 2"]


def test_steer_add_records_session_owner():
    """Each pending steer carries the owning session id (cross-chat guard)."""
    m = _run_node(_steer_harness("_showSteerIndicator('Steer 1', {sessionId:'sess-1'});"))
    assert m["pending"][0]["sessionId"] == "sess-1"


def test_steer_delete_removes_by_id_and_tombstones():
    """Deleting a pending steer by id removes it and tombstones its text so a
    late acceptance cannot resurrect it."""
    ops = """
    _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _showSteerIndicator('Steer 2', {sessionId:'sess-1'});
    const id1 = window._steerPending[0].id;
    _removePendingSteerById(id1, 'sess-1');
    _result={deletedId:id1};
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 1, f"delete should leave 1 steer, got {len(m['pending'])}"
    assert m["pending"][0]["text"] == "Steer 2"
    assert f"sess-1:{m['result']['deletedId']}" in m["tombstoned"], m
    assert not any("steer 1" in key for key in m["tombstoned"]), m


def test_steer_remove_on_failure_drops_pending():
    """A steer whose delivery failed (upload error / empty text) is removed from
    the pending list, not left marked pending forever."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _removeSteerIndicator('sess-1', entry.id);
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 0, "a failed steer must be removed from pending"


def test_steer_mark_delivered_flags_entry():
    """Acceptance marks the already-pending steer delivered without re-adding it."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _markSteerDelivered('sess-1', entry.id);
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 1
    assert m["pending"][0]["delivered"] is True


def test_drain_flag_scoped_to_session():
    """A drain in chat A must not mark chat B's matching pending steer as
    'processing' with deletion locked (window._steerDrainPromoted is
    session-scoped)."""
    ops = """
    window._steerPending.push({ id:'steer-1', text: 'steer 1', sessionId: 'chat-b', permanent: false });
    window._steerDrainPromotedIds = new Set(['chat-a:steer-1']);
    _renderPendingSteerArea();
    _result = { badgeState: window._steerBadgeState || null };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["badgeState"] is None, (
        "chat A's drain must not lock chat B's matching pending steer"
    )


def test_reappend_does_not_promote_other_session_from_visible_chat():
    """Visible-chat DOM state must not promote another chat's pending steer."""
    ops = """
    const entry = _showSteerIndicator('Chat A steer', {sessionId:'sess-1'});
    S.session.session_id='sess-2';
    S.messages = [{ role: 'user', content: 'Chat A steer delivered', session_id:'sess-1', steer_id:entry.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _reappendSteerIndicator();
    const awayPending = window._steerPending.filter(s => !s.permanent).length;
    const awayFlags = Array.from(window._steerDrainPromotedIds);
    S.session.session_id='sess-1';
    _reappendSteerIndicator();
    _result = {
      awayPending, awayFlags,
      backPending: window._steerPending.filter(s => !s.permanent).length,
      backFlags: Array.from(window._steerDrainPromotedIds)
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["awayPending"] == 1, m["result"]
    assert len(m["result"]["awayFlags"]) == 1 and m["result"]["awayFlags"][0].startswith("sess-1:"), m["result"]
    assert m["result"]["backPending"] == 0, m["result"]
    assert m["result"]["backFlags"] == [], m["result"]


def test_leftover_cleanup_preserves_other_session_drain_flags():
    ops = """
    S.session.session_id = 'sess-2';
    window._steerPending = [
      {id:'steer-1', text:'same', sessionId:'sess-1', leftover:true, permanent:false},
      {id:'steer-1', text:'same', sessionId:'sess-2', permanent:false}
    ];
    window._steerDrainPromotedIds = new Set(['sess-1:steer-1', 'sess-2:steer-1']);
    _steerIsRendered = () => false;
    _steerInlineBoxPresent = () => false;
    _reappendSteerIndicator();
    _result = {
      idFlags: Array.from(window._steerDrainPromotedIds).sort()
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["idFlags"] == ["sess-2:steer-1"], m["result"]


def test_new_processing_cancels_previous_delivered_timer():
    ops = """
    const first = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerDrainPromotedIds = new Set([`sess-1:${first.id}`]);
    S.messages = [{ role: 'user', content: 'Steer 1', display_kind:'steer', session_id:'sess-1', steer_id:first.id }];
    _reappendSteerIndicator();
    const second = _showSteerIndicator('Steer 2', {sessionId:'sess-1'});
    S.messages.push({ role:'user', content:'Steer 2', display_kind:'steer', session_id:'sess-1', steer_id:second.id });
    window._steerDrainPromotedIds.add(`sess-1:${second.id}`);
    _renderPendingSteerArea();
    _result = { before: window._steerBadgeState, timers: _timers.length };
    _fireTimers();
    _result.after = window._steerBadgeState;
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == {"before": "processing", "timers": 0, "after": "processing"}, m["result"]


def test_delete_last_pending_clears_delivered_badge():
    ops = """
    _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerBadgeState = 'delivered';
    _removePendingSteerById(window._steerPending[0].id, 'sess-1');
    _result = { state: window._steerBadgeState, pending: window._steerPending.length };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == {"state": None, "pending": 0}, m["result"]


def test_unmatched_drain_flag_is_pruned_when_pending_entry_is_gone():
    """A deleted or reloaded pending entry must not leave a reusable flag."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _removePendingSteerById(entry.id, 'sess-1');
    _steerPendingList();
    _result = {
      pending: window._steerPending.length,
      flags: Array.from(window._steerDrainPromotedIds)
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["pending"] == 0, m["result"]
    assert m["result"]["flags"] == [], m["result"]


def test_unmatched_drain_id_flag_is_pruned_without_reusing_another_attempt():
    """Composite ID flags are pruned when their pending entry is gone."""
    ops = """
    window._steerPending = [
      {id:'steer-2', text:'keep', sessionId:'sess-1', permanent:false}
    ];
    window._steerDrainPromotedIds = new Set(['sess-1:steer-1', 'sess-1:steer-2']);
    _steerPendingList();
    _result = { flags: Array.from(window._steerDrainPromotedIds) };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["flags"] == ["sess-1:steer-2"], m["result"]


def test_remove_steer_indicator_scoped_to_session():
    """A failure in chat B must not remove chat A's pending steer when the
    labels are identical (file-only 'Attached files: notes.txt')."""
    ops = """
    window._steerPending.push({ id:'steer-a', text: 'Attached files: notes.txt', sessionId: 'chat-a', permanent: false });
    window._steerPending.push({ id:'steer-b', text: 'Attached files: notes.txt', sessionId: 'chat-b', permanent: false });
    _removeSteerIndicator('chat-b', 'steer-b');
    _result = window._steerPending.map(s => s.sessionId);
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == ["chat-a"], (
        "removal must be scoped to the owning session, not label-only"
    )


def test_recovery_bar_respects_manual_scroll():
    """The steer failure recovery bar must not re-pin a reader who
    scrolled up (_messageUserUnpinned) — only a genuine return to
    the tail clears it."""
    cmds = (REPO / "static" / "commands.js").read_text(encoding="utf-8")
    recovery = function_body(cmds, "_showSteerRecovery")
    assert "appendScrollContent(inner,el,{follow:true,owner})" in recovery, (
        "recovery content must use the Glide content API with its captured owner"
    )
    ui = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    api = function_body(ui, "appendScrollContent")
    assert "_scrollPinned" in api and "_messageUserUnpinned" in api, (
        "the content API must respect current pin and manual-scroll state"
    )


def test_drain_is_not_a_promotion_boundary():
    """Draining only inspects/removes one buffered steer; activation emits separately."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "streaming.py").read_text(encoding="utf-8")
    drain = src[src.index("def _webui_drain_with_emit"):src.index("agent._drain_pending_steer = _webui_drain_with_emit")]
    assert "return _orig_steer_drain()" in drain
    assert "_queue.pop(0)" not in drain
    activation = src[src.index("def _webui_steer_activated"):src.index("agent._webui_steer_activated = _webui_steer_activated")]
    assert "_emit(_steer_text, phase='drain', steer_id=_steer_id, session_id=activation_session_id)" in activation
    assert "phase='acceptance'" not in activation


def test_show_steer_indicator_uses_passed_identity():
    """A leftover restored from an off-screen chat must land in the
    originating session/stream, not the visible one — the entry must
    use opts.sessionId/opts.streamId when passed."""
    import pathlib
    cmds = (pathlib.Path(__file__).resolve().parent.parent / "static" / "commands.js").read_text(encoding="utf-8")
    show = cmds[cmds.index("function _showSteerIndicator"):cmds.index("function _markSteerDelivered")]
    assert "const sid=opts.sessionId;" in show, "entry must use only the passed sessionId"
    assert "if(!sid) return null;" in show, "missing owner must be rejected"
    assert "streamId:opts.streamId||_currentStreamId()" in show, "entry must use the passed streamId"
    msgs = (pathlib.Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    leftover = msgs[msgs.index("source.addEventListener('pending_steer_leftover'"):msgs.index("source.addEventListener('steer_delivered'")]
    assert "fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true" in leftover, "leftover handler must pass the payload identity"


def test_acceptance_steer_uses_originating_identity():
    """An acceptance event for chat A must not create an entry in visible chat B."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    start = msgs.index("if(_phase==='acceptance'){")
    end = msgs.index("// phase==='drain'", start)
    acceptance = msgs[start:end]
    ops = f"""
    S.session.session_id='B';
    function runAcceptance(){{
      const d={{phase:'acceptance',steer_id:'steer-a'}};
      const txt='Steer A';
      const sid='A';
      const streamId='stream-A';
      const _phase=d.phase||'drain';
      const _steerId=d.steer_id?String(d.steer_id):null;
      {acceptance}
    }}
    runAcceptance();
    _result=window._steerPending[0];
    """
    m = _run_node(_steer_harness(ops))
    entry = m["result"]
    assert entry["sessionId"] == "A", entry
    assert entry["streamId"] == "stream-A", entry
    assert entry["delivered"] is True, entry


def test_done_snapshot_captured_before_inline_box_removal():
    """The done handler must capture _doneLiveScrollSnapshot BEFORE removing
    .steer-inline-box rows — removing a box above an unpinned reader's
    view shifts the output first, so a later snapshot preserves the
    already-shifted view."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    done = src[src.index("source.addEventListener('done'"):src.index("source.addEventListener('done'")+12000]
    cap_idx = done.index("const _doneLiveScrollSnapshot")
    rm_idx = done.index("_removeSteerInlineBoxesForStream(_doneStreamId)")
    assert cap_idx < rm_idx, "snapshot must be captured before inline-box removal"
    assert done.count("const _doneLiveScrollSnapshot") == 1, "single capture, retained through the settled render"


def test_inline_boxes_carry_cleanup_class():
    """Inline steer boxes must carry .steer-inline-box so the settle
    cleanup (document.querySelectorAll('.steer-inline-box')) removes
    them before the settled rebuild — otherwise they duplicate the
    saved row in the finalized turn."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    assert src.count("_box.className='msg-row steer-inline-box'") == 2, "both creation sites must carry the cleanup class"
    assert "_box.className='msg-row';" not in src, "bare msg-row boxes would escape cleanup"


def test_stop_heartbeat_uses_closure_identity():
    """Terminal cleanup must use the closure's own activeSid/streamId, never
    the global S.session / S.activeStreamId — when one stream ends while
    another chat is visibly streaming, global reads clear the wrong chat."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "static" / "messages.js").read_text(encoding="utf-8")
    stop = src[src.index("const _stopProcessingPromptHeartbeat"):src.index("const _appendProcessingPromptLine")]
    assert "streamId===streamId" in stop, "inline-box cleanup must use the closure streamId"
    assert "delete window._processingSteerBufferBySid[activeSid]" in stop, "buffer cleanup must use the closure activeSid"
    assert "S.activeStreamId)||null" not in stop, "global activeStreamId must not be read here"
    assert "S.session.session_id)||null" not in stop, "global session must not be read here"


def test_processing_log_retention_cap():
    """The heartbeat endpoint must cap the accumulated log at 200 lines —
    otherwise every settle grows it forever and Session.to_dict() ships
    the whole history on every load."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "routes.py").read_text(encoding="utf-8")
    block = src[src.index('if parsed.path == "/api/session/heartbeat"'):src.index('if parsed.path == "/api/session/branch"')]
    assert "s.processing_log = log[-200:]" in block, "accumulated log must be capped at 200"


def test_legacy_text_tombstone_cleanup_is_removed():
    """Post-import acceptance must not consult normalized-text tombstones."""
    src = (REPO / "api" / "streaming.py").read_text(encoding="utf-8")
    assert "def _clear_steer_tombstone" not in src
    assert "def _steer_deleted_identity" not in src
    deliver = src[src.index("def _deliver_steer_with_tombstone"):src.index("def _handle_chat_steer")]
    assert "_clear_steer_tombstone" not in deliver
    assert "_steer_deleted_identity" not in deliver


def test_fresh_steer_ids_do_not_require_legacy_counter():
    ops = """
    const first = _showSteerIndicator('first', {sessionId:'sess-1'});
    const second = _showSteerIndicator('second', {sessionId:'sess-1'});
    _result = {ids:[first.id, second.id], counter:window._steerSeqBySid || null};
    """
    m = _run_node(_steer_harness(ops))
    ids = m["result"]["ids"]
    assert len(set(ids)) == 2, m
    assert all(not str(value).isdigit() for value in ids), m
    assert m["result"]["counter"] is None, m


def test_fresh_steer_ids_are_unique_across_tabs():
    production = "\n".join(
        function_body(CMDS_JS, name)
        for name in ("_steerCompositeKey", "_newSteerId", "_seedSteerTombstonesFromSession", "_steerPendingList", "_showSteerIndicator")
    )
    script = r"""
const vm = require('vm');
const production = PRODUCTION;
let uuidCounter = 0;
const randomUUID = () => `uuid-${++uuidCounter}`;
function makeTab() {
  const context = {
    console,
    crypto: {randomUUID},
    window: {_steerPending: []},
    S: {
      session: {
        session_id: 'sess',
        steer_ids: [{steer_id: 4}],
        deleted_steers: []
      },
      activeStreamId: 'stream'
    },
    _steerDeletedTombstones: new Map(),
    _stripSteerOobWrapper: text => String(text || ''),
    _steerSegCount: () => 0,
    _setupSteerResponseWatch: () => {},
    _renderPendingSteerArea: () => {},
    _currentSessionId: () => 'sess',
    _currentStreamId: () => 'stream',
    _purgeSteerTombstones: () => {}
  };
  vm.createContext(context);
  vm.runInContext(production, context);
  vm.runInContext('_seedSteerTombstonesFromSession();', context);
  return context;
}
const tabA = makeTab();
const tabB = makeTab();
vm.runInContext("_showSteerIndicator('tab A', {freshSend:true,sessionId:'sess'});", tabA);
vm.runInContext("_showSteerIndicator('tab B', {freshSend:true,sessionId:'sess'});", tabB);
console.log(JSON.stringify({
  a: vm.runInContext('window._steerPending[0].id', tabA),
  b: vm.runInContext('window._steerPending[0].id', tabB)
}));
""".replace("PRODUCTION", json.dumps(production))
    result = _run_node(script)
    assert result["a"] != result["b"], result


def test_loadsession_seeds_composite_tombstones():
    """Session load seeds only session:steer_id tombstones before rendering."""
    cmds = CMDS_JS
    seed = cmds[cmds.index("function _seedSteerTombstonesFromSession"):cmds.index("window._seedSteerTombstonesFromSession")]
    assert "k.startsWith(sid+':')" in seed
    assert "_steerDeletedTombstones.set(k,Infinity)" in seed
    assert "window._steerSeqBySid" not in seed
    sessions = (REPO / "static" / "sessions.js").read_text(encoding="utf-8")
    load = sessions[sessions.index("async function loadSession"):]
    assert "_seedSteerTombstonesFromSession" in load
    seed_pos = load.index("_seedSteerTombstonesFromSession")
    render_pos = load.index("renderMessages(", seed_pos)
    assert seed_pos < render_pos
    filt = cmds[cmds.index("window._applySteerDeleteFilter"):cmds.index("window._applySteerDeleteFilter")+1200]
    assert "_steerCompositeKey" in filt


def test_steer_lookups_use_composite_key():
    """All pending-entry lookups must use sessionId + steerId/text — IDs
    restart per session, so id-alone or text-alone lookups can hit
    another session's steer."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "static" / "commands.js").read_text(encoding="utf-8")
    show = src[src.index("function _showSteerIndicator"):src.index("function _markSteerDelivered")]
    assert "_steerCompositeKey(s.sessionId,s.id)===targetKey" in show, "dedupe must use the composite key"
    mark = src[src.index("function _markSteerDelivered"):src.index("function _removeSteerFromStreamMessages")]
    assert "_steerCompositeKey(s.sessionId,s.id)===key" in mark, "mark-delivered must use the composite key"
    rm = src[src.index("function _removePendingSteerById"):src.index("function _removePendingSteerById")+500]
    assert "_steerCompositeKey(s.sessionId,s.id)===key" in rm, "remove-by-id must use the composite key"


def test_ispending_extracts_text_parts():
    """A steer saved as text parts must extract part text, not '[object
    Object]' — otherwise the pending check misses it and the steer shows
    in stream, inline box, and composer at once."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "static" / "ui.js").read_text(encoding="utf-8")
    block = src[src.index("if(typeof window._steerPendingList==='function')"):src.index("if(typeof window._steerPendingList==='function')")+700]
    assert "Array.isArray(_rawC)" in block, "contentText must extract text parts"
    assert "p&&p.text" in block, "part text must be extracted"
    assert "String(m.display_content||m.content||'')" not in block, "bare String() must not be used"


def test_pending_steer_render_creates_row_before_style_access():
    """Normal renders have no recycled row; pending steer hiding must not dereference null."""
    src = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    block = src[src.index("if(isPending){"):src.index("if(isPending){") + 1800]
    create = block.index("if(!row){")
    style = block.index("row.style.display='none'")
    assert create < style
    assert "row=document.createElement('div')" in block


def test_steer_identity_requires_session_and_steer_id():
    production = function_body(CMDS_JS, "_steerCompositeKey")
    script = production + r"""
console.log(JSON.stringify({
  composite:_steerCompositeKey('sess-1','steer-1'),
  otherSession:_steerCompositeKey('sess-2','steer-1'),
  missingSession:_steerCompositeKey(null,'steer-1'),
  missingId:_steerCompositeKey('sess-1',null)
}));
"""
    m = _run_node(script)
    assert m["composite"] == "sess-1:steer-1", m
    assert m["otherSession"] == "sess-2:steer-1", m
    assert m["missingSession"] is None, m
    assert m["missingId"] is None, m


def test_loadSession_resets_explicit_detach():
    """loadSession resets scroll state for a fresh chat — including
    _messageExplicitDetach, or the new chat inherits the 20px
    re-pin threshold from a detach in the previous chat."""
    import pathlib
    sessions = (pathlib.Path(__file__).resolve().parent.parent / "static" / "sessions.js").read_text(encoding="utf-8")
    reset = sessions[sessions.index("Reset scroll state for fresh session"):sessions.index("Reset scroll state for fresh session")+700]
    assert "_messageExplicitDetach = false" in reset, (
        "session switch must reset the shared explicit-detach flag"
    )


def test_promoted_entries_removed_from_pending_list():
    """Promoted (permanent) steer entries must be removed from
    window._steerPending — otherwise they pile up across turns/sessions
    and _setupSteerResponseWatch fires on every segment."""
    cmds = (REPO / "static" / "commands.js").read_text(encoding="utf-8")
    assert "window._steerPending=pending.filter(s=>!s.permanent)" in cmds, (
        "promotion must drop permanent entries from the pending list"
    )
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    assert "window._steerPending=_steerPendingList().filter(s=>!s.permanent)" in msgs, (
        "settle marking must also drop permanent entries"
    )


def test_inflight_flag_reset_on_early_returns():
    """_inflightSubmittedText must reset on every early return after it
    is set — a stale value swallows a later identical send."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    assert msgs.count("_inflightSubmittedText=null") >= 3, (
        "reset must cover the happy path plus the upload-error and empty-text exits"
    )
    assert msgs.count("if(_inflightSubmittedText===_submittedDraftTextForClear)") >= 3, (
        "reset must only clear the flag when it still holds this invocation's value"
    )


def test_leftover_restore_respects_tombstone():
    """Stop must not resurrect a deleted steer: the leftover handler
    restores via _showSteerIndicator with the tombstone guard
    (fromAcceptance), not as a fresh send that clears the tombstone."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    leftover = msgs[msgs.index("source.addEventListener('pending_steer_leftover'"):msgs.index("source.addEventListener('steer_delivered'")]
    assert "fromAcceptance:true,sessionId:sid,streamId:streamId,leftover:true" in leftover, (
        "leftover restore must keep the tombstone check"
    )


def test_drain_respects_deleted_steer_tombstone():
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    start = msgs.index("source.addEventListener('steer_delivered'")
    end = msgs.index("source.addEventListener('compressing'", start)
    drain = msgs[start:end]
    assert "_steerIsDeleted(sid,_steerId)" in drain, "drain must honor deletion before appending"
    assert drain.index("_steerIsDeleted(sid,_steerId)") < drain.index("S.messages.push")

    production = "\n".join(
        function_body(CMDS_JS, name) for name in ("_steerCompositeKey", "_steerIsDeleted")
    )
    script = r"""
const _steerDeletedTombstones = new Map([['sess-1:steer-1', 1]]);
""" + production + r"""
console.log(JSON.stringify({
  deleted: _steerIsDeleted('sess-1', 'steer-1'),
  otherSession: _steerIsDeleted('sess-2', 'steer-1')
}));
"""
    m = _run_node(script)
    assert m["deleted"] is True, m
    assert m["otherSession"] is False, m


def test_heartbeat_timer_stopped_on_all_exits():
    """The 1s Processing Prompt tick must end on every exit — cancel,
    stream_end, and dispose (non-reconnect), not just done/error."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    assert msgs.count("_stopProcessingPromptHeartbeat()") >= 5, (
        "stop must be called from done, error, cancel, stream_end, and dispose"
    )
    tick = msgs[msgs.index("const _processingPromptTick"):msgs.index("const _processingPromptTick")+200]
    assert "_terminalStateReached||_streamFinalized" in tick, (
        "tick must self-stop once terminal state is reached"
    )


def test_inline_box_lookup_uses_composite_key():
    """Saved rows and inline boxes share sessionId:steerId, not stream/text keys."""
    ui = (REPO / "static" / "ui.js").read_text(encoding="utf-8")
    assert "const _key=_steerCompositeKey(m.session_id" in ui
    assert "const _key=_streamId+'|'" not in ui
    cmds = CMDS_JS
    assert "const key=_steerCompositeKey(s.sessionId,s.id)" in cmds


def test_buffers_scoped_by_session_and_stream():
    """Heartbeat/buffer/inline-box stores must be keyed by session or
    stream — a chat must never show another chat's updates."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    assert "_postedHeartbeatLogBySid" in msgs, "posted heartbeat log must be keyed by session"
    assert "_processingPromptBufferBySid" in msgs, "prompt buffer must be keyed by session"
    assert "_processingSteerBufferBySid" in msgs, "steer buffer must be keyed by session"
    assert "window._processingPromptBuffer=" not in msgs and "window._processingSteerBuffer=" not in msgs, (
        "page-wide buffers must not exist"
    )
    assert "const _key=_steerCompositeKey(sid,_steerId)" in msgs, (
        "inline-box keys must include the complete steer identity"
    )


def test_posting_never_overrides_manual_scroll():
    """A manual scroll during the paint yield must not be overridden:
    the provisional append and the post-yield re-pin both check the
    CURRENT pin state (not a pre-yield snapshot)."""
    msgs = (REPO / "static" / "messages.js").read_text(encoding="utf-8")
    # Provisional append: gated on the current pin flags.
    prov = msgs[msgs.index("function _appendProvisionalUserRow"):msgs.index("function _yieldToPaint")]
    assert "_scrollPinned" in prov and "_messageUserUnpinned" in prov, (
        "provisional append must gate the bottom-scroll on the current pin state"
    )
    # Post-yield re-pin: re-checks the pin after the yield.
    assert "_stillPinned" in msgs, "post-yield re-pin must re-check the pin state"
    assert "_wasPinnedBeforePush" not in msgs, "stale pre-yield pin must not be used"


def test_steer_is_rendered_matches_composite_identity_not_text():
    ops = """
    S.messages = [{ role: 'user', content: 'different display text', session_id:'sess-1', steer_id:'steer-1' }];
    _result = _steerIsRendered({ sessionId:'sess-1', id:'steer-1' });
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] is True


def test_steer_is_rendered_rejects_bare_or_missing_identity():
    ops = """
    S.messages = [
      { role:'user', content:'Steer 1', session_id:'sess-2', steer_id:'steer-1' },
      { role:'user', content:[{text:'Steer 1'}] }
    ];
    _result = {
      otherSession:_steerIsRendered({sessionId:'sess-1',id:'steer-1'}),
      missingRowId:_steerIsRendered({sessionId:'sess-1',id:'steer-2'})
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == {"otherSession":False, "missingRowId":False}, m


# --- status badge lifecycle (Joe's relocation directive) --------------------

def test_steer_processing_badge_renders_above_rows():
    """Joe's steer bug #1: the 'Steer processing' badge renders above the pending
    rows ONLY when the agent is actively committing a steer (its row has landed in
    the stream). A steer merely parked in the composer shows no badge."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    // The steer's row landing in the stream = the agent is actively working it.
    S.messages = [{ role:'user', content:'Steer 1 topic', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _renderPendingSteerArea();
    const area = document.getElementById('steerPendingArea');
    _result = area.children.map(c => ({cls: c.className, text: c.textContent}));
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["result"]) >= 1, "the pending area rendered something"
    assert m["result"][0]["cls"].startswith("steer-status-badge"), (
        "the status badge must render above the pending rows"
    )
    assert m["result"][0]["text"] == "Steer processing"


def test_parked_steer_shows_no_processing_badge():
    """Joe's steer bug #1: a steer parked in the composer while the agent is busy
    with the original prompt shows plain and visible — NO processing badge. The
    user can see it sitting there, so a badge on it is redundant."""
    ops = """
    _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _renderPendingSteerArea();
    const area = document.getElementById('steerPendingArea');
    _result = {
      badgeState: window._steerBadgeState || null,
      children: area ? area.children.map(c => ({cls: c.className, text: c.textContent})) : null
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["badgeState"] is None, (
        "a parked steer must NOT light the processing badge"
    )
    assert all(not c["cls"].startswith("steer-status-badge") for c in m["result"]["children"]), (
        "no status badge renders for a merely-parked steer"
    )
    assert any("steer-pending-row" in c["cls"] for c in m["result"]["children"]), (
        "the parked steer still renders as a visible pending row"
    )


def test_steer_promotion_sets_delivered_badge():
    """Once a steer is promoted into the stream, the badge state becomes
    'delivered' and the relocated badge replaces 'Steer processing'."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerBadgeState='processing';
    S.messages = [{ role:'user', content:'Steer 1 delivered', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _reappendSteerIndicator();
    const area = document.getElementById('steerPendingArea');
    _result = {
      badgeState: window._steerBadgeState,
      children: area ? area.children.map(c => ({cls: c.className, text: c.textContent})) : null
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["badgeState"] == "delivered", (
        "promotion must flip the badge state to 'delivered'"
    )
    assert any(c["text"] == "Steer delivered" for c in m["result"]["children"]), (
        "the relocated 'Steer delivered' badge must render in the pending area"
    )


def test_handled_steers_removed_from_pending_list():
    """Joe: 'What ever number got handled should be removed from the Pending
    Steer list.' Only the steers that reached the stream (promoted) leave the
    pending list; unhandled ones stay."""
    ops = """
    const first = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _showSteerIndicator('Steer 2', {sessionId:'sess-1'});
    S.messages = [{ role:'user', content:'Steer 1 delivered', display_kind:'steer', session_id:'sess-1', steer_id:first.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${first.id}`]);
    _reappendSteerIndicator();
    _result = window._steerPending.filter(s => !s.permanent).map(s => s.text);
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == ["Steer 2"], (
        "only the handled (promoted) steer leaves the pending list"
    )


def test_settled_saved_row_promotes_without_drain_flag():
    """done + a saved steer row is sufficient when the Gateway emitted no drain event."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    S.messages = [{ role:'user', content:'Steer 1', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    _reappendSteerIndicator({ settled: true });
    _result = window._steerPending.filter(s => !s.permanent).map(s => s.text);
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == [], m


def test_settled_normal_user_row_does_not_promote_pending_steer():
    ops = """
    _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    S.messages = [{ role: 'user', content: 'Steer 1' }];
    _reappendSteerIndicator({ settled: true });
    _result = window._steerPending.filter(s => !s.permanent).map(s => s.text);
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == ["Steer 1"], m


def test_settled_saved_row_does_not_promote_an_explicit_leftover():
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    _steerPendingList()[0].leftover = true;
    S.messages = [{ role:'user', content:'Steer 1', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    _reappendSteerIndicator({ settled: true });
    _result = window._steerPending.filter(s => !s.permanent).map(s => s.text);
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] == ["Steer 1"], m


# --- relocation wiring: the top-right toast is GONE, the badge is wired ------

_TRYSTER_FUNCS = [
    "_steerOwnerIsCurrent",
    "_steerSetComposerStatusForOwner",
    "_steerRestoreText",
    "_steerFallbackIsDeadRun",
    "_steerFailureMessageKey",
    "_steerIndicatorText",
    "_steerDraftRevision",
    "_steerUncertainDrop",
    "_steerTextWithPendingFiles",
    "_steerFilesSignature",
    "_steerUploadedAttachmentPaths",
    "_trySteer",
]
def _trysteer_harness(ops_js: str) -> str:
    """Harness that runs the REAL _trySteer through acceptance, with the
    relocated-badge globals declared (window, the sid maps, the upload cache)."""
    fns = "\n".join(
        function_body(CMDS_JS, name) for name in _FUNCS + _TRYSTER_FUNCS
    )
    return f"""
    const window = {{ _steerPending: [] }};
    const S = {{ session: {{ session_id: 'sess-1' }}, messages: [], activeStreamId: null, pendingFiles: [] }};
    const _steerDeletedTombstones = new Map();
    let _steerUploadCache = null;
    const _steerUncertainBySid = new Map();
    const _steerAcceptedBySid = new Map();
    const _els = {{}};
    const toasts = [];
    const _timers = [];
    function setTimeout(fn, ms){{ _timers.push({{fn, ms}}); return _timers.length; }}
    function clearTimeout(h){{ if(h >= 1 && h <= _timers.length) _timers.splice(h - 1, 1); }}
    function _fireTimers(){{ while(_timers.length){{ const t = _timers.shift(); try{{ t.fn(); }} catch(_e){{}} }} }}
    function _mkEl(tag){{
      const el = {{
        tag, id:'', className:'', textContent:'', dataset:{{}}, style:{{}},
        firstChild:null, children:[], _html:'',
        appendChild(c){{ this.children.push(c); if(!this.firstChild) this.firstChild=c; return c; }},
        insertBefore(c,ref){{ this.children.unshift(c); this.firstChild=c; return c; }},
        remove(){{ this._removed=true; if(_els[this.id]===this) delete _els[this.id]; }},
        addEventListener(){{}}, setAttribute(){{}}, focus(){{}},
        querySelector(){{return null;}}, querySelectorAll(){{return [];}}
      }};
      Object.defineProperty(el, 'innerHTML', {{
        get(){{ return this._html; }},
        set(v){{ this._html=v; if(v==='') this.children.length=0; }}
      }});
      return el;
    }}
    const document = {{
      getElementById(id){{ if(!_els[id]){{ _els[id]=_mkEl('div'); _els[id].id=id; }} return _els[id]; }},
      createElement(tag){{ return _mkEl(tag); }},
      addEventListener(){{}}
    }};
    function fetch(){{ return Promise.resolve({{ ok:true, json:()=>Promise.resolve({{deleted_steers:[]}}) }}); }}
    function requestAnimationFrame(fn){{ fn(); }}
    function t(k){{ return k; }}
    function $(id){{ return {{value:'', classList:{{add(){{}}, remove(){{}}}}, style:{{}}}}; }}
    function showToast(msg){{ toasts.push(msg); }}
    function _showSteerRecovery(){{}}
    function renderTray(){{}}
    function autoResize(){{}}
    function renderMessages(){{}}
    function _clearComposerDraft(){{}}
    function queueSessionMessage(){{}}
    function updateQueueBadge(){{}}
    function _chatPayloadModelState(){{ return {{model:'m', model_provider:'p'}}; }}
    async function api(url, opts){{ return {{accepted:true}}; }}
    async function uploadPendingFiles(){{ return []; }}
    function _stripSteerOobWrapper(t){{ return t; }}
    // Mirrors production: reads the CURRENT session off S so a chat switch in the
    // ops actually changes what _renderPendingSteerArea renders.
    function _currentSessionId(){{ return (typeof S!=='undefined'&&S&&S.session)?S.session.session_id:null; }}
    function _currentStreamId(){{ return null; }}
    function _steerSegCount(){{ return 0; }}
    function _setupSteerResponseWatch(){{}}
    function _removeSteerFromStreamMessages(k){{}}
    function _applySteerDeleteFilter(){{ return false; }}
    {fns}
    let _result = null;
    // The acceptance ops await _trySteer at the top level. Node 20 (the CI
    // node) rejects top-level await in a CommonJS `node -e` script, so wrap the
    // ops in an async IIFE — an async function body makes the await valid on
    // every node version (greptile P1 #4995485852).
    (async () => {{
      {ops_js}
      console.log(JSON.stringify({{
        pending: window._steerPending.map(s => ({{
          id: s.id, text: s.text, permanent: s.permanent,
          delivered: s.delivered || false, sessionId: s.sessionId
        }})),
        result: _result
      }}));
    }})();
    """


def test_trySteer_acceptance_shows_steer_no_processing_badge():
    """Joe's steer bug #1, end to end through the REAL _trySteer: on acceptance the
    steer shows up visibly in the pending box with NO processing badge (the user can
    see it sitting there). The badge only appears later, when the agent starts
    actively committing it. The old top-right 'delivered' toast is gone."""
    ops = """
    const attempt = _showSteerIndicator('hint', {freshSend:true,sessionId:'sess-1'});
    const delivered = await _trySteer('hint', false, attempt.id);
    const area = document.getElementById('steerPendingArea');
    _result = {
      delivered: delivered,
      badgeState: window._steerBadgeState || null,
      toasts: toasts,
      areaChildren: area ? area.children.map(c => ({cls: c.className, text: c.textContent})) : null
    };
    """
    m = _run_node(_trysteer_harness(ops))
    r = m["result"]
    assert r["delivered"] is True, "the harness must reach the accepted branch"
    assert r["badgeState"] is None, (
        "Joe's steer bug #1: acceptance shows the steer visibly in the pending box "
        "with NO processing badge — the badge only appears when the agent starts "
        "actively committing it"
    )
    assert r["toasts"] == [], (
        "no top-right toast may fire on a successful steer delivery"
    )
    assert r["areaChildren"], "the pending area must render the steer after acceptance"
    assert "steer-pending-row" in r["areaChildren"][0]["cls"], (
        "the steer renders as a visible pending row (not a status badge)"
    )
    assert not any(c["cls"].startswith("steer-status-badge") for c in r["areaChildren"]), (
        "no processing badge renders on a merely-accepted steer"
    )


def test_trySteer_rejection_removes_optimistic_pending_entry():
    """A rejected delivery must not leave the optimistic steer pending forever."""
    ops = """
    const attempt = _showSteerIndicator('hint', {freshSend:true,sessionId:'sess-1'});
    api = async () => ({accepted:false, fallback:'no_cached_agent'});
    globalThis._showSteerRecovery = function() {};
    const delivered = await _trySteer('hint', false, attempt.id);
    _result = { delivered, pendingCount: window._steerPending.length };
    """
    m = _run_node(_trysteer_harness(ops))
    assert m["result"]["delivered"] is False, "the harness must reach the rejected branch"
    assert m["result"]["pendingCount"] == 0, (
        "a non-uncertain rejection must remove the optimistic pending row"
    )


def test_late_rejection_keeps_original_pending_when_newer_draft_wins():
    ops = """
    const inp = {value:'hint'};
    $ = () => inp;
    let draftRev = 0;
    globalThis._composerDraftRevision = () => draftRev;
    S.activeStreamId = 'run';
    S.session.active_stream_id = 'run';
    S.busy = true;
    const attempt = _showSteerIndicator('hint', {freshSend:true,sessionId:'sess-1'});
    const recoveries = [];
    _showSteerRecovery = (...args) => recoveries.push(args);
    api = async () => {
      draftRev += 1;
      inp.value = 'newer draft';
      return {accepted:false, fallback:'not_running', stream_id:'run'};
    };
    const delivered = await _trySteer('hint', false, attempt.id);
    _result = {
      delivered,
      pending: window._steerPending.map(s => ({text:s.text,leftover:!!s.leftover,permanent:!!s.permanent})),
      composer: inp.value,
      toasts,
      recoveries
    };
    """
    m = _run_node(_trysteer_harness(ops))
    result = m["result"]
    assert result["delivered"] is False
    assert result["composer"] == "newer draft"
    assert result["pending"] == [{"text":"hint", "leftover":True, "permanent":False}], result
    assert result["toasts"] == []
    assert result["recoveries"] == []


def test_late_rejection_does_not_recreate_dismissed_steer():
    ops = """
    const inp = {value:'hint'};
    $ = () => inp;
    let draftRev = 0;
    globalThis._composerDraftRevision = () => draftRev;
    S.activeStreamId = 'run';
    S.session.active_stream_id = 'run';
    S.busy = true;
    const attempt = _showSteerIndicator('hint', {freshSend:true,sessionId:'sess-1'});
    const recoveries = [];
    _showSteerRecovery = (...args) => recoveries.push(args);
    api = async (url) => {
      if (url === '/api/session/delete-steer') return {deleted_steers:[]};
      _removePendingSteerById(attempt.id, 'sess-1');
      inp.value = 'newer draft';
      draftRev += 1;
      return {accepted:false, fallback:'not_running', stream_id:'run'};
    };
    const delivered = await _trySteer('hint', false, attempt.id);
    _result = {
      delivered,
      pending: window._steerPending.map(s => s.text),
      composer: inp.value,
      tombstones: Array.from(_steerDeletedTombstones.keys()),
      toasts,
      recoveries
    };
    """
    m = _run_node(_trysteer_harness(ops))
    result = m["result"]
    assert result["delivered"] is False
    assert result["pending"] == [], result
    assert result["composer"] == "newer draft"
    assert any(key.startswith("sess-1:") for key in result["tombstones"]), result
    assert result["toasts"] == []
    assert result["recoveries"] == []


def test_deleting_last_steers_clears_stale_processing_badge():
    """Joe (2026-12-21): the 'Steer processing' badge is only meaningful while
    steers are actually pending. Deleting the last pending steer must clear the
    stale badge so it doesn't linger over an empty composer. ('delivered' is
    left alone — it is the transient post-promotion badge with its own timer.)"""
    ops = """
    _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerBadgeState='processing';
    _renderPendingSteerArea();
    const id1 = window._steerPending[0].id;
    _removePendingSteerById(id1, 'sess-1');
    _result = {
      badgeState: window._steerBadgeState || null,
      pendingCount: window._steerPending.length
    };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["pendingCount"] == 0, "the deleted steer must leave the pending list"
    assert m["result"]["badgeState"] is None, (
        "the stale 'processing' badge must clear when the last pending steer is deleted"
    )


def test_promo_rerender_preserves_scroll():
    """The promoted-steer stream rebuild lands mid-stream: it must render with
    preserveScroll so the reader's position is kept and the transcript re-grows
    without an up/down vibration (Joe, 2026-12-21). Without it the snapshot is
    only captured for pinned/manually-unpinned readers and the rebuild snaps
    to the bottom."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    window._steerBadgeState='processing';
    S.messages = [{ role:'user', content:'Steer 1 delivered', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    let promoOpts = 'unset';
    renderMessages = function(opts){ promoOpts = opts || null; };
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _reappendSteerIndicator();
    _result = { preserveScroll: !!(promoOpts && promoOpts.preserveScroll === true) };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["preserveScroll"] is True, (
        "the promo re-render must call renderMessages({preserveScroll:true})"
    )


# --- cross-chat session guard (render filter, end to end) --------------------

def test_other_session_steers_do_not_render_in_current_composer():
    """P1 fix #4980771701 end to end: a steer owned by chat A must NOT appear in
    chat B's composer after switching sessions. The harness reads the current
    session off S (mirroring production _currentSessionId), so the switch is real.
    """
    ops = """
    _showSteerIndicator('Chat A steer', {sessionId:'sess-1'});
    S.session.session_id='sess-2';
    _renderPendingSteerArea();
    const awayArea = document.getElementById('steerPendingArea');
    // Snapshot BEFORE switching back — the mock element is a live reference and
    // the switch-back render repopulates it.
    const awayRowCount = awayArea ? awayArea.children.filter(c => c.className.indexOf('steer-pending-row') === 0).length : -1;
    S.session.session_id='sess-1';
    _renderPendingSteerArea();
    const backArea = document.getElementById('steerPendingArea');
    const backRowCount = backArea ? backArea.children.filter(c => c.className.indexOf('steer-pending-row') === 0).length : -1;
    _result = { awayRowCount: awayRowCount, backRowCount: backRowCount };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["awayRowCount"] == 0, (
        f"chat B's composer must not show chat A's steer, got {m['result']['awayRowCount']} rows"
    )
    assert m["result"]["backRowCount"] == 1, (
        "switching back to the owning session must render the pending steer"
    )


def test_reappend_does_not_promote_other_session_steer_with_matching_row():
    """A visible matching row in chat B must not promote chat A's pending steer."""
    ops = """
    const entry = _showSteerIndicator('Chat A steer', {sessionId:'sess-1'});
    S.session.session_id='sess-2';
    S.messages = [{ role:'user', content:'Chat A steer delivered', session_id:'sess-2', steer_id:entry.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`, `sess-2:${entry.id}`]);
    _reappendSteerIndicator();
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 1, m
    assert m["pending"][0]["sessionId"] == "sess-1", m
    assert m["pending"][0]["permanent"] is False, m


def test_acceptance_without_composite_identity_is_ignored():
    """An acceptance without both sessionId and steerId cannot claim a pending row."""
    ops = """
    const entry = _showSteerIndicator('Steer 1', {fromAcceptance:true, sessionId:'sess-1'});
    _result = {entry, pending:window._steerPending.length};
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["entry"] is None, m
    assert m["result"]["pending"] == 0, m


# --- delivered-badge clear timer lifecycle ------------------------------------

def test_delivered_badge_timer_clears_after_beat():
    """The 'Steer delivered' badge is transient: promotion arms a 2500ms timer
    that clears the badge state and re-renders. Firing the recorded timer must
    clear it (the harness stubs setTimeout so the beat is deterministic).
    """
    ops = """
    const entry = _showSteerIndicator('Steer 1', {sessionId:'sess-1'});
    S.messages = [{ role:'user', content:'Steer 1 delivered', display_kind:'steer', session_id:'sess-1', steer_id:entry.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${entry.id}`]);
    _reappendSteerIndicator();
    const before = window._steerBadgeState;
    _fireTimers();
    _result = { before: before, after: window._steerBadgeState || null };
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"]["before"] == "delivered", "promotion must set the badge to 'delivered'"
    assert m["result"]["after"] is None, (
        "the delivered-badge timer must clear the badge after its beat"
    )


def test_delivered_timer_does_not_wipe_a_newer_processing_badge():
    """Race: steer A promotes (badge='delivered', clear-timer armed); before the
    timer fires, steer B is accepted AND starts being committed (its row lands in
    the stream, badge='processing'). The stale timer must NOT null the state — B is
    actively being processed and its badge must survive."""
    ops = """
    const first = _showSteerIndicator('A', {sessionId:'sess-1'});
    S.messages = [{ role:'user', content:'A delivered', display_kind:'steer', session_id:'sess-1', steer_id:first.id }];
    window._steerDrainPromotedIds = new Set([`sess-1:${first.id}`]);
    _reappendSteerIndicator();
    const second = _showSteerIndicator('B', {freshSend:true,sessionId:'sess-1'});
    const delivered = await _trySteer('B', false, second.id);
    // Joe's steer bug #1: B becomes 'processing' once its row lands in the stream.
    S.messages.push({ role:'user', content:'B topic', display_kind:'steer', session_id:'sess-1', steer_id:second.id });
    window._steerDrainPromotedIds = new Set([`sess-1:${second.id}`]);
    _renderPendingSteerArea();
    _fireTimers();
    const area = document.getElementById('steerPendingArea');
    _result = {
      delivered: delivered,
      badgeState: window._steerBadgeState || null,
      areaTexts: area ? area.children.map(c => c.textContent) : []
    };
    """
    m = _run_node(_trysteer_harness(ops))
    r = m["result"]
    assert r["delivered"] is True, "the harness must reach the accepted branch"
    assert r["badgeState"] == "processing", (
        f"the stale delivered-clear timer wiped the newer 'processing' badge "
        f"(got {r['badgeState']!r}) — steer B is still being processed"
    )
    assert any(t == "Steer processing" for t in r["areaTexts"]), (
        "the pending area must still show 'Steer processing' for steer B"
    )


@pytest.mark.parametrize("original_msg", ["inspect", ""], ids=["text-plus-file", "file-only"])
def test_trySteer_attachment_preserves_pending_attempt_id(original_msg):
    """Uploading attachment text must not detach the optimistic attempt ID."""
    ops = f"""
    const files = [{{name:'doc.txt', size:1, lastModified:1}}];
    const attempt = _showSteerIndicator(_steerIndicatorText({json.dumps(original_msg)}, files), {{freshSend:true,sessionId:'sess-1'}});
    S.pendingFiles = files;
    uploadPendingFiles = async () => [{{path:'/uploads/doc.txt'}}];
    let requestBody = null;
    api = async (url, opts) => {{ requestBody = JSON.parse(opts.body); return {{accepted:true}}; }};
    await _trySteer({json.dumps(original_msg)}, false, attempt.id);
    _result = {{ requestBody, pendingId: window._steerPending[0] && window._steerPending[0].id }};
    """
    result = _run_node(_trysteer_harness(ops))["result"]
    assert result["pendingId"] is not None, result
    assert result["requestBody"]["steer_id"] == result["pendingId"], result


def test_fresh_same_text_steers_have_distinct_attempt_ids():
    """Independent sends must not share an optimistic entry or request ID."""
    ops = """
    const first = _showSteerIndicator('inspect', {freshSend:true,sessionId:'sess-1'});
    const second = _showSteerIndicator('inspect', {freshSend:true,sessionId:'sess-1'});
    const bodies = [];
    api = async (url, opts) => { bodies.push(JSON.parse(opts.body)); return {accepted:true}; };
    S.pendingFiles = [{name:'a.txt', size:1, lastModified:1}];
    uploadPendingFiles = async () => [{path:'/uploads/a.txt'}];
    await _trySteer('inspect', false, first && first.id);
    S.pendingFiles = [{name:'b.txt', size:1, lastModified:1}];
    uploadPendingFiles = async () => [{path:'/uploads/b.txt'}];
    await _trySteer('inspect', false, second && second.id);
    _result = {
      pending: window._steerPending.map(s => ({id:s.id, text:s.text})),
      bodies
    };
    """
    result = _run_node(_trysteer_harness(ops))["result"]
    assert len(result["pending"]) == 2, result
    ids = [entry["id"] for entry in result["pending"]]
    assert len(set(ids)) == 2, result
    assert [body["steer_id"] for body in result["bodies"]] == ids, result


def test_failed_steer_removes_only_its_attempt():
    ops = """
    const first = _showSteerIndicator('inspect', {freshSend:true,sessionId:'sess-1'});
    const second = _showSteerIndicator('inspect', {freshSend:true,sessionId:'sess-1'});
    api = async () => ({accepted:false, fallback:'rejected'});
    await _trySteer('inspect', false, second.id);
    _result = {
      pending: window._steerPending.map(s => s.id),
      firstId: first.id,
      secondId: second.id
    };
    """
    result = _run_node(_trysteer_harness(ops))["result"]
    assert result["pending"] == [result["firstId"]], result
    assert result["firstId"] != result["secondId"], result


def test_delete_one_same_text_steer_preserves_other_id():
    """An ID-scoped delete must not remove a different same-text row."""
    ops = """
    window._steerPending.push(
      {id:'steer-1', text:'inspect', sessionId:'sess-1', permanent:false},
      {id:'steer-2', text:'inspect', sessionId:'sess-1', permanent:false}
    );
    S.messages = [
      {role:'user', content:'inspect', display_kind:'steer', session_id:'sess-1', steer_id:'steer-1'},
      {role:'user', content:'inspect', display_kind:'steer', session_id:'sess-1', steer_id:'steer-2'}
    ];
    api = async () => ({deleted_steers:['sess-1:steer-1']});
    _removePendingSteerById('steer-1', 'sess-1');
    _result = {
      pending: window._steerPending.map(s => s.id),
      messages: S.messages.map(m => m.steer_id),
      tombstones: Array.from(_steerDeletedTombstones.keys())
    };
    """
    result = _run_node(_delete_harness(ops))["result"]
    assert result["pending"] == ["steer-2"], result
    assert result["messages"] == ["steer-2"], result
    assert "sess-1:steer-1" in result["tombstones"], result
