"""Real-JS regression tests for the steer add/delete lifecycle (Joe, 2026-12-20).

Joe's directive: "Need tests for adding add deleting steers." The existing
test_steer_display.py mirrors the JS logic in Python — it never runs the code the
app actually executes (the greptile "Tests skip the app" review on PR #9701). These
tests extract the REAL functions from static/commands.js and run them through node,
so they fail on the pre-fix tree and pass only on the fixed tree.

Covers:
- add a steer (_showSteerIndicator) and dedupe by text
- delete a steer by id (_removePendingSteerById) + tombstone
- remove on delivery failure (_removeSteerIndicator)
- mark delivered (_markSteerDelivered)
- rendered-match (_steerIsRendered) incl. text-parts content (the
  "[object Object]" bug where String(content) on a parts array never matches)
"""

import json
import subprocess
from pathlib import Path

from tests._jsfn import function_body

REPO = Path(__file__).resolve().parents[1]
CMDS_JS = (REPO / "static" / "commands.js").read_text(encoding="utf-8")


def _run_node(source: str) -> dict:
    proc = subprocess.run(["node", "-e", source], capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"node harness failed:\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


_FUNCS = [
    "_steerPendingList",
    "_showSteerIndicator",
    "_removePendingSteerById",
    "_removeSteerIndicator",
    "_markSteerDelivered",
    "_steerIsRendered",
]


def _steer_harness(ops_js: str) -> str:
    fns = "\n".join(function_body(CMDS_JS, name) for name in _FUNCS)
    return f"""
    const window = {{ _steerPending: [] }};
    const S = {{ session: {{ session_id: 'sess-1' }}, messages: [], activeStreamId: null, pendingFiles: [] }};
    const _steerDeletedTombstones = new Map();
    const document = {{
      getElementById: (id) => null,
      createElement: (t) => ({{ className:'', textContent:'', dataset:{{}}, style:{{}},
        appendChild(){{}}, addEventListener(){{}}, setAttribute(){{}}, focus(){{}} }})
    }};
    function fetch(){{ return Promise.resolve({{ ok:true, json:()=>Promise.resolve({{deleted_steers:[]}}) }}); }}
    function _stripSteerOobWrapper(t){{ return t; }}
    function _currentSessionId(){{ return 'sess-1'; }}
    function _currentStreamId(){{ return null; }}
    function _steerSegCount(){{ return 0; }}
    function _setupSteerResponseWatch(){{}}
    function _renderPendingSteerArea(){{}}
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


def test_steer_add_dedupes_same_text():
    """Adding the same steer text twice must yield ONE pending entry (the
    optimistic + acceptance double-call must not double-display)."""
    m = _run_node(_steer_harness(
        "_showSteerIndicator('Steer 1'); _showSteerIndicator('Steer 1');"
    ))
    assert len(m["pending"]) == 1, (
        f"same-text steer must dedupe to 1 entry, got {len(m['pending'])}"
    )
    assert m["pending"][0]["text"] == "Steer 1"


def test_steer_add_multiple_distinct():
    """Two distinct steers each get their own pending row."""
    m = _run_node(_steer_harness(
        "_showSteerIndicator('Steer 1'); _showSteerIndicator('Steer 2');"
    ))
    assert len(m["pending"]) == 2
    assert [p["text"] for p in m["pending"]] == ["Steer 1", "Steer 2"]


def test_steer_add_records_session_owner():
    """Each pending steer carries the owning session id (cross-chat guard)."""
    m = _run_node(_steer_harness("_showSteerIndicator('Steer 1');"))
    assert m["pending"][0]["sessionId"] == "sess-1"


def test_steer_delete_removes_by_id_and_tombstones():
    """Deleting a pending steer by id removes it and tombstones its text so a
    late acceptance cannot resurrect it."""
    ops = """
    _showSteerIndicator('Steer 1');
    _showSteerIndicator('Steer 2');
    const id1 = window._steerPending[0].id;
    _removePendingSteerById(id1);
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 1, f"delete should leave 1 steer, got {len(m['pending'])}"
    assert m["pending"][0]["text"] == "Steer 2"
    assert "steer 1" in m["tombstoned"], "deleted steer text must be tombstoned"


def test_steer_remove_on_failure_drops_pending():
    """A steer whose delivery failed (upload error / empty text) is removed from
    the pending list, not left marked pending forever."""
    ops = """
    _showSteerIndicator('Steer 1');
    _removeSteerIndicator('Steer 1');
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 0, "a failed steer must be removed from pending"


def test_steer_mark_delivered_flags_entry():
    """Acceptance marks the already-pending steer delivered without re-adding it."""
    ops = """
    _showSteerIndicator('Steer 1');
    _markSteerDelivered('Steer 1');
    """
    m = _run_node(_steer_harness(ops))
    assert len(m["pending"]) == 1
    assert m["pending"][0]["delivered"] is True


def test_steer_is_rendered_matches_user_row():
    """A pending steer matches a rendered user row by its 60-char text head."""
    ops = """
    S.messages = [{ role: 'user', content: 'Steer 1 delivered as a user row' }];
    _result = _steerIsRendered({ text: 'Steer 1' });
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] is True


def test_steer_is_rendered_reads_text_parts():
    """Message content can be an array of text parts. String(content) would yield
    '[object Object]' and never match — the parts must be extracted (P1 fix
    #4982258329)."""
    ops = """
    S.messages = [{ role: 'user', content: [{ text: 'Steer 1 delivered' }] }];
    _result = _steerIsRendered({ text: 'Steer 1' });
    """
    m = _run_node(_steer_harness(ops))
    assert m["result"] is True, (
        "text-parts content must be extracted; String(content) gives '[object Object]'"
    )