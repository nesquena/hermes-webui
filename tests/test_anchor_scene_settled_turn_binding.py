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
    "_recordStreamTurnStartedAt",
    "_resolveStreamServerTurnStartedAt",
    "_anchorSceneMessageRef",
    "_anchorSceneNormalizedTimestamp",
    "_anchorSceneTimestampKey",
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
    assert NODE is not None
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
const _STREAM_SERVER_TURN_STARTED_AT = new Map();
var S = {session: null};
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
const settledUser = {role: 'user', content: '[Workspace::v1: /workspace]\\n그렇게 하자', _ts: 1000.1};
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


def test_normal_send_binds_across_browser_and_server_timestamp_skew() -> None:
    """Normal send(): optimistic row uses browser clock, server saves pending_started_at.

    The live assistant stays in INFLIGHT (not S.messages), so preSettle ends on
    the optimistic user row and preferredRef is empty. Passing the server-owned
    pending_started_at captured at stream start must bind to the saved user row
    even when browser and server timestamps differ.
    """
    result = _settle_harness(
        """
const prevUser = {role: 'user', content: '이전 질문', timestamp: 900.1};
const prevFinal = {role: 'assistant', content: '이전 답변', timestamp: 900.9};
const optimisticUser = {role: 'user', content: '새 질문', _ts: 1000.123, _pending: true};
const serverStartedAt = 1000.678;
const savedUser = {role: 'user', content: '새 질문', timestamp: serverStartedAt};
const savedFinal = {role: 'assistant', content: '새 답변', timestamp: 1002.4};
const preSettle = [prevUser, prevFinal, optimisticUser];
const settled = [prevUser, prevFinal, savedUser, savedFinal];
const hints = _anchorSceneTurnStartHints(preSettle, serverStartedAt);
results.preferredRefIsEmpty = hints.preferredRef === '';
results.optimisticRefDiffers = hints.turnStartRef !== _anchorSceneMessageRef(savedUser);
results.index = _anchorSceneSettledTargetIndex(settled, hints);
results.attached = _attachProjectedAnchorSceneToLastAssistant(settled, settled[results.index], results.index);
results.persisted = _persisted.length;
"""
    )
    assert result["preferredRefIsEmpty"] is True
    assert result["optimisticRefDiffers"] is True
    assert result["index"] == 3
    assert result["attached"] is True
    assert result["persisted"] == 1


def test_normal_send_with_clock_skew_and_intervening_wakeup_stays_on_own_turn() -> None:
    """Clock skew + rewritten prompt + wakeup committed before done still binds own turn."""
    result = _settle_harness(
        r"""
const optimisticUser = {role: 'user', content: '그렇게 하자', _ts: 1000.123, _pending: true};
const serverStartedAt = 1000.789;
const savedUser = {role: 'user', content: '[Workspace::v1: /workspace]\n그렇게 하자', timestamp: serverStartedAt};
const savedFinal = {role: 'assistant', content: '구성 완료', timestamp: 1005.0};
const wakeupUser = {role: 'user', content: 'wakeup: proc_1', timestamp: 1010.2};
const wakeupFinal = {role: 'assistant', content: 'wakeup answer', timestamp: 1010.9};
const hints = _anchorSceneTurnStartHints([optimisticUser], serverStartedAt);
results.index = _anchorSceneSettledTargetIndex([savedUser, savedFinal, wakeupUser, wakeupFinal], hints);
"""
    )
    assert result["index"] == 1


def test_server_initiated_turn_binds_new_turn_and_never_stamps_prior_turn() -> None:
    """When preSettle ends on an earlier turn (wakeup, /goal, another tab),
    serverTurnStartTs must select the new turn and never fall back to the prior turn."""
    result = _settle_harness(
        """
const prevUser = {role: 'user', content: '이전 질문', timestamp: 900.1};
const prevFinal = {role: 'assistant', content: '이전 답변', timestamp: 900.9};
const newTurnStartedAt = 1010.5;
const newUser = {role: 'user', content: 'wakeup prompt', timestamp: newTurnStartedAt};
const newFinal = {role: 'assistant', content: 'wakeup answer', timestamp: 1012.0};
const hints = _anchorSceneTurnStartHints([prevUser, prevFinal], newTurnStartedAt);
results.presentIndex = _anchorSceneSettledTargetIndex([prevUser, prevFinal, newUser, newFinal], hints);
results.absentIndex = _anchorSceneSettledTargetIndex([prevUser, prevFinal], hints);
"""
    )
    assert result["presentIndex"] == 3
    assert result["absentIndex"] == -1


def test_resolve_stream_server_turn_started_at_ignores_client_fallback() -> None:
    """Client Date.now()/1000 fallbacks must not be treated as server-owned timestamps."""
    result = _settle_harness(
        """
S.session = {session_id: 'sid-1', pending_started_at: 1000.111, _pendingStartedAtClientValue: 1000.111};
results.clientOnly = _resolveStreamServerTurnStartedAt('sid-1', 'stream-a', {});

_recordStreamTurnStartedAt('stream-a', 1000.555);
results.recordedOverridesClient = _resolveStreamServerTurnStartedAt('sid-1', 'stream-a', {});

S.session = {session_id: 'sid-1', pending_started_at: 1000.777};
results.serverFromSession = _resolveStreamServerTurnStartedAt('sid-1', 'stream-b', {});

S.session = {session_id: 'sid-other', pending_started_at: 1000.999};
results.otherSessionIgnored = _resolveStreamServerTurnStartedAt('sid-1', 'stream-c', {});
"""
    )
    assert result["clientOnly"] is None
    assert result["recordedOverridesClient"] == 1000.555
    assert result["serverFromSession"] == 1000.777
    assert result["otherSessionIgnored"] is None


