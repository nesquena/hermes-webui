"""#6649 maintainer review 2026-10-10 — adopted-user witness + active-turn identity.

The blocking finding: ``_prepareRunningLiveTail`` resolves the pending prompt
against the loaded base transcript, ``getPendingSessionMessage`` ADOPTS the
row that is already there and returns ``null``, and the ``_alreadyInBase``
guard then skips the recovery WITHOUT carrying that adopted row forward as
the current turn's ownership witness. ``turnUser`` stays ``null``,
``settledBelongsToCurrentTurn`` stays false, ``_prepareRunningLiveTail``
returns false, the caller skips the conditional drop, and
``_mergeInflightTailMessages`` appends the fuller live assistant next to the
persisted prefix — the same turn renders TWO assistant rows.

The named acceptance work: ``_hasInflightTailUserDuplicate`` still used strict
timestamp equality and ignored the authoritative active-turn identity rules
master already uses in ``static/ui.js`` — the 1e-6 precision-only epsilon,
the ``_active_turn_user`` marker and the ``_active_turn_token``. Sub-µs float
drift (``100`` vs ``100.0000005``) on the user-bearing local recovery path
therefore still produced two rows.

These tests drive the REAL extracted components through the literal
loadSession recovery order (prepare -> conditional drop -> merge ->
mergePending), exactly as the review probe did, plus direct
``_hasInflightTailUserDuplicate`` unit shapes for the identity rules.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSIONS_JS = (REPO_ROOT / "static" / "sessions.js").read_text(encoding="utf-8")
UI_JS = (REPO_ROOT / "static" / "ui.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _node_env() -> dict:
    env = dict(os.environ)
    env.pop("NODE_CHANNEL_FD", None)
    env.pop("HERMES_WEBUI_TEST_STATE_DIR", None)
    return env


def _run_node(script: str) -> subprocess.CompletedProcess:
    # Feed the script over stdin, not argv: the prelude embeds a large slice of
    # static/sessions.js and Linux caps a single argv string at 128 KiB
    # (MAX_ARG_STRLEN), which surfaced on CI as E2BIG from the node exec.
    return subprocess.run(
        [NODE, "-"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
        env=_node_env(),
        timeout=120,
    )


def _function_decl(src: str, name: str):
    marker = f"function {name}("
    start = src.find(marker)
    if start == -1:
        return None
    # Preserve an `async ` prefix (startRegeneration is async and its body
    # uses await; dropping the keyword makes the extraction a SyntaxError).
    if start >= 6 and src[start - 6:start] == "async ":
        start -= 6
    brace = src.find("){", start)
    if brace == -1:
        return None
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
    return src[start:i]


def _reattach_helper_src() -> str:
    start = SESSIONS_JS.find("function _messageComparableText")
    end = SESSIONS_JS.find("// Load older messages", start)
    assert start != -1 and end != -1
    return SESSIONS_JS[start:end]


def _ui_epsilon_decl() -> str:
    """The ui.js precision epsilon, hoisted above the sessions.js slice.

    Since #8543 sessions.js derives ``_RECOVERED_PROMPT_TS_EPSILON`` from
    ``_PENDING_ACTIVE_TURN_TS_EPSILON`` with a ``typeof`` probe, and ``typeof``
    on a lexically declared but not-yet-initialised binding throws (TDZ). The
    const therefore has to be declared before the sessions slice is evaluated.
    """
    start = UI_JS.find("const _PENDING_ACTIVE_TURN_TS_EPSILON")
    assert start != -1, "the epsilon constant is gone from static/ui.js"
    return UI_JS[start:UI_JS.find("\n", start)]


def _pending_resolver_src(include_epsilon: bool = True) -> str:
    """The REAL pending resolver (getPendingSessionMessage and everything it
    closes over) from ui.js, exactly as static/index.html loads them."""
    start = UI_JS.find("const _PENDING_ACTIVE_TURN_TS_EPSILON")
    assert start != -1, "the epsilon constant is gone from static/ui.js"
    if not include_epsilon:
        # Hoisted by _ui_epsilon_decl(); a second `const` is a redeclaration.
        start = UI_JS.find("\n", start) + 1
    end = UI_JS.find("async function checkInflightOnBoot", start)
    assert end != -1
    block = UI_JS[start:end]
    for name, src in (
        ("_sameTranscriptMessage", SESSIONS_JS),
        ("_currentTailUserMessage", SESSIONS_JS),
        ("_pendingCurrentTailUserMessage", UI_JS),
        ("_isContextCompactionMessage", UI_JS),
        ("_isContextCompactionText", UI_JS),
        ("_messageTimestampSeconds", UI_JS),
        ("_activeTurnTokenMatches", UI_JS),
        ("_pendingActiveTurnUserMessage", UI_JS),
    ):
        decl = _function_decl(src, name)
        if decl is not None:
            block = decl + "\n" + block
    return block


_FALLBACK_HELPERS = """
if (typeof msgContent !== 'function') {
  var msgContent = function (m) {
    if (!m) return '';
    if (Array.isArray(m.content)) {
      return m.content
        .filter(function (p) { return p && p.type === 'text'; })
        .map(function (p) { return String(p.text || ''); })
        .join('');
    }
    return m.content == null ? '' : String(m.content);
  };
}
"""

# The literal loadSession recovery order driven against the REAL extracted
# components (prepare -> conditional drop -> merge -> pending merge).
_DRIVER = """
function _driveCase(label, session, base, inflight) {
  // The recovery path proves stream ownership through the live INFLIGHT entry
  // for this session; without it the server-stamp adoption is (correctly)
  // skipped, so the driver must publish the same ownership the browser holds.
  if (session && session.session_id && session.active_stream_id) {
    INFLIGHT[session.session_id] = { streamId: session.active_stream_id };
  }
  var S = { session: session, messages: base };
  var prepared = _prepareRunningLiveTail(S.messages, inflight, S.session);
  if (prepared) S.messages = _dropCurrentTurnAssistantMessages(S.messages);
  S.messages = _mergeInflightTailMessages(S.messages, inflight);
  _mergePendingSessionMessage(S.session, S.messages);
  var rows = S.messages.map(function (m) {
    return String(m.role) + ':' + String(m.content == null ? '' : m.content);
  });
  var assistants = S.messages.filter(function (m) {
    return String(m.role) === 'assistant';
  }).length;
  return { label: label, prepared: prepared, assistants: assistants, rows: rows };
}
"""


def _harness(body: str) -> str:
    return "\n".join([
        "const assert = require('assert');",
        _ui_epsilon_decl(),
        _reattach_helper_src(),
        _FALLBACK_HELPERS,
        _pending_resolver_src(include_epsilon=False),
        "var INFLIGHT = {};",
        _DRIVER,
        _function_decl(SESSIONS_JS, "_hasInflightTailUserDuplicate") or "",
        _function_decl(SESSIONS_JS, "_adoptServerStartStampForRecoveryUser") or "",
        _function_decl(SESSIONS_JS, "_prepareRunningLiveTail") or "",
        _function_decl(SESSIONS_JS, "_mergeInflightTailMessages") or "",
        _function_decl(SESSIONS_JS, "_mergePendingSessionMessage") or "",
        body,
    ])


def _run_payload(body: str) -> dict:
    out = _run_node(_harness(body))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


# 1. R0 — adopted-user prefix/full-live (the review's fixed blocking witness).
def test_adopted_user_prefix_full_live_reconciles_to_one_assistant():
    """Base holds user 'export the data' @100 + persisted assistant
    'Preparing export' @101; the journal is assistant-only with the fuller
    live 'Preparing export\\n\\nExport is ready'. The literal sequence must
    yield exactly ONE user + ONE fuller assistant."""
    body = """
