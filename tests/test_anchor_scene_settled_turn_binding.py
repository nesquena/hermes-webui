"""Settled Worklog scene must bind to the turn the stream actually rendered.

`done` replaces `S.messages` with the settled snapshot and the settle path used
to pick "the last assistant row in that snapshot" as the scene owner. A turn the
browser did not stream — a background-process wakeup, a cron delivery, another
tab — can be committed between the stream's final chunk and its `done` event.
The finished turn's scene then lands on the NEWER turn's answer, and on reload
the older turn's process prose and tool rows reappear under the newer one
(duplicated worklog rows with a foreign owner).

These tests pin two guards:

1. The settled target is resolved from the PRE-SETTLE turn's own user boundary
   (content identity first, stable timestamp second), never from list position.
2. A row already owned by a different stream is never re-stamped with this
   stream's scene.

Node-harness pattern (extractFunc + stub env) shared with the sibling anchor
regression suites.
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
    "_anchorSceneMessageRef",
    "_anchorSceneMessageTimestampKey",
    "_anchorSceneTurnStartHints",
    "_anchorSceneTurnFinalAssistantIndex",
    "_anchorSceneSettledTargetIndex",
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
  _persisted.push({index: index, ref: _anchorSceneMessageRef(message)});
};
var _anchorSceneHasWorklogWorthyRows = () => true;
const results = {};
"""
        + body
        + """
console.log(JSON.stringify(results));
"""
    )


def _msg(role: str, content: str, ts: float, **extra) -> dict:
    message = {"role": role, "content": content, "_ts": ts}
    message.update(extra)
    return message


def test_settled_target_stays_on_the_stream_own_turn() -> None:
    """A newer turn committed under the stream must not steal the scene."""
    result = _settle_harness(
        """
const turnOneUser = {role: 'user', content: '그렇게 하자', _ts: 1000.1};
const turnOneFinal = {role: 'assistant', content: '구성 완료했습니다', _ts: 1000.9};
const wakeupUser = {role: 'user', content: 'wakeup: proc_0bb0ff', _ts: 1010.1};
const wakeupFinal = {role: 'assistant', content: '첫 테스트 실행 결과입니다', _ts: 1010.9};
const preSettle = [turnOneUser, turnOneFinal];
const settled = [turnOneUser, turnOneFinal, wakeupUser, wakeupFinal];
const hints = _anchorSceneTurnStartHints(preSettle);
results.turnStartRefIsTurnOne = hints.turnStartRef === _anchorSceneMessageRef(turnOneUser);
results.index = _anchorSceneSettledTargetIndex(settled, hints);
results.positionalWouldBe = settled.length - 1;
"""
    )
    assert result["turnStartRefIsTurnOne"] is True
    assert result["index"] == 1, (
        "scene target must be the stream's own turn final answer, "
        f"got index {result['index']}"
    )
    assert result["index"] != result["positionalWouldBe"]


def test_settled_target_matches_rewritten_user_content_by_timestamp() -> None:
    """The settled copy may be rewritten; the stable timestamp still binds."""
    result = _settle_harness(
        """
const preUser = {role: 'user', content: '그렇게 하자', _ts: 1000.1};
const preFinal = {role: 'assistant', content: '진행 중', _ts: 1000.9};
const settledUser = {role: 'user', content: '[Workspace::v1: /home/ahn/workspace]\\n그렇게 하자', _ts: 1000.1};
const settledFinal = {role: 'assistant', content: '구성 완료했습니다', _ts: 1000.9};
const wakeupUser = {role: 'user', content: 'wakeup', _ts: 1010.1};
const wakeupFinal = {role: 'assistant', content: 'wakeup answer', _ts: 1010.9};
const hints = _anchorSceneTurnStartHints([preUser, preFinal]);
results.hintsRefMisses = hints.turnStartRef !== _anchorSceneMessageRef(settledUser);
results.index = _anchorSceneSettledTargetIndex(
  [settledUser, settledFinal, wakeupUser, wakeupFinal], hints
);
"""
    )
    assert result["hintsRefMisses"] is True, "fixture must exercise the timestamp fallback"
    assert result["index"] == 1


