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


def test_index_fallback_requires_the_identical_payload() -> None:
    """A merged/offset list cannot reuse payload indices blindly."""
    result = _settle_harness(
        TWO_TURNS_JS
        + """
const rewritten = messages.map(m => ({...m}));
rewritten[3].timestamp = 9999.0;   // settled copy re-stamped: timestamp lookup misses
const exact = {stream_id: STREAM_ID, assistant_message_index: 3, assistant_timestamp: 1012.0,
               message_count: messages.length};
results.exactPayload = _anchorSceneServerTargetIndex(rewritten, exact, STREAM_ID);

const merged = [{role: 'user', content: 'older', timestamp: 900.1}, ...rewritten];
results.mergedPayload = _anchorSceneServerTargetIndex(merged, exact, STREAM_ID);
"""
    )
    assert result["exactPayload"] == 3
    assert result["mergedPayload"] == -1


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
