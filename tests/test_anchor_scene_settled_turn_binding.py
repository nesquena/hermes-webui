"""Settled Worklog scene must bind to the turn the server says it belongs to.

The `done` handler used to attach the scene to "the last assistant row in the
settled snapshot". A turn the browser did not stream — a background-process
wakeup, a cron delivery, another tab — can be committed between the stream's
final chunk and its `done` event, so position-based selection stamped the
finished turn's scene onto a different turn's answer.

Inferring the owner from client state cannot fix this: the live answer is not in
the transcript yet, so a pre-settle scan lands on the previous completed turn,
and `pending_started_at` is cleared before `done` is emitted. Ownership is only
provable on the server, which knows this turn's checkpoint row. `done` now
carries `anchor_target` and the browser fails closed without it.

These tests pin:
1. the client resolver (`_anchorSceneServerTargetIndex`) accepts only a hint for
   this stream that resolves to exactly one assistant row;
2. a row already owned by another stream is never re-stamped;
3. the server resolver (`_settled_anchor_scene_target`) uses the checkpoint user
   row, not list position, and returns nothing when ownership is unknown.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MESSAGES_JS_PATH = ROOT / "static" / "messages.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

MESSAGES_JS_FUNCTIONS = [
    "_anchorSceneMessageTimestampValue",
    "_anchorSceneUserRowOpensTurn",
    "_anchorSceneServerTargetIndex",
    "_anchorSceneHasOwnedOutcomes",
    "_attachProjectedAnchorSceneToLastAssistant",
]


def _messages_js() -> str:
    assert MESSAGES_JS_PATH.exists(), f"static/messages.js not found at {MESSAGES_JS_PATH}"
    return MESSAGES_JS_PATH.read_text(encoding="utf-8")


def _extract_js_function(js: str, name: str) -> str:
    """Extract a production function without runtime eval/source execution."""
    marker = f"function {name}("
    if marker not in js:
        raise AssertionError(f"JavaScript function {name} is missing from static/messages.js")
    start = js.index(marker)
    brace = js.index("{", start)
    depth = 0
    quote = None
    escaped = False
    line_comment = False
    block_comment = False
    index = brace
    while index < len(js):
        char = js[index]
        next_char = js[index + 1] if index + 1 < len(js) else ""
        if line_comment:
            if char == "\n":
                line_comment = False
            index += 1
            continue
        if block_comment:
            if char == "*" and next_char == "/":
                block_comment = False
                index += 2
                continue
            index += 1
            continue
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char == "/" and next_char == "/":
            line_comment = True
            index += 2
            continue
        if char == "/" and next_char == "*":
            block_comment = True
            index += 2
            continue
        if char in "'\"`":
            quote = char
            index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return js[start : index + 1]
        index += 1
    raise AssertionError(f"JavaScript function {name} did not close")


def _run_node(source: str) -> dict:
    with tempfile.NamedTemporaryFile(
        "w", suffix=".cjs", encoding="utf-8", dir=ROOT, delete=False
    ) as script:
        script.write(source)
        script_path = Path(script.name)
    try:
        result = subprocess.run(
            [NODE, str(script_path)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        script_path.unlink(missing_ok=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr)
    return json.loads(result.stdout.strip())


def _settle_harness(body: str) -> dict:
    production = "\n".join(
        _extract_js_function(_messages_js(), name) for name in MESSAGES_JS_FUNCTIONS
    )
    return _run_node(
        production
        + """
const STREAM_ID = 'stream-live';
var streamId = STREAM_ID;
var _anchorRegistry = {anchor: {}};
var _persisted = [];
var _projectLiveAnchorActivityScene = () => ({
  version: 'activity_scene_v1',
  mode: 'transparent_stream',
  identity: {},
  lifecycle: {status: 'running', started_at: 100},
  activity_rows: [{role: 'tool', kind: 'tool_call'}],
});
var _completeSettledAnchorSceneForTurn = (messages, index, base) => ({
  ...base,
  final_message_ref: null,
});
var _persistSettledAnchorScene = (message, scene, index) => {
  _persisted.push({index: index, content: String(message.content || '')});
};
var _anchorSceneHasWorklogWorthyRows = () => true;
const results = {};
"""
        + body
        + """
console.log(JSON.stringify(results));
"""
    )


TWO_TURNS_JS = """
const u1 = {role: 'user', content: 'first prompt', timestamp: 1000.1};
const a1 = {role: 'assistant', content: 'first answer', timestamp: 1000.9};
const u2 = {role: 'user', content: 'second prompt', timestamp: 1010.5};
const a2 = {role: 'assistant', content: 'second answer', timestamp: 1012.0};
const messages = [u1, a1, u2, a2];
"""


def test_hint_binds_this_turns_answer_not_the_newest_row() -> None:
    """The server names the row; an interleaved newer turn must not win."""
    result = _settle_harness(
        TWO_TURNS_JS
        + """
const hint = {stream_id: STREAM_ID, user_message_index: 2, assistant_message_index: 1,
              assistant_timestamp: a1.timestamp, message_count: messages.length};
results.index = _anchorSceneServerTargetIndex(messages, hint, STREAM_ID);
results.newestRowIndex = messages.length - 1;
"""
    )
    assert result["index"] == 1
    assert result["index"] != result["newestRowIndex"]


def test_hint_for_another_stream_is_refused() -> None:
    result = _settle_harness(
        TWO_TURNS_JS
        + """
const hint = {stream_id: 'stream-other', assistant_message_index: 3,
              assistant_timestamp: a2.timestamp, message_count: messages.length};
results.foreign = _anchorSceneServerTargetIndex(messages, hint, STREAM_ID);
results.missingStream = _anchorSceneServerTargetIndex(messages, {assistant_message_index: 3}, STREAM_ID);
results.noHint = _anchorSceneServerTargetIndex(messages, null, STREAM_ID);
"""
    )
    assert result["foreign"] == -1
    assert result["missingStream"] == -1
    assert result["noHint"] == -1


def test_index_fallback_refuses_a_conflicting_timestamp() -> None:
    """A candidate carrying another timestamp belongs to another turn."""
    result = _settle_harness(
        TWO_TURNS_JS
        + """