def test_settled_target_returns_no_target_when_turn_is_gone() -> None:
    """No proof of ownership means no attach — never a positional guess."""
    result = _settle_harness(
        """
const preUser = {role: 'user', content: '사라진 질문', _ts: 900.1};
const preFinal = {role: 'assistant', content: '사라진 답변', _ts: 900.9};
const otherUser = {role: 'user', content: '전혀 다른 질문', _ts: 1100.1};
const otherFinal = {role: 'assistant', content: '전혀 다른 답변', _ts: 1100.9};
const hints = _anchorSceneTurnStartHints([preUser, preFinal]);
results.index = _anchorSceneSettledTargetIndex([otherUser, otherFinal], hints);
results.emptyHintsIndex = _anchorSceneSettledTargetIndex(
  [otherUser, otherFinal], {turnStartRef: '', turnStartTs: '', preferredRef: ''}
);
"""
    )
    assert result["index"] == -1
    assert result["emptyHintsIndex"] == -1


def test_settled_target_prefers_own_assistant_when_it_is_still_newest() -> None:
    """Normal settle: last assistant is the stream's own final answer."""
    result = _settle_harness(
        """
const user = {role: 'user', content: '질문', _ts: 1000.1};
const final = {role: 'assistant', content: '답변', _ts: 1000.9};
const hints = _anchorSceneTurnStartHints([user, final]);
results.index = _anchorSceneSettledTargetIndex([user, final], hints);
"""
    )
    assert result["index"] == 1


def test_attach_refuses_a_row_owned_by_another_stream() -> None:
    """Cross-stream settle must not overwrite the other turn's scene."""
    result = _settle_harness(
        """
const foreignUser = {role: 'user', content: 'wakeup', _ts: 1010.1};
const foreignFinal = {
  role: 'assistant',
  content: '다른 턴 답변',
  _ts: 1010.9,
  _anchor_stream_id: 'stream-other',
};
const messages = [foreignUser, foreignFinal];
results.attached = _attachProjectedAnchorSceneToLastAssistant(messages, foreignFinal, 1);
results.sceneStamped = foreignFinal._anchor_activity_scene !== undefined;
results.persisted = _persisted.length;
"""
    )
    assert result["attached"] is False
    assert result["sceneStamped"] is False
    assert result["persisted"] == 0


def test_attach_still_settles_its_own_or_unowned_row() -> None:
    """The ownership guard must not block the stream's own settle."""
    result = _settle_harness(
        """
const user = {role: 'user', content: '질문', _ts: 1000.1};
const owned = {role: 'assistant', content: '내 답변', _ts: 1000.9, _anchor_stream_id: 'stream-live'};
const unowned = {role: 'assistant', content: '새 답변', _ts: 1000.9};
results.ownedAttached = _attachProjectedAnchorSceneToLastAssistant([user, owned], owned, 1);
const ownedCount = _persisted.length;
results.unownedAttached = _attachProjectedAnchorSceneToLastAssistant([user, unowned], unowned, 1);
results.ownedPersisted = ownedCount;
results.totalPersisted = _persisted.length;
"""
    )
    assert result["ownedAttached"] is True
    assert result["unownedAttached"] is True
    assert result["ownedPersisted"] == 1
    assert result["totalPersisted"] == 2


def test_done_handler_resolves_the_scene_target_from_the_pre_settle_turn() -> None:
    """Wiring guard: the done path must pass an ownership-resolved target."""
    js = _messages_js()
    assert (
        "_preSettleTurnHints=_anchorSceneTurnStartHints(_preSettle)" in js
    ), "done handler must capture the pre-settle turn boundary before adopting the snapshot"
    assert "_anchorSceneSettledTargetIndex(S.messages,_preSettleTurnHints)" in js
    assert (
        "_attachProjectedAnchorSceneToLastAssistant(S.messages,S.messages[_settledAnchorTargetIndex],_settledAnchorTargetIndex)"
        in js
    )
