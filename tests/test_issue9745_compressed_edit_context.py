"""Editing before the kept tail of a compressed chat must not leave stale context (#9745)."""

from api.models import Session
from api.session_ops import (
    apply_regeneration_plan,
    plan_regeneration,
    truncate_context_for_display_keep,
    truncate_session_at_keep,
)
from api.streaming import _session_context_messages


def _compressed_session():
    messages = [
        {"role": "user", "content": "P1", "id": "p1", "timestamp": 1.0},
        {"role": "assistant", "content": "R1", "id": "r1", "timestamp": 2.0},
        {"role": "user", "content": "P2", "id": "p2", "timestamp": 3.0},
        {"role": "assistant", "content": "R2", "id": "r2", "timestamp": 4.0},
        {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
        {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
        {"role": "user", "content": "P4", "id": "p4", "timestamp": 7.0},
        {"role": "assistant", "content": "R4", "id": "r4", "timestamp": 8.0},
    ]
    context_messages = [
        {"role": "user", "content": "[CONTEXT SUMMARY]: summary of P1..R3", "id": "summary-1"},
        {"role": "user", "content": "P4", "id": "p4", "timestamp": 7.0},
        {"role": "assistant", "content": "R4", "id": "r4", "timestamp": 8.0},
    ]
    return Session(
        session_id="compressed-9745",
        messages=messages,
        context_messages=context_messages,
    )


def test_edit_before_compressed_kept_tail_drops_stale_context():
    session = _compressed_session()

    truncate_session_at_keep(session, 4)  # edit P3, keeping [P1, R1, P2, R2]

    assert [m["content"] for m in session.messages] == ["P1", "R1", "P2", "R2"]
    # Rebuilt from kept transcript rows so Gateway /v1/runs also sends the kept
    # history instead of omitting conversation_history and resurrecting deleted turns.
    assert [m["content"] for m in session.context_messages] == ["P1", "R1", "P2", "R2"]
    assert session.context_messages is not session.messages
    assert [m["content"] for m in _session_context_messages(session)] == [
        "P1",
        "R1",
        "P2",
        "R2",
    ]


def test_edit_at_first_kept_row_preserves_summary():
    session = _compressed_session()

    truncate_session_at_keep(session, 6)  # edit P4, keeping [P1..R3]

    assert [m["content"] for m in session.messages] == ["P1", "R1", "P2", "R2", "P3", "R3"]
    assert [m["id"] for m in session.context_messages] == ["summary-1"]


def test_edit_before_compressed_kept_tail_with_equal_length_context():
    messages = [
        {"role": "user", "content": "P1", "id": "p1", "timestamp": 1.0},
        {"role": "assistant", "content": "R1", "id": "r1", "timestamp": 2.0},
        {"role": "user", "content": "P2", "id": "p2", "timestamp": 3.0},
        {"role": "assistant", "content": "R2", "id": "r2", "timestamp": 4.0},
        {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
        {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
    ]
    context_messages = [
        {"role": "user", "content": "[CONTEXT SUMMARY]: summary of P1..R2", "id": "summary-1"},
        {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "t1", "tool_call_id": "c1"},
        {"role": "assistant", "content": "interim", "id": "interim-1"},
        {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
    ]
    assert len(context_messages) == len(messages)
    session = Session(
        session_id="compressed-9745-equal",
        messages=messages,
        context_messages=context_messages,
    )

    truncate_session_at_keep(session, 2)  # edit P2, keeping [P1, R1]

    assert [m["content"] for m in session.messages] == ["P1", "R1"]
    assert [m["content"] for m in session.context_messages] == ["P1", "R1"]
    assert [m["content"] for m in _session_context_messages(session)] == ["P1", "R1"]


def test_edit_before_compressed_kept_tail_with_tool_heavy_longer_context():
    messages = [
        {"role": "user", "content": "P1", "id": "p1", "timestamp": 1.0},
        {"role": "assistant", "content": "R1", "id": "r1", "timestamp": 2.0},
        {"role": "user", "content": "P2", "id": "p2", "timestamp": 3.0},
        {"role": "assistant", "content": "R2", "id": "r2", "timestamp": 4.0},
        {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
        {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
    ]
    context_messages = [
        {"role": "user", "content": "[CONTEXT SUMMARY]: summary of P1..R2", "id": "summary-1"},
        {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "content": "t1", "tool_call_id": "c1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c2"}]},
        {"role": "tool", "content": "t2", "tool_call_id": "c2"},
        {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
    ]
    session = Session(
        session_id="compressed-9745-tools",
        messages=messages,
        context_messages=context_messages,
    )

    truncate_session_at_keep(session, 2)  # edit P2, keeping [P1, R1]

    assert [m["content"] for m in session.messages] == ["P1", "R1"]
    assert [m["content"] for m in session.context_messages] == ["P1", "R1"]
    assert [m["content"] for m in _session_context_messages(session)] == ["P1", "R1"]


def test_edit_before_compressed_kept_tail_with_ambiguous_unkept_match():
    messages = [
        {"role": "user", "content": "P1", "id": "p1"},
        {"role": "assistant", "content": "R1", "id": "r1"},
        {"role": "user", "content": "P2", "id": "p2"},
        {"role": "assistant", "content": "R2", "id": "r2"},
        {"role": "user", "content": "repeat"},
    ]
    context_messages = [
        {"role": "user", "content": "[CONTEXT SUMMARY]: summary of P1..R2", "id": "summary-1"},
        {"role": "user", "content": "repeat"},
        {"role": "user", "content": "repeat"},
    ]
    session = Session(
        session_id="compressed-9745-ambiguous",
        messages=messages,
        context_messages=context_messages,
    )

    truncate_session_at_keep(session, 2)  # edit P2, keeping [P1, R1]

    assert [m["content"] for m in session.context_messages] == ["P1", "R1"]
    assert [m["content"] for m in _session_context_messages(session)] == ["P1", "R1"]


def test_regeneration_drops_stale_compressed_context_before_kept_tail():
    session = Session(
        session_id="compressed-9745-regenerate",
        messages=[
            {"role": "user", "content": "P1", "id": "p1", "timestamp": 1.0, "_source": "webui"},
            {"role": "assistant", "content": "R1", "id": "r1", "timestamp": 2.0},
            {"role": "user", "content": "P2", "id": "p2", "timestamp": 3.0, "_source": "webui"},
            {"role": "assistant", "content": "R2", "id": "r2", "timestamp": 4.0},
            {
                "role": "user",
                "content": "P3 edited",
                "id": "p3-new",
                "timestamp": 5.5,
                "_source": "webui",
            },
            {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
        ],
        context_messages=[
            {"role": "user", "content": "[CONTEXT SUMMARY]: summary of P1..R2", "id": "summary-1"},
            {"role": "user", "content": "P3", "id": "p3", "timestamp": 5.0},
            {"role": "assistant", "content": "R3", "id": "r3", "timestamp": 6.0},
        ],
    )
    plan = plan_regeneration(session)

    applied, retained_context_user = apply_regeneration_plan(
        session,
        plan,
        return_context_user=True,
    )

    assert applied
    expected = ["P1", "R1", "P2", "R2", "P3 edited"]
    assert [m["content"] for m in session.messages] == expected
    assert [m["content"] for m in session.context_messages] == expected
    assert [m["content"] for m in _session_context_messages(session)] == expected
    assert retained_context_user is session.context_messages[-1]


def test_default_alignment_preserves_unmatched_summary_fallback():
    messages = [
        {"role": "user", "content": "u1", "id": "u1"},
        {"role": "assistant", "content": "a1", "id": "a1"},
        {"role": "user", "content": "u2", "id": "u2"},
    ]
    context_messages = [
        {"role": "user", "content": "summary-1"},
        {"role": "assistant", "content": "summary-2"},
    ]

    out = truncate_context_for_display_keep(
        context_messages,
        messages,
        2,
        drop_when_only_unkept_match=True,
    )

    assert [row["content"] for row in out] == ["summary-1", "summary-2"]


def test_edit_preserves_parallel_model_rows_when_display_text_differs():
    session = Session(
        session_id="parallel-9745",
        messages=[
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "rendered answer"},
            {"role": "user", "content": "edit me"},
            {"role": "assistant", "content": "reply"},
        ],
        context_messages=[
            {"role": "user", "content": "question with attachment"},
            {"role": "assistant", "content": "original answer"},
            {"role": "user", "content": "edit me with attachment"},
            {"role": "assistant", "content": "reply"},
        ],
    )

    truncate_session_at_keep(session, 2)

    assert [row["content"] for row in session.context_messages] == [
        "question with attachment", "original answer",
    ]


def test_edit_repeated_reply_with_mixed_metadata_keeps_only_first_turn():
    # Two assistant replies share the same text; the first carries an id only in
    # context_messages and a timestamp only in display messages. Keeping the
    # first turn must leave only that turn in both histories.
    messages = [
        {"role": "user", "content": "prompt-1", "timestamp": 1.0},
        {"role": "assistant", "content": "same reply", "timestamp": 2.0},
        {"role": "user", "content": "prompt-2", "timestamp": 3.0},
        {"role": "assistant", "content": "same reply", "timestamp": 4.0},
    ]
    context_messages = [
        {"role": "user", "content": "prompt-1", "id": "u1"},
        {"role": "assistant", "content": "same reply", "id": "a1"},
        {"role": "user", "content": "prompt-2", "id": "u2"},
        {"role": "assistant", "content": "same reply", "id": "a2"},
    ]
    session = Session(
        session_id="repeated-mixed-meta-9745",
        messages=messages,
        context_messages=context_messages,
    )

    truncate_session_at_keep(session, 2)

    assert len(session.messages) == 2
    assert [row["content"] for row in session.messages] == ["prompt-1", "same reply"]
    assert session.messages[1]["timestamp"] == 2.0
    assert len(session.context_messages) == 2
    assert [row["content"] for row in session.context_messages] == ["prompt-1", "same reply"]
    assert session.context_messages[1]["id"] == "a1"