const rewritten = messages.map(m => ({...m}));
rewritten[3].timestamp = 9999.0;   // timestamp lookup misses: conflicting row at that index
const hint = {stream_id: STREAM_ID, assistant_message_index: 3, assistant_timestamp: 1012.0,
              message_count: messages.length};
results.conflict = _anchorSceneServerTargetIndex(rewritten, hint, STREAM_ID);

const merged = [{role: 'user', content: 'older', timestamp: 900.1}, ...rewritten];
results.mergedPayload = _anchorSceneServerTargetIndex(merged, hint, STREAM_ID);

// A rewritten/absent timestamp on BOTH sides may still use the exact payload index.
const noTs = messages.map(m => ({...m}));
delete noTs[3].timestamp;
const noTsHint = {stream_id: STREAM_ID, assistant_message_index: 3, message_count: noTs.length};
results.missingTs = _anchorSceneServerTargetIndex(noTs, noTsHint, STREAM_ID);

// Non-numeric hint fields are not addressable (Number(null) === 0 is a trap),
// exercised with an ASSISTANT at index 0 so a broken typeof check would pass.
const assistantFirst = [{role: 'assistant', content: 'first', timestamp: 20.0},
                        {role: 'user', content: 'later', timestamp: 21.0}];
results.nullIndex = _anchorSceneServerTargetIndex(
  assistantFirst, {stream_id: STREAM_ID, assistant_message_index: null, message_count: 2}, STREAM_ID);
results.stringIndex = _anchorSceneServerTargetIndex(
  assistantFirst, {stream_id: STREAM_ID, assistant_message_index: '0', message_count: 2}, STREAM_ID);
results.nullCount = _anchorSceneServerTargetIndex(
  assistantFirst, {stream_id: STREAM_ID, assistant_message_index: 0, message_count: null}, STREAM_ID);
results.realIndex = _anchorSceneServerTargetIndex(
  assistantFirst, {stream_id: STREAM_ID, assistant_message_index: 0, message_count: 2}, STREAM_ID);
"""
    )
    assert result["conflict"] == -1
    assert result["mergedPayload"] == -1
    assert result["missingTs"] == 3
    assert result["nullIndex"] == -1
    assert result["stringIndex"] == -1
    assert result["nullCount"] == -1
    assert result["realIndex"] == 0


def test_hint_pointing_at_a_non_assistant_row_is_refused() -> None:
    result = _settle_harness(
        TWO_TURNS_JS
        + """
const hint = {stream_id: STREAM_ID, assistant_message_index: 2, assistant_timestamp: 777.0,
              message_count: messages.length};
results.index = _anchorSceneServerTargetIndex(messages, hint, STREAM_ID);
"""
    )
    assert result["index"] == -1


def test_attach_refuses_a_row_owned_by_another_stream() -> None:
    result = _settle_harness(
        """
const user = {role: 'user', content: 'wakeup', timestamp: 1010.1};
const foreign = {role: 'assistant', content: 'other turn answer', timestamp: 1010.9,
                 _anchor_stream_id: 'stream-other'};
const messages = [user, foreign];
results.attached = _attachProjectedAnchorSceneToLastAssistant(messages, foreign, 1);
results.stamped = foreign._anchor_activity_scene !== undefined;
results.persisted = _persisted.length;
"""
    )
    assert result["attached"] is False
    assert result["stamped"] is False
    assert result["persisted"] == 0


def test_attach_still_settles_its_own_or_unowned_row() -> None:
    result = _settle_harness(
        """