const result = _driveCase(
  'R0_adopted_user_full_live',
  { session_id: 'sid-1', active_stream_id: 's1', pending_started_at: 100,
    pending_user_message: 'export the data', messages: [] },
  [
    { role: 'user', content: 'export the data', timestamp: 100 },
    { role: 'assistant', content: 'Preparing export', timestamp: 101 },
  ],
  [
    { role: 'assistant', content: 'Preparing export\\n\\nExport is ready', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.strictEqual(result.prepared, true,
  'prepared must be true: the adopted base row owns the current turn');
assert.strictEqual(result.assistants, 1,
  'one turn must render one assistant, not prefix + live copy: ' + JSON.stringify(result.rows));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = [
        "user:export the data",
        "assistant:Preparing export\n\nExport is ready",
    ]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]
    assert payload["prepared"] is True, payload


# 2. U0 — user-bearing local recovery with sub-µs timestamp drift.
def test_user_bearing_sub_microsecond_drift_collapses_to_one_turn():
    """Inflight carries its own user row at 100.0000005 while the base row is
    at exactly 100 and pending_started_at is 100.0000005. Strict equality
    scores different turns (2 assistants); the precision-only epsilon scores
    the same turn (1 assistant, 1 user)."""
    body = """
const result = _driveCase(
  'U0_user_bearing_drift',
  { session_id: 'sid-2', active_stream_id: 's2',
    pending_started_at: 100.0000005, pending_user_message: 'export the data', messages: [] },
  [
    { role: 'user', content: 'export the data', timestamp: 100 },
    { role: 'assistant', content: 'Preparing export', timestamp: 101 },
  ],
  [
    { role: 'user', content: 'export the data', timestamp: 100.0000005 },
    { role: 'assistant', content: 'Preparing export\\n\\nExport is ready', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.strictEqual(result.prepared, true,
  'prepared must be true: drift inside the epsilon is still one turn');
assert.strictEqual(result.assistants, 1,
  'drifted same-prompt double stamp must render one assistant: ' + JSON.stringify(result.rows));
assert.strictEqual(result.rows.length, 2,
  'duplicate drifted user rows must collapse to one: ' + JSON.stringify(result.rows));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = [
        "user:export the data",
        "assistant:Preparing export\n\nExport is ready",
    ]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]


# 3a. _active_turn_user marker, no timestamp.
def test_active_turn_user_marker_without_timestamp_dedupes():
    body = """
const existing = { role: 'user', content: 'export the data', _active_turn_user: true };
const candidate = { role: 'user', content: 'export the data' };
const dup = _hasInflightTailUserDuplicate([existing], candidate);
console.log(JSON.stringify({ dup }));
"""
    payload = _run_payload(body)
    assert payload["dup"] is True, (
        "the _active_turn_user marker makes the row authoritative — same text "
        "without any timestamp must dedupe"
    )


# 3b. _active_turn_token: equal collapses, different stays separate.
def test_active_turn_token_equality_decides_the_turn():
    body = """
const tokA = { role: 'user', content: 'go', _active_turn_token: 's1:100' };
const tokB = { role: 'user', content: 'go', _active_turn_token: 's1:100' };
const different = { role: 'user', content: 'go', _active_turn_token: 's2:200' };
const sameTurn = _hasInflightTailUserDuplicate([tokA], tokB);
const otherTurn = _hasInflightTailUserDuplicate([tokA], different);
console.log(JSON.stringify({ sameTurn, otherTurn }));
"""
    payload = _run_payload(body)
    assert payload["sameTurn"] is True, (
        "equal active_turn_token + equal text is the same turn"
    )
    assert payload["otherTurn"] is False, (
        "a different active_turn_token is a different turn even for identical "
        "text (distinct-turn protection)"
    )


# 4. Distinct-ID protection: never collapse two differently-id'ed rows.
def test_distinct_ids_never_collapse_even_with_matching_text():
    body = """
const a = { id: 'm1', role: 'user', content: 'go', _ts: 100 };
const b = { id: 'm2', role: 'user', content: 'go', _ts: 100 };
const same = { id: 'm1', role: 'user', content: 'go', _ts: 99.5 };
console.log(JSON.stringify({
  distinct: _hasInflightTailUserDuplicate([a], b),
  repeated: _hasInflightTailUserDuplicate([a], same),
}));
"""
    payload = _run_payload(body)
    assert payload["distinct"] is False, "distinct ids must never match"
    assert payload["repeated"] is True, "the same id repeated is the same row"


# 5. Controls that must keep passing (SHOULD-FIX + epsilon bounds).
def test_asymmetric_stamp_without_completed_answer_is_one_turn():
    body = """
const existing = { role: 'user', content: 'go' };
const candidate = { role: 'user', content: 'go', _ts: 1234.5 };
console.log(JSON.stringify({ dup: _hasInflightTailUserDuplicate([existing], candidate) }));
"""
    payload = _run_payload(body)
    assert payload["dup"] is True


def test_asymmetric_stamp_across_a_completed_answer_stays_two_rows():
    body = """
const candidate = { role: 'user', content: 'go', _ts: 1234.5 };
const list = [
  { role: 'user', content: 'go' },
  { role: 'assistant', content: 'previous answer' },
];
console.log(JSON.stringify({ dup: _hasInflightTailUserDuplicate(list, candidate) }));
"""
    payload = _run_payload(body)
    assert payload["dup"] is False


def test_whole_second_drift_is_a_different_turn():
    body = """
const existing = { role: 'user', content: 'go', _ts: 1000.0 };
const candidate = { role: 'user', content: 'go', _ts: 1001.0 };
console.log(JSON.stringify({ dup: _hasInflightTailUserDuplicate([existing], candidate) }));
"""
    payload = _run_payload(body)
    assert payload["dup"] is False


def test_exact_same_timestamp_still_matches():
    body = """
const existing = { role: 'user', content: 'go', _ts: 1000.0 };
const candidate = { role: 'user', content: 'go', _ts: 1000.0 };
console.log(JSON.stringify({ dup: _hasInflightTailUserDuplicate([existing], candidate) }));
"""
    payload = _run_payload(body)
    assert payload["dup"] is True


# 6. Literal same-text 'Done.' case: the current reply must not be hidden by
#    the recovery even though it repeats a previous turn's answer text.
def test_literal_same_text_done_is_not_hidden():
    body = """
const result = _driveCase(
  'same_text_done_previous_turn',
  { session_id: 's', active_stream_id: 's1', pending_started_at: 2,
    pending_user_message: 'go', messages: [] },
  [
    { role: 'user', content: 'previous question' },
    { role: 'assistant', content: 'Done.' },
  ],
  [
    { role: 'assistant', content: 'Done.', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__,
  'previous settled turn + current recovered turn: ' + JSON.stringify(result.rows));
"""
    expected = [
        "user:previous question",
        "assistant:Done.",
        "user:go",
        "assistant:Done.",
    ]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 2, payload["rows"]


# 7. Deferred-save / no-pending control.
def test_deferred_save_no_pending_is_harmless():
    body = """
const result = _driveCase(
  'deferred_no_pending',
  { session_id: 's', pending_user_message: '', messages: [] },
  [
    { role: 'user', content: 'q1' },
    { role: 'assistant', content: 'a1' },
  ],
  [
    { role: 'user', content: 'q2' },
    { role: 'assistant', content: 'a2', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = ["user:q1", "assistant:a1", "user:q2", "assistant:a2"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]


# 8. Distinct-prompt control: never collapse the pending prompt to a previous
#    turn's different text.
def test_distinct_prompt_is_never_collapsed_to_the_pending_prompt():
    body = """
const result = _driveCase(
  'distinct_prompt_stays_separate',
  { session_id: 's', active_stream_id: 's1', pending_started_at: 50,
    pending_user_message: 'b', messages: [] },
  [
    { role: 'user', content: 'a', timestamp: 10 },
    { role: 'assistant', content: 'answer-a', timestamp: 11 },
  ],
  [
    { role: 'assistant', content: 'answer-b', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = ["user:a", "assistant:answer-a", "user:b", "assistant:answer-b"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]


# =====================================================================
# Round 4 (2026-10-14) — regenerated-prompt restamp (fix 1) + the
# provisional candidate rule (fix 2, plan a). Review: nesquena-hermes
# 2026-10-13, both findings re-checked on the round-3 head.
# =====================================================================


# 9. F1 — a fast A->B->A switch while Regenerate is running must render ONE
#    pair, never a second one. startRegeneration left the id-less user row at
#    its CLIENT stamp (100) while the server restamped it to pending_started_at
#    (200); the recovery then failed to recognise the same occurrence and
#    appended a second pair. The drive model is the in-flight window: the base
#    already holds the server-restamped user row, the inflight tail still
#    holds the stale client row, and the regen stream is live.
def test_regenerate_fast_switch_stale_client_stamp_renders_one_pair():
    body = """
const result = _driveCase(
  'r4_regenerate_fast_switch',
  { session_id: 'sid-r4a', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [
    { role: 'user', content: 'go', timestamp: 200 },
  ],
  [
    { role: 'user', content: 'go', _ts: 100, _pending: true },
    { role: 'assistant', content: 'new answer', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__,
  'one pair only — the stale client stamp must not resurrect a second pair: ' + JSON.stringify(result.rows));
assert.strictEqual(result.assistants, 1, JSON.stringify(result.rows));
"""
    expected = ["user:go", "assistant:new answer"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]


# 10. F2/P5 — the _active_turn_user marker branch ignored both timestamps and
#     paired the marked current row with a PREVIOUS same-text turn across its
#     completed answer, hiding the live reply ('go, ok, go' rendered only two
#     rows). The completed-answer boundary must gate the marker branch, so the
#     marked current row pairs only with its own turn and the live reply
#     survives (four rows).
def test_marked_candidate_against_previous_same_text_turn_keeps_live_reply():
    body = """
const result = _driveCase(
  'r4_p5_marked_candidate',
  { session_id: 'sid-r4b', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [
    { role: 'user', content: 'go', timestamp: 100 },
    { role: 'assistant', content: 'ok', timestamp: 101 },
  ],
  [
    { role: 'user', content: 'go', _active_turn_user: true, timestamp: 200 },
    { role: 'assistant', content: 'live reply', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__,
  'the live reply must not be hidden by the previous same-text turn: ' + JSON.stringify(result.rows));
assert.strictEqual(result.assistants, 2, JSON.stringify(result.rows));
"""
    expected = ["user:go", "assistant:ok", "user:go", "assistant:live reply"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 2, payload["rows"]


# 11. F1 — recovery INSIDE the /api/chat/start round trip: the client row is
#     still at the stale stamp while the loaded transcript already holds the
#     server-restamped user row and the still-attached live tail. Must render
#     exactly ONE pair (two rows) — never the probe's four-row duplication.
def test_round_trip_window_stale_client_stamp_renders_one_pair_not_four():
    body = """
const result = _driveCase(
  'r4_round_trip_window',
  { session_id: 'sid-r4c', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [
    { role: 'user', content: 'go', timestamp: 200 },
    { role: 'assistant', content: 'new answer', _live: true },
  ],
  [
    { role: 'user', content: 'go', _ts: 100, _pending: true },
    { role: 'assistant', content: 'new answer', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__,
  'inside the round trip the stale client stamp must collapse, never four rows: ' + JSON.stringify(result.rows));
assert.strictEqual(result.assistants, 1, JSON.stringify(result.rows));
"""
    expected = ["user:go", "assistant:new answer"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]


# 12. F2 plan-a — the stale client timestamp vs the unmarked state.db drift
#     row (200.0000005): a provisional candidate (_pending, id-less, unmarked)
#     folds onto the drift row instead of rendering three rows.
def test_unmarked_drift_row_with_stale_client_stamp_renders_two_rows():
    body = """
const result = _driveCase(
  'r4_unmarked_drift',
  { session_id: 'sid-r4d', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [
    { role: 'user', content: 'go', timestamp: 200.0000005 },
  ],
  [
    { role: 'user', content: 'go', _ts: 100, _pending: true },
    { role: 'assistant', content: 'Preparing export\\n\\nExport is ready', _live: true },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__,
  'the stale stamp must fold onto the drift row, not duplicate it: ' + JSON.stringify(result.rows));
assert.strictEqual(result.assistants, 1, JSON.stringify(result.rows));
"""
    expected = ["user:go", "assistant:Preparing export\n\nExport is ready"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]


# 13. Fix-1 code pin: startRegeneration must adopt the response's
#     pending_started_at onto the retained (id-less, _pending) user row —
#     mirroring the normal send path — so the recovery's dedup sees the same
#     stamp the server restamped. The REAL function is extracted from
#     static/messages.js and driven with a stubbed api().
def test_start_regeneration_restamps_the_retained_row():
    body = """
var S = {
  session: { session_id: 'sid', regeneration_revision: 'r1' },
  messages: [
    { role: 'user', content: 'go', timestamp: 100, _ts: 100 },
    { role: 'assistant', content: 'old answer' },
  ],
};
var INFLIGHT = {};
function renderMessages() {}
function setBusy() {}
function ensureLiveWorklogShell() {}
function appendThinking() {}
function removeThinking() {}
function setComposerStatus() {}
function markInflight() {}
function saveInflightState() {}
function showLiveRunStatus() {}
function updateSendBtn() {}
function renderSessionList() {}
function attachLiveStream() {}
function applySessionTitleUpdate() {}
function clearInflightState() {}
async function api() { return { stream_id: 's1', pending_started_at: 200 }; }
(async () => {
  await startRegeneration('sid', 'r1');
  const row = S.messages[0];
  console.log(JSON.stringify({ timestamp: row.timestamp, _ts: row._ts, pending: row._pending }));
})();
"""
    src = "\n".join([
        "const assert = require('assert');",
        _ui_epsilon_decl(),
        _reattach_helper_src(),
        _FALLBACK_HELPERS,
        _pending_resolver_src(include_epsilon=False),
        _DRIVER,
        _function_decl(SESSIONS_JS, "_hasInflightTailUserDuplicate") or "",
        _function_decl(SESSIONS_JS, "_prepareRunningLiveTail") or "",
        _function_decl(SESSIONS_JS, "_mergeInflightTailMessages") or "",
        _function_decl(SESSIONS_JS, "_mergePendingSessionMessage") or "",
        _function_decl(MESSAGES_JS, "startRegeneration") or "",
        body,
    ])
    out = _run_node(src)
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout.strip().splitlines()[-1])
    assert payload["timestamp"] == 200, (
        "the retained user row must adopt the server's pending_started_at as "
        "its timestamp (fix 1), got " + str(payload["timestamp"])
    )
    assert payload["_ts"] == 200, payload
    assert payload["pending"] is True, payload


# =====================================================================
# 2026-10-19 re-gate table — the persisted (non-`_live`) base assistant.
#
# `_handle_session_get` never returns a base row flagged `_live`, so the
# round-4 fixtures that carried `_live: true` on the base assistant did not
# exercise the shape that duplicated in production. Each case below is one
# row of the review's table driven through the real
# prepare -> conditional drop -> merge -> mergePending order.
# =====================================================================

def _drive_saved(label, session_js, base_js, inflight_js, expected, assistants):
    body = f"""
const result = _driveCase(
  {label!r},
  {session_js},
  {base_js},
  {inflight_js}
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, {json.dumps(expected)},
  'rows: ' + JSON.stringify(result.rows));
assert.strictEqual(result.assistants, {assistants},
  'assistants: ' + JSON.stringify(result.rows));
"""
    payload = _run_payload(body)
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == assistants, payload["rows"]


_SESSION_SAVED = ("{ session_id: '%s', active_stream_id: 's1', "
                  "pending_started_at: 200, pending_user_message: 'go', messages: [] }")


# Table row 1 — the server already saved this turn's answer (marked user) and
# the recovery tail still carries the stale client stamp on a provisional row.
# Master renders one copy; before the 2026-10-19 reorder this head rendered
# four rows.
def test_saved_answer_marked_user_renders_one_pair():
    _drive_saved(
        "r12_saved_marked",
        _SESSION_SAVED % "sid-r12a",
        "[{ role:'user', content:'go', timestamp:200, _active_turn_user:true },"
        " { role:'assistant', content:'new answer', timestamp:201 }]",
        "[{ role:'user', content:'go', _ts:100, _pending:true },"
        " { role:'assistant', content:'new answer', _live:true }]",
        ["user:go", "assistant:new answer"],
        1,
    )


# Table row 2 — the same shape without the server's active-turn marker.
def test_saved_answer_unmarked_user_renders_one_pair():
    _drive_saved(
        "r12_saved_unmarked",
        _SESSION_SAVED % "sid-r12b",
        "[{ role:'user', content:'go', timestamp:200 },"
        " { role:'assistant', content:'new answer', timestamp:201 }]",
        "[{ role:'user', content:'go', _ts:100, _pending:true },"
        " { role:'assistant', content:'new answer', _live:true }]",
        ["user:go", "assistant:new answer"],
        1,
    )


# Table row 3 — a previous same-text turn keeps its settled answer AND the
# current turn keeps its own: four rows, never six.
def test_saved_answer_with_previous_same_text_turn_renders_four_rows():
    _drive_saved(
        "r12_previous_same_text",
        _SESSION_SAVED % "sid-r12c",
        "[{ role:'user', content:'go', timestamp:50 },"
        " { role:'assistant', content:'ok', timestamp:51 },"
        " { role:'user', content:'go', timestamp:200, _active_turn_user:true },"
        " { role:'assistant', content:'new answer', timestamp:201 }]",
        "[{ role:'user', content:'go', _ts:100, _pending:true },"
        " { role:'assistant', content:'new answer', _live:true }]",
        ["user:go", "assistant:ok", "user:go", "assistant:new answer"],
        2,
    )


# Table row 4 — a mid-turn tool-call row is a persisted non-live assistant.
# The stale stamp must not stop the recovered prefix from being replaced by
# the fuller live text: three rows, and never a second `go`.
def test_saved_answer_with_tool_call_row_renders_three_rows():
    _drive_saved(
        "r12_tool_call_row",
        _SESSION_SAVED % "sid-r12d",
        "[{ role:'user', content:'go', timestamp:200, _active_turn_user:true },"
        " { role:'assistant', content:'Preparing export', timestamp:201 },"
        " { role:'tool', content:'ok' }]",
        "[{ role:'user', content:'go', _ts:100, _pending:true },"
        " { role:'assistant', content:'Preparing export\\n\\nExport is ready', _live:true }]",
        ["user:go", "tool:ok", "assistant:Preparing export\n\nExport is ready"],
        1,
    )


# Table row 5 — P5 control: the previous same-text turn has NO saved answer.
# The marked current row pairs with its own turn, so the live reply survives
# and both turns are visible (four rows).
def test_previous_same_text_without_saved_answer_renders_four_rows():
    _drive_saved(
        "r12_p5_control",
        _SESSION_SAVED % "sid-r12e",
        "[{ role:'user', content:'go', timestamp:50 },"
        " { role:'assistant', content:'ok', timestamp:51 },"
        " { role:'user', content:'go', timestamp:200, _active_turn_user:true }]",
        "[{ role:'user', content:'go', _ts:100, _pending:true },"
        " { role:'assistant', content:'live reply', _live:true }]",
        ["user:go", "assistant:ok", "user:go", "assistant:live reply"],
        2,
    )


# Table row 6 — the tail user was already restamped to the server's
# `pending_started_at`. Everything above must keep master's result here.
def test_restamped_tail_user_matches_master():
    _drive_saved(
        "r12_restamped_tail",
        _SESSION_SAVED % "sid-r12f",
        "[{ role:'user', content:'go', timestamp:200 },"
        " { role:'assistant', content:'new answer', timestamp:201 }]",
        "[{ role:'user', content:'go', timestamp:200, _ts:200, _pending:true },"
        " { role:'assistant', content:'new answer', _live:true }]",
        ["user:go", "assistant:new answer"],
        1,
    )


# =====================================================================
# 2026-12-19 maintainer review — exact witness + multi-segment stamp order.
# =====================================================================

def test_exact_same_user_witness_with_saved_answer_is_duplicate():
    """The loaded transcript's own user object is authoritative even when a
    completed assistant sits after it. A same-shaped clone is not that exact
    witness and must keep the conservative settled-turn boundary."""
    body = """
const existing = { role:'user', content:'go', _active_turn_user:true };
const candidate = existing;
const clone = { role:'user', content:'go', _active_turn_user:true };
const list = [existing, { role:'assistant', content:'saved answer' }];
console.log(JSON.stringify({
  exact: _hasInflightTailUserDuplicate(list, candidate),
  clone: _hasInflightTailUserDuplicate(list, clone),
}));
"""
    payload = _run_payload(body)
    assert payload["exact"] is True, (
        "the exact loaded user object must prove same-turn ownership before "
        "the completed-answer veto"
    )
    assert payload["clone"] is False, (
        "a same-shaped clone is not the exact witness; the settled-turn "
        "boundary must remain conservative"
    )


def test_multisegment_adopts_server_stamp_before_ownership_gate():
    """An assistant-only/multi-segment recovery must adopt the server start
    stamp before its early return, otherwise the provisional user cannot
    prove ownership of the saved current-turn answer and the live segments
    are appended beside it."""
    body = """
const result = _driveCase(
  'r13_multisegment_stamp_before_gate',
  { session_id: 'sid-r13', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [
    { role:'user', content:'go', timestamp:200 },
    { role:'assistant', content:'new answer', timestamp:201 },
  ],
  [
    { role:'user', content:'go', _pending:true, _ts:100 },
    { role:'assistant', content:'new answer', _live:true, _liveSegmentSeq:1 },
    { role:'assistant', content:'extra tail', _live:true, _liveSegmentSeq:2 },
  ]
);
console.log(JSON.stringify(result));
assert.strictEqual(result.prepared, true,
  'the multi-segment path must see the adopted server stamp before its gate');
assert.deepStrictEqual(result.rows, __EXPECTED__);
assert.strictEqual(result.assistants, 2);
"""
    expected = ["user:go", "assistant:new answer", "assistant:extra tail"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 2, payload["rows"]
    assert payload["prepared"] is True, payload


# =====================================================================
# 2026-12-25 maintainer review — the composed assistant-only recovery case.
#
# The review asked for: an assistant-only recovery whose loaded transcript
# carries the CURRENT user only as the server's `_active_turn_user` marker
# (no `timestamp` / `_ts` at all) plus a saved assistant, driven through the
# literal loadSession order — prepare -> conditional drop -> merge — in BOTH
# the single- and the multi-segment form, asserting ONE prompt and each
# reconciled segment exactly once in the correct order. The two earlier cases
# pinned the pieces (the exact-witness helper directly, and a provisional
# user inside the recovery tail); this one composes them through the real
# chain the review named. Controls: a distinct turn, a previous answer with
# the same text, and a repeated recovery over the same inflight rows.
# =====================================================================

# The base transcript shape the review describes: the current prompt exists
# ONLY as the server's marker (no timestamp, so no timestamp precision rule
# can pair it), followed by an assistant row the server already saved.
_MARKED_NO_TS_BASE = (
    "[{ role:'user', content:'go', _active_turn_user:true },"
    " { role:'assistant', content:'Preparing export' }]"
)


def _prompt_count(rows: list, text: str = "user:go") -> int:
    return sum(1 for row in rows if row == text)


def test_marked_no_timestamp_user_single_segment_composed_recovery():
    """Assistant-only, single-segment: prepare -> conditional drop -> merge must
    keep exactly one prompt and replace the saved prefix with the live answer."""
    body = """
const result = _driveCase(
  'r14_marked_no_ts_single',
  { session_id: 'sid-r14a', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  __BASE__,
  [ { role:'assistant', content:'Preparing export\\n\\nExport is ready', _live:true } ]
);
console.log(JSON.stringify(result));
assert.strictEqual(result.prepared, true,
  'the marked no-timestamp user must own the saved assistant row');
assert.deepStrictEqual(result.rows, __EXPECTED__);
assert.strictEqual(result.assistants, 1);
"""
    expected = ["user:go", "assistant:Preparing export\n\nExport is ready"]
    payload = _run_payload(
        body.replace("__BASE__", _MARKED_NO_TS_BASE)
            .replace("__EXPECTED__", json.dumps(expected))
    )
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 1, payload["rows"]
    assert payload["prepared"] is True, payload
    assert _prompt_count(payload["rows"]) == 1, payload["rows"]


def test_marked_no_timestamp_user_multisegment_composed_recovery():
    """Assistant-only, multi-segment: the single saved assistant is a prefix of
    the first live segment, and a second live segment adds the tail. The chain
    must keep ONE prompt and each segment exactly once, in order."""
    body = """
const result = _driveCase(
  'r14_marked_no_ts_multi',
  { session_id: 'sid-r14b', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  __BASE__,
  [
    { role:'assistant', content:'Preparing export\\n\\nExport is ready',
      _live:true, _liveSegmentSeq:1 },
    { role:'assistant', content:'Tail note', _live:true, _liveSegmentSeq:2 },
  ]
);
console.log(JSON.stringify(result));
assert.strictEqual(result.prepared, true,
  'the multi-segment branch must reach its ownership gate with the marked row');
assert.deepStrictEqual(result.rows, __EXPECTED__);
assert.strictEqual(result.assistants, 2);
"""
    expected = [
        "user:go",
        "assistant:Preparing export\n\nExport is ready",
        "assistant:Tail note",
    ]
    payload = _run_payload(
        body.replace("__BASE__", _MARKED_NO_TS_BASE)
            .replace("__EXPECTED__", json.dumps(expected))
    )
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 2, payload["rows"]
    assert payload["prepared"] is True, payload
    assert _prompt_count(payload["rows"]) == 1, payload["rows"]


def test_marked_no_timestamp_user_multisegment_keeps_each_segment_once():
    """The same composed shape with BOTH saved segments equal to the live text:
    no segment may render twice, and the saved-only segment stays in place."""
    body = """
const result = _driveCase(
  'r14_marked_no_ts_multi_equal',
  { session_id: 'sid-r14c', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [ { role:'user', content:'go', _active_turn_user:true },
    { role:'assistant', content:'seg one' },
    { role:'assistant', content:'seg two' } ],
  [
    { role:'assistant', content:'seg one', _live:true, _liveSegmentSeq:1 },
    { role:'assistant', content:'seg two', _live:true, _liveSegmentSeq:2 },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = ["user:go", "assistant:seg one", "assistant:seg two"]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert payload["assistants"] == 2, payload["rows"]
    assert _prompt_count(payload["rows"]) == 1, payload["rows"]


def test_marked_no_timestamp_user_distinct_turn_control():
    """Control: the marked row's TEXT differs from the pending prompt, so the
    turn is not provably the pending one — the saved answer and the live row
    must both survive instead of the recovery suppressing anything."""
    body = """
const result = _driveCase(
  'r14_marked_distinct_turn',
  { session_id: 'sid-r14d', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [ { role:'user', content:'export', _active_turn_user:true },
    { role:'assistant', content:'Preparing export' } ],
  [ { role:'assistant', content:'Preparing export\\n\\nExport is ready', _live:true } ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = [
        "user:export",
        "assistant:Preparing export",
        "user:go",
        "assistant:Preparing export\n\nExport is ready",
    ]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    # Each prompt appears exactly once: the earlier marked turn keeps its own
    # prompt and the pending prompt is materialized once.
    assert _prompt_count(payload["rows"], "user:export") == 1, payload["rows"]
    assert _prompt_count(payload["rows"], "user:go") == 1, payload["rows"]


def test_marked_no_timestamp_user_previous_answer_control():
    """Control: an earlier settled turn repeating the same words keeps its own
    prompt and answer; the current turn keeps its reconciled segments."""
    body = """
const result = _driveCase(
  'r14_marked_previous_answer',
  { session_id: 'sid-r14e', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] },
  [ { role:'user', content:'go', timestamp:50 },
    { role:'assistant', content:'ok', timestamp:51 },
    { role:'user', content:'go', _active_turn_user:true },
    { role:'assistant', content:'Preparing export' } ],
  [
    { role:'assistant', content:'Preparing export\\n\\nExport is ready',
      _live:true, _liveSegmentSeq:1 },
    { role:'assistant', content:'Tail note', _live:true, _liveSegmentSeq:2 },
  ]
);
console.log(JSON.stringify(result));
assert.deepStrictEqual(result.rows, __EXPECTED__);
"""
    expected = [
        "user:go",
        "assistant:ok",
        "user:go",
        "assistant:Preparing export\n\nExport is ready",
        "assistant:Tail note",
    ]
    payload = _run_payload(body.replace("__EXPECTED__", json.dumps(expected)))
    assert payload["rows"] == expected, payload["rows"]
    assert _prompt_count(payload["rows"]) == 2, payload["rows"]


def test_marked_no_timestamp_user_repeated_recovery_control():
    """Control: running the same recovery chain twice over the SAME inflight
    rows must be idempotent — a second pass may not drop the answer or add a
    copy of any segment."""
    body = """
const BASE = __BASE__;
const INFLIGHT_ROWS = [
  { role:'assistant', content:'Preparing export\\n\\nExport is ready',
    _live:true, _liveSegmentSeq:1 },
  { role:'assistant', content:'Tail note', _live:true, _liveSegmentSeq:2 },
];
function drivePass() {
  const session = { session_id: 'sid-r14f', active_stream_id: 's1',
    pending_started_at: 200, pending_user_message: 'go', messages: [] };
  INFLIGHT[session.session_id] = { streamId: session.active_stream_id };
  let messages = BASE.map(m => ({ ...m }));
  const prepared = _prepareRunningLiveTail(messages, INFLIGHT_ROWS, session);
  if (prepared) messages = _dropCurrentTurnAssistantMessages(messages);
  messages = _mergeInflightTailMessages(messages, INFLIGHT_ROWS);
  return { prepared: prepared,
    rows: messages.map(m => String(m.role) + ':' + String(m.content)) };
}
const first = drivePass();
const second = drivePass();
console.log(JSON.stringify({ first, second }));
assert.deepStrictEqual(second.rows, first.rows);
assert.deepStrictEqual(first.rows, __EXPECTED__);
"""
    expected = [
        "user:go",
        "assistant:Preparing export\n\nExport is ready",
        "assistant:Tail note",
    ]
    payload = _run_payload(
        body.replace("__BASE__", _MARKED_NO_TS_BASE)
            .replace("__EXPECTED__", json.dumps(expected))
    )
    assert payload["first"]["rows"] == expected, payload["first"]
    assert payload["second"]["rows"] == expected, payload["second"]
    assert _prompt_count(payload["second"]["rows"]) == 1, payload["second"]
