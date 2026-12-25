"""Regression tests for #8895 — reloading a running turn must not drop the
previous turn's completed reply.

`loadSession` drops the persisted assistant rows of the RUNNING turn before
merging the live INFLIGHT tail (they are stale partial copies that the live
row re-projects). The old anchor was "every assistant row after the last
persisted user row". That also matched the PREVIOUS turn's prompt whenever the
running prompt was not among the loaded rows (deferred save / pending-only
prompt) or when the last persisted user row was an internal prompt that never
renders as a normal user bubble (delegation_wakeup / process_wakeup /
goal_continuation) — the finished reply was then erased from the view until
the next reload.

The drop is anchored at the running turn's own persisted prompt row instead
(identity from the pending-turn metadata: the `_active_turn_user` marker, the
active turn token, or a timestamp equal to `pending_started_at`, which the
server stamps onto that row). When that row is not among the loaded rows
nothing is dropped. Without a running-turn start (legacy payloads / synthetic
callers) the historical last-user-row anchor is kept.
"""
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
NODE = shutil.which("node")


def _function_body(src: str, name: str) -> str:
    marker = f"function {name}("
    start = src.find(marker)
    assert start != -1, f"{name}() not found"
    brace = src.find("){", start)
    assert brace != -1, f"{name}() body not found"
    brace += 1
    depth = 1
    i = brace + 1
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    assert depth == 0, f"{name}() body did not close"
    return src[brace + 1 : i - 1]


def _run_node(script: str):
    result = subprocess.run([NODE or "node", "-e", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _helper_src() -> str:
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    return SESSIONS_JS[start:end]


def test_running_prompt_not_persisted_keeps_previous_reply():
    """Deferred-save prompt (#8895's exact shape): persisted transcript ends
    with the previous turn's reply while the running prompt is only the
    pending message. The previous reply must stay."""
    assert NODE, "node not on PATH"
    script = f"""
const assert = require('assert');
{_helper_src()}

const session = {{pending_started_at: 200, pending_user_message: 'B', active_stream_id: 'st1'}};
const base = [
  {{role:'user', content:'A', timestamp:100}},
  {{role:'assistant', content:'reply to A', timestamp:101}},
];
const inflight = [
  {{role:'user', content:'B', _pending:true}},
  {{role:'assistant', _live:true, content:'streaming B'}},
];
assert.strictEqual(_prepareRunningLiveTail(base, inflight, session), true);
const dropped = _dropCurrentTurnAssistantMessages(base, session);
assert.deepStrictEqual(
  dropped.map(m => m.content),
  ['A', 'reply to A'],
  'nothing proven stale: the running prompt row is not in the loaded rows'
);
const merged = _mergeInflightTailMessages(dropped, inflight, 0, false);
assert.ok(merged.some(m => m.content === 'reply to A'), 'finished reply survives the merge');
assert.ok(merged.some(m => m._live && m.content === 'streaming B'), 'live tail is present');
console.log('ok');
"""
    assert "ok" in _run_node(script)


def test_wakeup_user_row_is_not_a_drop_boundary():
    """The last persisted user row is an internal wakeup prompt (hidden in the
    transcript) and the next turn's prompt isn't persisted yet; the wakeup
    turn's completed reply must not be dropped while the next turn runs."""
    assert NODE, "node not on PATH"
    script = f"""
const assert = require('assert');
{_helper_src()}

const base = [
  {{role:'user', content:'[ASYNC DELEGATION BATCH COMPLETE]', _source:'delegation_wakeup', timestamp:150}},
  {{role:'assistant', content:'wakeup reply', timestamp:151}},
  {{role:'tool', content:'{{}}', timestamp:152}},
  {{role:'assistant', content:'final wakeup answer', timestamp:153}},
];
const dropped = _dropCurrentTurnAssistantMessages(base, {{pending_started_at: 200}});
assert.deepStrictEqual(
  dropped.map(m => m.content),
  ['[ASYNC DELEGATION BATCH COMPLETE]', 'wakeup reply', '{{}}', 'final wakeup answer'],
  'a hidden wakeup prompt is not the running turn boundary'
);
console.log('ok');
"""
    assert "ok" in _run_node(script)


def test_persisted_running_prompt_still_drops_its_stale_partial_rows():
    """Normal case: the running prompt row IS persisted and carries the
    pending turn start (timestamp == pending_started_at); the running turn's
    stale partial assistant rows are still dropped."""
    assert NODE, "node not on PATH"
    script = f"""
const assert = require('assert');
{_helper_src()}

const base = [
  {{role:'user', content:'old', timestamp:100}},
  {{role:'assistant', content:'old reply', timestamp:101}},
  {{role:'user', content:'go', timestamp:200}},
  {{role:'assistant', content:'partial', timestamp:201}},
];
const dropped = _dropCurrentTurnAssistantMessages(base, {{pending_started_at: 200}});
assert.deepStrictEqual(dropped.map(m => m.content), ['old', 'old reply', 'go']);
console.log('ok');
"""
    assert "ok" in _run_node(script)


def test_running_prompt_identity_markers_are_accepted():
    """The server's `_active_turn_user` marker / active-turn token also anchor
    the boundary when the row timestamp differs."""
    assert NODE, "node not on PATH"
    script = f"""
const assert = require('assert');
{_helper_src()}

const base = [
  {{role:'user', content:'go', timestamp:1, _active_turn_user:true}},
  {{role:'assistant', content:'partial', timestamp:2}},
  {{role:'tool', content:'{{}}', timestamp:3}},
];
const session = {{pending_started_at: 200, active_stream_id: 'st1'}};
assert.deepStrictEqual(
  _dropCurrentTurnAssistantMessages(base, session).map(m => m.content),
  ['go', '{{}}']
);
console.log('ok');
"""
    assert "ok" in _run_node(script)


def test_missing_running_turn_identity_keeps_legacy_last_user_anchor():
    """Without a running-turn start (legacy payloads / synthetic callers) the
    historical last-user-row anchor is unchanged."""
    assert NODE, "node not on PATH"
    script = f"""
const assert = require('assert');
{_helper_src()}

const base = [
  {{role:'user', content:'go'}},
  {{role:'assistant', content:'partial'}},
];
const dropped = _dropCurrentTurnAssistantMessages(base);
assert.deepStrictEqual(dropped.map(m => m.content), ['go']);
assert.deepStrictEqual(
  _dropCurrentTurnAssistantMessages(base, {{}}).map(m => m.content),
  ['go']
);
console.log('ok');
"""
    assert "ok" in _run_node(script)


def test_load_session_passes_the_running_session_to_the_drop():
    """loadSession must pass S.session so the drop can read the running turn's
    pending_started_at."""
    body = _function_body(SESSIONS_JS, "loadSession")
    assert "S.messages=_dropCurrentTurnAssistantMessages(S.messages,S.session);" in body