const user = {role: 'user', content: 'prompt', timestamp: 1000.1};
const owned = {role: 'assistant', content: 'mine', timestamp: 1000.9, _anchor_stream_id: 'stream-live'};
const unowned = {role: 'assistant', content: 'fresh', timestamp: 1001.9};
results.ownedAttached = _attachProjectedAnchorSceneToLastAssistant([user, owned], owned, 1);
const afterOwned = _persisted.length;
results.unownedAttached = _attachProjectedAnchorSceneToLastAssistant([user, unowned], unowned, 1);
results.ownedPersisted = afterOwned;
results.totalPersisted = _persisted.length;
"""
    )
    assert result["ownedAttached"] is True
    assert result["unownedAttached"] is True
    assert result["ownedPersisted"] == 1
    assert result["totalPersisted"] == 2


def test_done_handler_consumes_the_server_target() -> None:
    """Wiring guard: the done path must not fall back to positional selection."""
    js = _messages_js()
    assert "_anchorSceneServerTargetIndex(S.messages,d.anchor_target," in js
    assert "_attachProjectedAnchorSceneToLastAssistant(S.messages,S.messages[_settledAnchorTargetIndex]" in js
    done_body = js[
        js.index("S.activeStreamId=null;") : js.index("const hasMessageToolMetadata=")
    ]
    assert "d.anchor_target" in done_body
    assert "_attachProjectedAnchorSceneToLastAssistant(S.messages);" not in done_body


# ── server-side owner resolution ──────────────────────────────────────────


def _turn_row(content: str, timestamp: float, token: str) -> dict:
    return {"role": "user", "content": content, "timestamp": timestamp, "_active_turn_token": token}


def _assistant_row(content: str, timestamp: float) -> dict:
    return {"role": "assistant", "content": content, "timestamp": timestamp}


def _streaming_module():
    pytest.importorskip("api.streaming")
    from api import streaming

    return streaming


def test_server_target_uses_the_active_turn_checkpoint() -> None:
    streaming = _streaming_module()
    messages = [
        _turn_row("first prompt", 1000.1, "stream-old:1000.1"),
        _assistant_row("first answer", 1000.9),
        _turn_row("second prompt", 1010.5, "stream-new:1010.5"),
        _assistant_row("second answer interim", 1011.0),
        _assistant_row("second answer", 1012.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-new:1010.5"}, "stream-new"
    )
    assert target is not None
    assert target["stream_id"] == "stream-new"
    assert target["user_message_index"] == 2
    assert target["assistant_message_index"] == 4
    assert target["assistant_timestamp"] == 1012.0
    assert target["message_count"] == len(messages)


def test_server_target_without_a_checkpoint_is_none() -> None:
    streaming = _streaming_module()
    messages = [
        _turn_row("first prompt", 1000.1, "stream-old:1000.1"),
        _assistant_row("first answer", 1000.9),
    ]
    assert streaming._settled_anchor_scene_target(messages, {"token": "stream-unknown:1"}, "s") is None
    assert streaming._settled_anchor_scene_target(messages, {}, "s") is None
    assert streaming._settled_anchor_scene_target(messages, None, "s") is None


def test_server_target_without_a_turn_answer_is_none() -> None:
    streaming = _streaming_module()
    messages = [_turn_row("prompt still running", 1000.1, "stream-x:1000.1")]
    assert streaming._settled_anchor_scene_target(messages, {"token": "stream-x:1000.1"}, "s") is None


def test_server_target_ignores_a_mid_turn_compaction_marker() -> None:
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-c:1000.1"),
        _assistant_row("before compaction", 1001.0),
        {"role": "user", "content": "[CONTEXT COMPACTION] previous turns summarized", "timestamp": 1001.5},
        _assistant_row("after compaction", 1002.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-c:1000.1"}, "stream-c"
    )
    assert target is not None
    assert target["assistant_message_index"] == 3
    assert target["assistant_timestamp"] == 1002.0


def test_server_target_skips_a_mid_turn_steer_row() -> None:
    """A /steer instruction is a user row inside the turn, not a boundary."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-s:1000.1"),
        _assistant_row("interim answer", 1001.0),
        {"role": "user", "content": "actually do X instead", "timestamp": 1001.5, "display_kind": "steer"},
        _assistant_row("final answer", 1002.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-s:1000.1"}, "stream-s"
    )
    assert target is not None
    assert target["assistant_message_index"] == 3
    assert target["assistant_timestamp"] == 1002.0


def test_server_target_stops_at_the_next_real_turn() -> None:
    """Skipping in-turn rows must not carry the scan into the next turn."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-t:1000.1"),
        _assistant_row("interim answer", 1001.0),
        {"role": "user", "content": "steer here", "timestamp": 1001.5, "display_kind": "steer"},
        _assistant_row("final answer", 1002.0),
        {"role": "user", "content": "next turn prompt", "timestamp": 1010.0, "_active_turn_token": "stream-u:1010.0"},
        _assistant_row("next turn answer", 1011.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-t:1000.1"}, "stream-t"
    )
    assert target is not None
    assert target["assistant_message_index"] == 3
    assert target["assistant_timestamp"] == 1002.0


def test_server_target_skips_scaffolding_prompts() -> None:
    """Agent scaffolding prompts are user rows, not turn boundaries."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-d:1000.1"),
        _assistant_row("interim answer", 1001.0),
        {"role": "user", "content": "verification nudge", "timestamp": 1001.2, "_verification_stop_synthetic": True},
        {"role": "user", "content": streaming._MAX_ITERATION_SUMMARY_REQUEST, "timestamp": 1001.4},
        {"role": "assistant", "content": "final answer", "timestamp": 1002.0},
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-d:1000.1"}, "stream-d"
    )
    assert target is not None
    assert target["assistant_message_index"] == 4


def test_server_target_skips_an_untokened_compaction_carrier() -> None:
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-k:1000.1"),
        _assistant_row("interim answer", 1001.0),
        {"role": "user", "content": "[CONTEXT SUMMARY]: prior work summarised", "timestamp": 1001.5},
        _assistant_row("final answer", 1002.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-k:1000.1"}, "stream-k"
    )
    assert target is not None
    assert target["assistant_message_index"] == 3


def test_server_target_breaks_on_a_merged_carrier_with_a_foreign_token() -> None:
    """A carrier stamped with another turn's token wraps a LATER real prompt."""
    streaming = _streaming_module()
    carrier = {
        "role": "user",
        "content": "[END OF PRIOR CONTEXT \u2014 COMPACTION SUMMARY BELOW]\n[next prompt]",
        "timestamp": 1010.0,
        "_active_turn_token": "stream-next:1010.0",
    }
    messages = [
        _turn_row("prompt", 1000.1, "stream-m:1000.1"),
        _assistant_row("final answer", 1001.0),
        carrier,
        _assistant_row("next turn answer", 1011.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-m:1000.1"}, "stream-m"
    )
    assert target is not None
    assert target["assistant_message_index"] == 1


def test_server_target_breaks_on_an_untokened_merged_carrier() -> None:
    """The merged carrier opens the NEXT turn even without a token (old sessions)."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-u2:1000.1"),
        _assistant_row("my answer", 1001.0),
        {
            "role": "user",
            "content": "[END OF PRIOR CONTEXT \u2014 COMPACTION SUMMARY BELOW]\n[next prompt]",
            "timestamp": 1010.0,
        },
        _assistant_row("next turn answer", 1011.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-u2:1000.1"}, "stream-u2"
    )
    assert target is not None
    assert target["assistant_message_index"] == 1


def test_server_target_breaks_on_a_foreign_token_even_behind_a_marker_prefix() -> None:
    """A later turn whose prompt starts with a marker prefix is still a boundary."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-v:1000.1"),
        _assistant_row("my answer", 1001.0),
        {
            "role": "user",
            "content": "[CONTEXT COMPACTION] but this is actually the next prompt",
            "timestamp": 1010.0,
            "_active_turn_token": "stream-w:1010.0",
        },
        _assistant_row("next turn answer", 1011.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-v:1000.1"}, "stream-v"
    )
    assert target is not None
    assert target["assistant_message_index"] == 1