def test_session_status_exposes_pending_started_at_only_while_live() -> None:
    """Hidden-tab poll needs server pending_started_at only when the stream is live."""
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch

    sys.path.insert(0, str(ROOT))
    from api import config as cfg
    from api.session_ops import session_status

    fake_session = SimpleNamespace(
        session_id="sid-live",
        title="Test",
        model="m",
        profile="default",
        workspace="/tmp",
        personality=None,
        messages=[],
        created_at=1.0,
        updated_at=2.0,
        active_stream_id="stream-live-status",
        pending_started_at=1234.567,
        input_tokens=0,
        output_tokens=0,
        estimated_cost=0.0,
    )
    with patch("api.session_ops.get_session", return_value=fake_session):
        dead = session_status("sid-live")
        assert dead["active_stream_id"] is None
        assert dead["pending_started_at"] is None

        with cfg.STREAMS_LOCK:
            cfg.STREAMS["stream-live-status"] = object()
        try:
            live = session_status("sid-live")
        finally:
            with cfg.STREAMS_LOCK:
                cfg.STREAMS.pop("stream-live-status", None)
        assert live["active_stream_id"] == "stream-live-status"
        assert live["pending_started_at"] == 1234.567


def test_session_status_reads_stream_id_and_pending_started_at_atomically() -> None:
    """Turn transition under the session lock must never mix stream_A with ts_B."""
    import sys
    import threading
    from types import SimpleNamespace
    from unittest.mock import patch

    sys.path.insert(0, str(ROOT))
    from api import config as cfg
    from api import session_ops

    sid = "sid-atomic-status"
    fake_session = SimpleNamespace(
        session_id=sid,
        title="Test",
        model="m",
        profile="default",
        workspace="/tmp",
        personality=None,
        messages=[],
        created_at=1.0,
        updated_at=2.0,
        active_stream_id="stream-a",
        pending_started_at=1000.1,
        input_tokens=0,
        output_tokens=0,
        estimated_cost=0.0,
    )
    with cfg.STREAMS_LOCK:
        cfg.STREAMS["stream-a"] = object()
        cfg.STREAMS["stream-b"] = object()
    try:
        # 1. A turn transition that fires after the locked snapshot (during
        # liveness validation) must not overwrite the snapshotted timestamp.
        real_live_check = session_ops._live_active_stream_id

        def _transition_during_liveness(session, *, stream_id=session_ops._STREAM_ID_UNSET):
            res = real_live_check(session, stream_id=stream_id)
            with cfg._get_session_agent_lock(sid):
                session.active_stream_id = "stream-b"
                session.pending_started_at = 2000.2
            return res

        with (
            patch("api.session_ops.get_session", return_value=fake_session),
            patch("api.session_ops._live_active_stream_id", side_effect=_transition_during_liveness),
        ):
            snap = session_ops.session_status(sid)
        assert snap["active_stream_id"] == "stream-a"
        assert snap["pending_started_at"] == 1000.1

        # 2. A concurrent reader blocks behind _get_session_agent_lock while a
        # writer clears Turn B and starts Turn C, so it never observes a half-
        # updated pair.
        result_box: dict = {}
        reader_started = threading.Event()

        def _reader():
            reader_started.set()
            result_box["status"] = session_ops.session_status(sid)

        with cfg.STREAMS_LOCK:
            cfg.STREAMS["stream-c"] = object()
        with patch("api.session_ops.get_session", return_value=fake_session):
            lock = cfg._get_session_agent_lock(sid)
            with lock:
                t = threading.Thread(target=_reader)
                t.start()
                assert reader_started.wait(timeout=2.0)
                fake_session.active_stream_id = None
                fake_session.pending_started_at = None
                fake_session.active_stream_id = "stream-c"
                fake_session.pending_started_at = 3000.3
            t.join(timeout=2.0)
            assert not t.is_alive()
        assert result_box["status"]["active_stream_id"] == "stream-c"
        assert result_box["status"]["pending_started_at"] == 3000.3
    finally:
        with cfg.STREAMS_LOCK:
            cfg.STREAMS.pop("stream-a", None)
            cfg.STREAMS.pop("stream-b", None)
            cfg.STREAMS.pop("stream-c", None)


def test_done_handler_resolves_the_scene_target_from_the_pre_settle_turn() -> None:
    """Wiring guard: stream start captures server turn timestamp and done uses it."""
    js = _messages_js()
    assert "userMsg._ts=startData.pending_started_at;" in js
    assert "_recordStreamTurnStartedAt(streamId, startData.pending_started_at);" in js
    assert "_recordStreamTurnStartedAt(streamId, response.pending_started_at);" in js
    assert "const _streamTurnStartedAt=(typeof _resolveStreamServerTurnStartedAt==='function')" in js
    assert (
        "_preSettleTurnHints=_anchorSceneTurnStartHints(Array.isArray(S.messages)?S.messages:[],_doneTurnStartedAt)"
        in js
    ), "done handler must capture the pre-settle turn boundary with the server turn timestamp"
    assert "_anchorSceneSettledTargetIndex(S.messages,_preSettleTurnHints)" in js
    assert (
        "_attachProjectedAnchorSceneToLastAssistant(S.messages,S.messages[_settledAnchorTargetIndex],_settledAnchorTargetIndex)"
        in js
    )
