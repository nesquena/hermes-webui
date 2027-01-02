"""Settlement-merge regressions using the composite steer identity.

A steer is identified only by ``session_id:steer_id``.  Text is display content,
not an identity key; unidentified rows are ambiguous and must be preserved.
"""
from api.streaming import _merge_display_messages_after_agent_result

SESSION = "session-a"


def _steer(text, ts, steer_id, session_id=SESSION, *, oob=False):
    content = text
    if oob:
        content = f"[OUT-OF-BAND USER MESSAGE] {text} [/OUT-OF-BAND USER MESSAGE]"
    return {
        "role": "user",
        "content": content,
        "display_kind": None if oob else "steer",
        "timestamp": ts,
        "session_id": session_id,
        "steer_id": steer_id,
    }


def _steer_rows(merged):
    return [
        m for m in merged
        if m.get("role") == "user"
        and (
            m.get("display_kind") == "steer"
            or "[OUT-OF-BAND USER MESSAGE" in str(m.get("content", ""))
        )
    ]


def _merge(previous_display, result_messages, msg_text, session_id=SESSION, deleted_steers=None):
    return _merge_display_messages_after_agent_result(
        previous_display,
        [],
        result_messages,
        msg_text,
        source="webui",
        deleted_steers=deleted_steers,
        session_id=session_id,
    )


class TestSteerMergeDedup:
    def test_accumulated_steers_collapse_to_one_composite_identity(self):
        previous_display = [_steer("steer test", 100.0, "steer-1")] * 8 + [
            {"role": "assistant", "content": "answer", "timestamp": 101.0}
        ]
        merged = _merge(
            previous_display,
            [{"role": "assistant", "content": "next", "timestamp": 102.0}],
            "prompt",
        )
        assert len(_steer_rows(merged)) == 1, _steer_rows(merged)

    def test_steers_repeated_in_result_messages_land_once(self):
        previous_display = [{"role": "user", "content": "prompt", "timestamp": 50.0}]
        result_messages = [_steer("steer test", 100.0, "steer-1")] * 3
        merged = _merge(previous_display, result_messages, "prompt")
        assert len(_steer_rows(merged)) == 1, _steer_rows(merged)

    def test_distinct_steers_are_all_preserved(self):
        previous_display = []
        result_messages = [
            _steer("steer one", 100.0, "steer-1"),
            _steer("steer two", 101.0, "steer-2"),
            _steer("steer three", 102.0, "steer-3"),
        ]
        merged = _merge(previous_display, result_messages, "prompt")
        assert len(_steer_rows(merged)) == 3, _steer_rows(merged)

    def test_oob_marker_steers_are_deduped_by_composite_identity(self):
        previous_display = [_steer("steer test", 100.0, "steer-1", oob=True)] * 4 + [
            {"role": "assistant", "content": "a", "timestamp": 101.0}
        ]
        merged = _merge(
            previous_display,
            [{"role": "assistant", "content": "b", "timestamp": 102.0}],
            "prompt",
        )
        assert len(_steer_rows(merged)) == 1, _steer_rows(merged)

    def test_deleted_steer_is_dropped_from_merge(self):
        previous_display = [_steer("steer test", 100.0, "steer-1")]
        result_messages = [_steer("steer test", 100.0, "steer-1")]
        merged = _merge(
            previous_display,
            result_messages,
            "prompt",
            deleted_steers=[f"{SESSION}:steer-1"],
        )
        assert len(_steer_rows(merged)) == 0, _steer_rows(merged)

    def test_deleted_oob_marker_steer_is_dropped(self):
        oob = _steer(
            "steer test", 100.0, "steer-1", oob=True
        )
        merged = _merge(
            [oob],
            [oob],
            "prompt",
            deleted_steers=[f"{SESSION}:steer-1"],
        )
        assert len(_steer_rows(merged)) == 0, _steer_rows(merged)

    def test_undeleted_steers_preserved_when_deleted_steers_present(self):
        previous_display = [
            _steer("keep me", 100.0, "steer-1"),
            _steer("drop me", 101.0, "steer-2"),
        ]
        merged = _merge(
            previous_display,
            [],
            "prompt",
            deleted_steers=[f"{SESSION}:steer-2"],
        )
        identities = {
            (m.get("session_id"), m.get("steer_id"))
            for m in _steer_rows(merged)
        }
        assert identities == {(SESSION, "steer-1")}, identities

    def test_same_bare_id_in_different_sessions_is_not_a_replay(self):
        first = _steer("same text", 100.0, "shared-id", session_id="session-a")
        second = _steer("same text", 101.0, "shared-id", session_id="session-b")
        merged = _merge([first, second], [], "prompt", session_id=SESSION)
        assert len(_steer_rows(merged)) == 2, _steer_rows(merged)

    def test_id_less_same_text_rows_are_ambiguous_and_preserved(self):
        first = _steer("same text", 100.0, None)
        second = _steer("same text", 101.0, None)
        merged = _merge([first, second], [], "prompt")
        assert len(_steer_rows(merged)) == 2, _steer_rows(merged)