def test_server_target_reports_the_ts_only_timestamp() -> None:
    """Settlement may stamp `_ts` without `timestamp`; the client matches both."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-ts:1000.1"),
        {"role": "assistant", "content": "final answer", "_ts": 1002.5},
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-ts:1000.1"}, "stream-ts"
    )
    assert target is not None
    assert target["assistant_timestamp"] == 1002.5


def test_gateway_canonical_rows_fail_closed_without_an_admission_identity() -> None:
    """display_history() rows carry no admission id, so the owner stays unproved.

    The Gateway keeps its own row timestamps (``prompt.submit`` receives only
    session_id/input_id/text) and the projected rows expose no ``input_id``, so
    neither text nor timestamp can prove ownership. Stamping one of them would
    let a later identical turn ("continue") capture this turn's Worklog; the
    correct behaviour is to leave the target unset.
    """
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target

    identity = {"token": "stream-c:1000.1", "timestamp": 1000.1}
    canonical_rows = [
        {"role": "user", "content": "gateway prompt", "timestamp": 1000.1},
        {"role": "assistant", "content": "gateway answer", "timestamp": 1002.0},
    ]
    assert _gateway_done_anchor_target({"messages": canonical_rows}, identity, "stream-c") is None
    # Identical text in a later turn is exactly the shape text matching would
    # have mis-attributed; it must not produce a target either.
    later_rows = canonical_rows + [
        {"role": "user", "content": "gateway prompt", "timestamp": 1010.0},
        {"role": "assistant", "content": "later answer", "timestamp": 1011.0},
    ]
    assert _gateway_done_anchor_target({"messages": later_rows}, identity, "stream-c") is None


def test_gateway_canonical_persisted_turn_resolves_despite_mismatched_timestamps() -> None:
    """Gateway row_ids prove the owner even when WebUI and Gateway clocks differ."""
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target

    # WebUI local pending_started_at (1000.1) never reaches prompt.submit;
    # Gateway records its own timestamps (2000.5 / 2003.2) and durable row_ids.
    identity = {"token": "stream-c:1000.1", "timestamp": 1000.1}
    canonical_rows = [
        {"role": "user", "content": "continue", "row_id": 10, "timestamp": 2000.5},
        {"role": "assistant", "content": "first answer", "row_id": 11, "timestamp": 2003.2},
    ]
    persisted_turn = {
        "row_ids": [10, 11],
        "complete": True,
        "user_row_id": 10,
        "final_assistant_row_id": 11,
        "user_row_ids": [10],
    }
    target = _gateway_done_anchor_target(
        {"messages": canonical_rows},
        identity,
        "stream-c",
        persisted_turn=persisted_turn,
    )
    assert target == {
        "stream_id": "stream-c",
        "user_message_index": 0,
        "assistant_message_index": 1,
        "assistant_timestamp": 2003.2,
        "message_count": 2,
    }


def test_gateway_canonical_persisted_turn_ignores_later_identical_prompt_turn() -> None:
    """A later identical turn committed before session.resume cannot steal this scene."""
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target

    identity = {"token": "stream-c:1000.1", "timestamp": 1000.1}
    rows = [
        {"role": "user", "content": "continue", "row_id": 10, "timestamp": 2000.5},
        {"role": "assistant", "content": "first answer", "row_id": 11, "timestamp": 2003.2},
        {"role": "user", "content": "continue", "row_id": 12, "timestamp": 2010.0},
        {"role": "assistant", "content": "second answer", "row_id": 13, "timestamp": 2012.0},
    ]
    persisted_turn = {
        "row_ids": [10, 11],
        "complete": True,
        "user_row_id": 10,
        "final_assistant_row_id": 11,
    }
    target = _gateway_done_anchor_target(
        {"messages": rows},
        identity,
        "stream-c",
        persisted_turn=persisted_turn,
    )
    assert target is not None
    assert target["user_message_index"] == 0
    assert target["assistant_message_index"] == 1
    assert target["assistant_timestamp"] == 2003.2
    assert target["message_count"] == 4


def test_gateway_canonical_persisted_turn_uses_row_ids_when_final_id_absent() -> None:
    """When final_assistant_row_id is absent, only rows in persisted_turn.row_ids qualify."""
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target

    rows = [
        {"role": "user", "content": "go", "row_id": 10, "timestamp": 2000.0},
        {"role": "assistant", "content": "interim", "row_id": 11, "timestamp": 2001.0},
        {"role": "user", "content": "steer", "row_id": 12, "display_kind": "steer", "timestamp": 2002.0},
        {"role": "assistant", "content": "steered answer", "row_id": 13, "timestamp": 2003.0},
        {"role": "user", "content": "go", "row_id": 14, "timestamp": 2010.0},
        {"role": "assistant", "content": "foreign answer", "row_id": 15, "timestamp": 2011.0},
    ]
    persisted_turn = {
        "row_ids": [10, 11, 12, 13],
        "complete": False,
        "user_row_id": 10,
    }
    target = _gateway_done_anchor_target(
        {"messages": rows},
        {"token": "stream-s:1000.0"},
        "stream-s",
        persisted_turn=persisted_turn,
    )
    assert target is not None
    assert target["user_message_index"] == 0
    assert target["assistant_message_index"] == 3
    assert target["assistant_timestamp"] == 2003.0


def test_gateway_canonical_persisted_turn_fails_closed_on_unprovable_row_ids() -> None:
    """Missing, duplicated, non-int, wrong-role, or inverted row_ids must fail closed."""
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target

    identity = {"token": "stream-bad:1000.0"}
    valid_rows = [
        {"role": "user", "content": "q", "row_id": 10, "timestamp": 2000.0},
        {"role": "assistant", "content": "a", "row_id": 11, "timestamp": 2001.0},
    ]
    # Rows without row_id
    no_id_rows = [
        {"role": "user", "content": "q", "timestamp": 2000.0},
        {"role": "assistant", "content": "a", "timestamp": 2001.0},
    ]
    assert _gateway_done_anchor_target(
        {"messages": no_id_rows}, identity, "stream-bad",
        persisted_turn={"user_row_id": 10, "final_assistant_row_id": 11, "row_ids": [10, 11]},
    ) is None
    # Duplicate assistant row_id
    dup_rows = valid_rows + [{"role": "assistant", "content": "dup", "row_id": 11, "timestamp": 2002.0}]
    assert _gateway_done_anchor_target(
        {"messages": dup_rows}, identity, "stream-bad",
        persisted_turn={"user_row_id": 10, "final_assistant_row_id": 11, "row_ids": [10, 11]},
    ) is None
    # final_assistant_row_id pointing at a user row
    assert _gateway_done_anchor_target(
        {"messages": valid_rows}, identity, "stream-bad",
        persisted_turn={"user_row_id": 10, "final_assistant_row_id": 10, "row_ids": [10, 11]},
    ) is None
    # bool is not a valid row_id
    assert _gateway_done_anchor_target(
        {"messages": [{"role": "user", "content": "q", "row_id": 1}, {"role": "assistant", "content": "a", "row_id": 1}]},
        identity, "stream-bad",
        persisted_turn={"user_row_id": True, "final_assistant_row_id": True, "row_ids": [True]},
    ) is None
    # Inverted ordering (user_row_id after final_assistant_row_id)
    inverted_rows = [
        {"role": "assistant", "content": "a", "row_id": 11, "timestamp": 2001.0},
        {"role": "user", "content": "q", "row_id": 10, "timestamp": 2000.0},
    ]
    assert _gateway_done_anchor_target(
        {"messages": inverted_rows}, identity, "stream-bad",
        persisted_turn={"user_row_id": 10, "final_assistant_row_id": 11, "row_ids": [10, 11]},
    ) is None


@pytest.mark.parametrize("with_receipt", [True, False])
def test_gateway_canonical_stream_done_event_wires_persisted_turn_anchor_target(
    tmp_path, monkeypatch, with_receipt: bool
) -> None:
    """End-to-end wiring from run_session() canonical_snapshot to done.anchor_target."""
    from collections import OrderedDict
    from types import SimpleNamespace

    pytest.importorskip("api.gateway_chat")
    import api.gateway_chat as gateway_chat
    import api.gateway_sessions as gateway_sessions
    import api.models as models
    import api.streaming as streaming
    from api.config import STREAMS

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setattr(gateway_chat, "gateway_supports_approval", lambda *a, **k: True)
    monkeypatch.setattr(streaming, "_load_webui_prefill_context", lambda cfg: {"status": "not_configured", "messages": []})
    monkeypatch.setattr(streaming, "_prefill_messages_with_webui_context", lambda *a, **k: [])
    monkeypatch.setattr(gateway_sessions, "configured", lambda *_a, **_k: True)

    canonical_snapshot = {
        "session_id": "gw-canonical-e2e",
        "messages": [
            {"role": "user", "content": "continue", "row_id": 20, "timestamp": 5000.5},
            {"role": "assistant", "content": "turn 1 answer", "row_id": 21, "timestamp": 5002.5},
            {"role": "user", "content": "continue", "row_id": 22, "timestamp": 5010.0},
            {"role": "assistant", "content": "turn 2 answer", "row_id": 23, "timestamp": 5012.0},
        ],
        "display_messages": [
            {"role": "user", "text": "continue", "row_id": 20, "timestamp": 5000.5},
            {"role": "assistant", "text": "turn 1 answer", "row_id": 21, "timestamp": 5002.5},
            {"role": "user", "text": "continue", "row_id": 22, "timestamp": 5010.0},
            {"role": "assistant", "text": "turn 2 answer", "row_id": 23, "timestamp": 5012.0},
        ],
        "info": {"model": "gw-model", "provider": "gw-provider"},
    }
    if with_receipt:
        canonical_snapshot["persisted_turn"] = {
            "row_ids": [20, 21],
            "complete": True,
            "user_row_id": 20,
            "final_assistant_row_id": 21,
        }

    monkeypatch.setattr(
        gateway_sessions,
        "run_session",
        lambda *_a, **_k: ("turn 1 answer", {"input_tokens": 1, "output_tokens": 2}, canonical_snapshot),
    )
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_API_KEY", "fixture-key")

    session = models.new_session()
    stream_id = f"gw-e2e-{with_receipt}"
    session.active_stream_id = stream_id
    session.pending_user_message = "continue"
    # Intentionally distinct from Gateway's 5000.5 row timestamp
    session.pending_started_at = 1000.1
    session.save()
    events = []
    STREAMS[stream_id] = SimpleNamespace(put_nowait=events.append)
    try:
        gateway_chat._run_gateway_chat_streaming(
            session.session_id, "continue", "gw-model", str(tmp_path), stream_id, []
        )
    finally:
        STREAMS.pop(stream_id, None)

    done_events = [payload for kind, payload in events if kind == "done"]
    assert len(done_events) == 1
    target = done_events[0].get("anchor_target")
    done_msgs = done_events[0]["session"]["messages"]
    if with_receipt:
        assert target == {
            "stream_id": stream_id,
            "user_message_index": 0,
            "assistant_message_index": 1,
            "assistant_timestamp": 5002.5,
            "message_count": 4,
        }
        assert streaming.resolve_settled_anchor_scene_target_for_window(
            session.session_id, stream_id, done_msgs, message_offset=0
        ) == target
    else:
        assert target is None
        assert streaming.resolve_settled_anchor_scene_target_for_window(
            session.session_id, stream_id, done_msgs, message_offset=0
        ) is None


def test_gateway_target_survives_public_projection_stripping_the_token() -> None:
    """The gateway emits a real target only when it resolves before projecting."""
    pytest.importorskip("api.gateway_chat")
    from api.gateway_chat import _gateway_done_anchor_target
    from api.helpers import public_session_projection

    raw = {
        "session_id": "sid-gateway",
        "messages": [
            _turn_row("gateway prompt", 1000.1, "stream-g:1000.1"),
            _assistant_row("gateway answer", 1002.0),
        ],
    }
    projected = public_session_projection(raw)
    # The trap this test documents: the public projection drops the only proof
    # of turn ownership, so a post-projection resolve can never find the turn.
    assert projected["messages"]
    assert all("_active_turn_token" not in row for row in projected["messages"])
    # Row order and count survive projection, so the pre-projection index still
    # addresses the same row on the client.
    assert len(projected["messages"]) == len(raw["messages"])

    target = _gateway_done_anchor_target(raw, {"token": "stream-g:1000.1"}, "stream-g")
    assert target is not None
    assert target["stream_id"] == "stream-g"
    assert target["assistant_message_index"] == 1
    assert _gateway_done_anchor_target(projected, {"token": "stream-g:1000.1"}, "stream-g") is None


def test_server_target_survives_a_steer_before_any_answer() -> None:
    """Pre-fix this returned None (the steer looked like the next turn)."""
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-y:1000.1"),
        {"role": "user", "content": "use staging please", "timestamp": 1000.5, "display_kind": "steer"},
        _assistant_row("final answer", 1002.0),
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-y:1000.1"}, "stream-y"
    )
    assert target is not None
    assert target["assistant_message_index"] == 2


def test_attach_with_persist_false_stamps_but_does_not_save() -> None:
    """Error/cancel/recovery paths keep the live fold but must not POST."""
    result = _settle_harness(
        """
const user = {role: 'user', content: 'prompt', timestamp: 1000.1};
const asst = {role: 'assistant', content: 'partial answer', timestamp: 1000.9};
const messages = [user, asst];
results.attached = _attachProjectedAnchorSceneToLastAssistant(messages, asst, 1, {persist:false});
results.stamped = asst._anchor_activity_scene !== undefined;
results.persisted = _persisted.length;
"""
    )
    assert result["attached"] is True
    assert result["stamped"] is True
    assert result["persisted"] == 0


def test_only_the_done_path_persists_the_scene() -> None:
    """Every persisting settle call site must be gated by _anchorSceneServerTargetIndex."""
    js = _messages_js()
    marker = "_attachProjectedAnchorSceneToLastAssistant("
    offenders = []
    proven_calls = []
    sites = 0
    start = 0
    proven_vars = (
        "_settledAnchorTargetIndex",
        "_errAnchorTargetIndex",
        "_restoredAnchorTargetIndex",
    )
    while True:
        idx = js.find(marker, start)
        if idx < 0:
            break
        if js[:idx].rstrip().endswith("function"):
            start = idx + len(marker)
            continue
        end = js.index(");", idx)
        call = js[idx : end + 2]
        sites += 1
        if any(var in call for var in proven_vars):
            proven_calls.append(call)
        elif "{persist:false}" not in call:
            offenders.append(call[:120])
        start = end + 2
    assert sites == 11, sites  # 3 server-proven (done, apperror, restore) + 7 render-only + apperror retry
    assert offenders == [], offenders
    assert len(proven_calls) == 3, proven_calls
    for call in proven_calls:
        assert "{persist:false}" not in call
    assert "_attachProjectedAnchorSceneToLastAssistant(S.messages,S.messages[_settledAnchorTargetIndex]" in js
    assert "_attachProjectedAnchorSceneToLastAssistant(_nextMsgs3018,_nextMsgs3018[_errAnchorTargetIndex]" in js
    assert "_attachProjectedAnchorSceneToLastAssistant(S.messages,S.messages[_restoredAnchorTargetIndex]" in js
    assert "_anchorSceneServerTargetIndex(_nextMsgs3018,d.anchor_target,streamId)" in js
    assert "_anchorSceneServerTargetIndex(S.messages,data&&data.anchor_target,streamId)" in js
    assert "&stream_id=${encodeURIComponent(streamId)}" in js


def test_client_turn_start_scan_skips_control_rows() -> None:
    result = _settle_harness(
        """
const u1 = {role: 'user', content: 'first prompt', timestamp: 900.0};
const a1 = {role: 'assistant', content: 'first answer', timestamp: 900.5};
const steer = {role: 'user', content: 'use staging', timestamp: 1000.5, display_kind: 'steer'};
const synthetic = {role: 'user', content: 'verify', timestamp: 1001.0, _verification_stop_synthetic: true};
const marker = {role: 'user', content: '[CONTEXT COMPACTION] summarized', timestamp: 1001.5};
const final = {role: 'assistant', content: 'final answer', timestamp: 1002.0};
results.steerOpens = _anchorSceneUserRowOpensTurn(steer);
results.syntheticOpens = _anchorSceneUserRowOpensTurn(synthetic);
results.markerOpens = _anchorSceneUserRowOpensTurn(marker);
results.asstOpens = _anchorSceneUserRowOpensTurn(final);
results.userOpens = _anchorSceneUserRowOpensTurn(u1);
// The settled-scene turn start must reach past all three control rows.
results.turnStart = (function(){
  let turnStart = -1;
  for (let idx = 4; idx >= 0; idx -= 1) {
    if (!_anchorSceneUserRowOpensTurn([u1, a1, steer, synthetic, marker, final][idx])) continue;
    turnStart = idx; break;
  }
  return turnStart;
})();
"""
    )
    assert result["steerOpens"] is False
    assert result["syntheticOpens"] is False
    assert result["markerOpens"] is False
    assert result["asstOpens"] is False
    assert result["userOpens"] is True
    assert result["turnStart"] == 0
    js = _messages_js()
    for fn in ("_completeSettledAnchorSceneForTurn", "_settledAnchorRetryOwnerKey"):
        assert "_anchorSceneUserRowOpensTurn(" in _extract_js_function(js, fn), fn


def test_routes_refuse_an_unprovable_anchor_scene_target() -> None:
    """An index-only hit with no final answer is a guess, not ownership."""
    pytest.importorskip("api.routes")
    from api.routes import _anchor_scene_candidate_matches_scene

    candidate = {"role": "assistant", "content": "some other turn's answer", "timestamp": 1.0}
    assert _anchor_scene_candidate_matches_scene(candidate, {"final_answer": ""}) is False
    assert _anchor_scene_candidate_matches_scene(candidate, {}) is False
    assert (
        _anchor_scene_candidate_matches_scene(
            {"role": "assistant", "content": "the same answer", "timestamp": 2.0},
            {"final_answer": "the same answer"},
        )
        is True
    )


def test_routes_refuse_to_replace_another_streams_scene(tmp_path, monkeypatch) -> None:
    """Cross-stream overwrite is refused on disk; a same-stream retry is allowed."""
    import copy
    from collections import OrderedDict
    from types import SimpleNamespace

    pytest.importorskip("api.routes")
    import api.models as models
    import api.routes as routes
    from api.models import Session

    directory = tmp_path / "sessions"
    directory.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", directory)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", directory / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setattr(routes, "SESSION_DIR", directory)
    monkeypatch.setattr(routes, "SESSIONS", models.SESSIONS)
    captured = {}
    monkeypatch.setattr(
        routes, "j",
        lambda handler, payload, status=200, **kw: captured.update(status=status, payload=payload) or True,
    )
    monkeypatch.setattr(
        routes, "bad",
        lambda handler, error, status=400, **kw: captured.update(status=status, error=error) or True,
    )

    messages = [
        {"role": "user", "content": "question", "timestamp": 1.0},
        {"role": "assistant", "content": "final answer", "timestamp": 2.0},
    ]
    session = Session(
        session_id="sid-cross-stream",
        messages=copy.deepcopy(messages),
        context_messages=copy.deepcopy(messages),
    )
    session.save(skip_index=True)
    scene = {
        "version": "activity_scene_v1",
        "mode": "compact_worklog",
        "activity_rows": [{"role": "tool", "text": "ran a tool"}],
        "final_answer": "final answer",
    }
    body = {
        "session_id": "sid-cross-stream",
        "stream_id": "stream-A",
        "message_index": 1,
        "scene": scene,
    }

    assert routes._handle_session_anchor_scene(SimpleNamespace(), dict(body)) is True
    assert captured["status"] == 200
    # Same stream re-posts (persist-key reset, reload) keep working.
    assert routes._handle_session_anchor_scene(SimpleNamespace(), dict(body)) is True
    assert captured["status"] == 200
    stored = Session.load("sid-cross-stream")
    before = dict(getattr(stored, "anchor_activity_scenes", {}) or {})
    # Another stream cannot capture this row.
    assert routes._handle_session_anchor_scene(
        SimpleNamespace(), dict(body, stream_id="stream-B")
    ) is True
    assert captured["status"] == 409
    after = dict(getattr(Session.load("sid-cross-stream"), "anchor_activity_scenes", {}) or {})
    assert after == before
    assert all((record or {}).get("stream_id") == "stream-A" for record in after.values())


def test_anchor_target_resolution_failure_degrades_to_none(monkeypatch) -> None:
    """A resolve error must not take the terminal event down with it."""
    streaming = _streaming_module()

    def _boom(*args, **kwargs):
        raise RuntimeError("resolver exploded")

    monkeypatch.setattr(streaming, "_settled_anchor_scene_target", _boom)
    assert streaming._settled_anchor_scene_target_or_none(
        [{"role": "user", "content": "q", "timestamp": 1.0}], {"token": "s:1"}, "s"
    ) is None


def test_server_target_ignores_an_empty_string_ts() -> None:
    streaming = _streaming_module()
    messages = [
        _turn_row("prompt", 1000.1, "stream-e:1000.1"),
        {"role": "assistant", "content": "final answer", "_ts": "", "timestamp": 1002.5},
    ]
    target = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-e:1000.1"}, "stream-e"
    )
    assert target is not None
    assert target["assistant_timestamp"] == 1002.5


def test_hint_disambiguates_same_second_partial_and_error_by_exact_index() -> None:
    """Error settlement appends _partial and _error within one integer second."""
    result = _settle_harness(
        """
const u1 = {role: 'user', content: 'run work', timestamp: 1700000000};
const partial = {role: 'assistant', content: 'working...', _partial: true, timestamp: 1700000000};
const errRow = {role: 'assistant', content: '**Error:** boom', _error: true, timestamp: 1700000000};
const messages = [u1, partial, errRow];
const hint = {
  stream_id: STREAM_ID,
  user_message_index: 0,
  assistant_message_index: 2,
  assistant_timestamp: 1700000000,
  message_count: 3,
};
results.exact = _anchorSceneServerTargetIndex(messages, hint, STREAM_ID);
// Shifted/merged payload with colliding timestamps must still fail closed.
results.shifted = _anchorSceneServerTargetIndex(
  [{role: 'user', content: 'older', timestamp: 1699999900}, ...messages], hint, STREAM_ID
);
// Candidate at hint index with a different timestamp must still fail closed.
const wrongAtIndex = [u1, partial, {...errRow, timestamp: 1700000999}, {role: 'assistant', content: 'dup', timestamp: 1700000000}];
results.wrongTs = _anchorSceneServerTargetIndex(
  wrongAtIndex, {...hint, message_count: wrongAtIndex.length}, STREAM_ID
);
"""
    )
    assert result["exact"] == 2
    assert result["shifted"] == -1
    assert result["wrongTs"] == -1


def test_gateway_terminal_error_emits_and_records_proven_anchor_target(tmp_path, monkeypatch) -> None:
    """_settle_gateway_terminal_error proves its error row and records it for recovery."""
    from collections import OrderedDict

    pytest.importorskip("api.gateway_chat")
    import api.gateway_chat as gateway_chat
    import api.models as models
    import api.streaming as streaming
    from api.config import STREAM_PARTIAL_TEXT, STREAMS_LOCK

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())

    session = models.new_session()
    stream_id = "stream-gw-term-err"
    session.active_stream_id = stream_id
    session.pending_user_message = "exercise terminal error"
    session.pending_started_at = 1700000100.25
    session.save()

    with STREAMS_LOCK:
        STREAM_PARTIAL_TEXT[stream_id] = "Investigating before failure..."
    try:
        payload = gateway_chat._settle_gateway_terminal_error(
            session.session_id,
            stream_id,
            str(tmp_path),
            "test-model",
            "test-provider",
            "Simulated terminal failure",
        )
    finally:
        with STREAMS_LOCK:
            STREAM_PARTIAL_TEXT.pop(stream_id, None)

    assert payload is not None
    msgs = payload["session"]["messages"]
    assert msgs[-1]["role"] == "assistant"
    assert msgs[-1].get("_error") is True
    target = payload.get("anchor_target")
    assert target is not None
    assert target["stream_id"] == stream_id
    assert target["assistant_message_index"] == len(msgs) - 1
    assert target["message_count"] == len(msgs)

    # The recorded target must resolve identically for missing-terminal recovery.
    recovered = streaming.resolve_settled_anchor_scene_target_for_window(
        session.session_id, stream_id, msgs, message_offset=0
    )
    assert recovered == target

    # And the browser selector must accept it even when _partial and _error share an int second.
    client_res = _settle_harness(
        f"const messages = {json.dumps(msgs)};\n"
        f"const hint = {json.dumps(target)};\n"
        f"results.index = _anchorSceneServerTargetIndex(messages, hint, {json.dumps(stream_id)});\n"
    )
    assert client_res["index"] == len(msgs) - 1


def test_session_get_returns_windowed_settled_anchor_target_for_stream(tmp_path, monkeypatch) -> None:
    """GET /api/session?stream_id=... returns the server-proven target adjusted to the window."""
    import copy
    from collections import OrderedDict
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    pytest.importorskip("api.routes")
    import api.models as models
    import api.routes as routes
    import api.streaming as streaming
    from api.models import Session

    directory = tmp_path / "sessions"
    directory.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", directory)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", directory / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setattr(routes, "SESSION_DIR", directory)
    monkeypatch.setattr(routes, "SESSIONS", models.SESSIONS)

    messages = [
        {"role": "user", "content": "q1", "timestamp": 100.0},
        {"role": "assistant", "content": "a1", "timestamp": 101.0},
        {"role": "user", "content": "q2", "timestamp": 200.0},
        {"role": "assistant", "content": "a2", "timestamp": 201.0},
        _turn_row("q3", 300.0, "stream-recover:300"),
        {"role": "assistant", "content": "a3", "timestamp": 301.0},
    ]
    session = Session(
        session_id="sid-recover-window",
        messages=copy.deepcopy(messages),
        context_messages=copy.deepcopy(messages),
    )
    session.save(skip_index=True)

    recorded = streaming._settled_anchor_scene_target(
        messages, {"token": "stream-recover:300"}, "stream-recover"
    )
    assert recorded is not None
    streaming.record_settled_anchor_scene_target(
        session.session_id, "stream-recover", recorded, messages=messages
    )

    captured = {}
    monkeypatch.setattr(
        routes,
        "j",
        lambda handler, payload, status=200, **kw: captured.update(status=status, payload=payload) or True,
    )

    def _get(qs: str) -> dict:
        captured.clear()
        assert routes._handle_session_get(SimpleNamespace(), urlsplit(f"/api/session?{qs}")) is True
        assert captured["status"] == 200
        return captured["payload"]

    # 1. Full window with matching stream_id
    full_resp = _get("session_id=sid-recover-window&messages=1&resolve_model=0&msg_limit=30&stream_id=stream-recover")
    assert full_resp.get("anchor_target") == {
        "stream_id": "stream-recover",
        "user_message_index": 4,
        "assistant_message_index": 5,
        "assistant_timestamp": 301.0,
        "message_count": 6,
    }

    # 2. Bounded tail window (msg_limit=2 -> offset 4, window indices 0..1)
    tail_resp = _get("session_id=sid-recover-window&messages=1&resolve_model=0&msg_limit=2&stream_id=stream-recover")
    assert tail_resp["session"]["_messages_offset"] == 4
    assert tail_resp.get("anchor_target") == {
        "stream_id": "stream-recover",
        "user_message_index": 0,
        "assistant_message_index": 1,
        "assistant_timestamp": 301.0,
        "message_count": 2,
    }

    # 3. Older window that does NOT contain the target -> omitted (fail closed)
    older_resp = _get("session_id=sid-recover-window&messages=1&resolve_model=0&msg_limit=2&msg_before=4&stream_id=stream-recover")
    assert "anchor_target" not in older_resp

    # 4. Unknown stream_id or missing stream_id -> omitted
    assert "anchor_target" not in _get("session_id=sid-recover-window&messages=1&resolve_model=0&stream_id=stream-other")
    assert "anchor_target" not in _get("session_id=sid-recover-window&messages=1&resolve_model=0")

    # 5. Later turn committed after settlement: stream-recover still binds to index 5, never index 7
    loaded = models.get_session("sid-recover-window")
    loaded.messages.extend([
        {"role": "user", "content": "q4", "timestamp": 400.0},
        {"role": "assistant", "content": "a4", "timestamp": 401.0},
    ])
    loaded.save(skip_index=True)
    after_later = _get("session_id=sid-recover-window&messages=1&resolve_model=0&msg_limit=30&stream_id=stream-recover")
    assert after_later.get("anchor_target") == {
        "stream_id": "stream-recover",
        "user_message_index": 4,
        "assistant_message_index": 5,
        "assistant_timestamp": 301.0,
        "message_count": 8,
    }

