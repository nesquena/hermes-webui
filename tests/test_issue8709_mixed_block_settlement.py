"""#8748 (review 2026-11-30T16:27:08Z) — mixed-block carriers must keep the authored block.

A structured row can hold a proven-synthetic handoff block **and** a separate
authentic text block::

    [{"type": "text", "text": HEADER + DELIMITER + SUMMARY},
     {"type": "text", "text": "Authentic retained text outside the synthetic block."}]

The display projector preserves the second block, so the row still renders
authored text. ``_folded_carrier_retains_authentic_text()`` only inspected each
block for an ``authentic_remainder`` decision and then classified the newline
join of all blocks; the joined string starts with the header, its head before
the first delimiter is empty, so the whole row was proven synthetic and
``is_standalone_compaction_card()`` returned True. The settlement filters of
``_merge_display_messages_after_agent_result()`` then deleted the row - and with
it the authored text and the assistant ``tool_calls`` - in both the append-only
and the compacted branch, through ``Session.save()`` and a cold ``Session.load()``.

The drop decision must be conservative across the whole structured row: a
nonempty ordinary text block that the projector preserves prevents the drop,
while the single-block repairs, the synthetic-only controls and the author-less
header shape keep behaving as before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import api.models as models
from api.compression_anchor import (
    is_context_compression_marker,
    is_folded_compaction_carrier,
    is_standalone_compaction_card,
    project_compaction_carrier_for_display,
)
from api.models import Session
from api.streaming import _merge_display_messages_after_agent_result

HEADER = "[PRIOR CONTEXT \u2014 for reference only; not a new message]"
DELIMITER = "[END OF PRIOR CONTEXT \u2014 COMPACTION SUMMARY BELOW]"
END_MARKER = (
    "--- END OF CONTEXT SUMMARY \u2014 respond to the message below, "
    "not the summary above ---"
)
SUMMARY = (
    "[CONTEXT COMPACTION \u2014 REFERENCE ONLY] Earlier turns were compacted into the "
    "summary below.\n## Goal\nShip the carrier fix.\n" + ("- padding detail line\n" * 30)
)
AUTH_USER = "Authentic retained text outside the synthetic block."
AUTH_ASSISTANT = "Reading the parser before editing it, outside the synthetic block."
CARD_CONTENT = (
    "[context compaction \u2014 reference only] earlier turns were compacted.\n"
    "## Goal\nolder summary\n" + END_MARKER
)
CARRIER_TOOL_CALLS = [
    {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }
]

TEXT_PART_TYPES = ("text", "input_text", "output_text")


def _synthetic_block():
    return HEADER + "\n\n" + DELIMITER + "\n\n" + SUMMARY + "\n\n" + END_MARKER


def _mixed_row(role, authentic, part_type, *, tool_calls=None, timestamp=3.0):
    message = {
        "role": role,
        "content": [
            {"type": part_type, "text": _synthetic_block()},
            {"type": part_type, "text": authentic},
        ],
        "_compressed_summary": True,
        "timestamp": timestamp,
    }
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return message


def _single_block_row(role, authentic, part_type, *, tool_calls=None, timestamp=3.0):
    message = {
        "role": role,
        "content": [
            {
                "type": part_type,
                "text": (
                    HEADER + "\n" + authentic + "\n\n" + DELIMITER + "\n\n"
                    + SUMMARY + "\n\n" + END_MARKER
                ),
            }
        ],
        "_compressed_summary": True,
        "timestamp": timestamp,
    }
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return message


def _stored_rows(part_type):
    return [
        {"role": "user", "content": "first question", "timestamp": 1.0},
        {"role": "assistant", "content": "first answer", "timestamp": 2.0},
        _mixed_row("user", AUTH_USER, part_type, timestamp=3.0),
        _mixed_row(
            "assistant",
            AUTH_ASSISTANT,
            part_type,
            tool_calls=json.loads(json.dumps(CARRIER_TOOL_CALLS)),
            timestamp=4.0,
        ),
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "file body",
            "timestamp": 5.0,
        },
        {"role": "assistant", "content": "done", "timestamp": 6.0},
    ]


def _rows_containing(messages, text):
    return [
        m for m in messages
        if isinstance(m, dict) and text in str(m.get("content") or "")
    ]


def _tool_calls_of(message):
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, str):
        return json.loads(tool_calls)
    return tool_calls or []


def _assert_authored_blocks_survived(messages, label):
    for authentic, role in ((AUTH_USER, "user"), (AUTH_ASSISTANT, "assistant")):
        rows = _rows_containing(messages, authentic)
        assert len(rows) == 1, (
            f"{label}: the mixed-row authentic text of the {role} row is gone "
            f"({len(rows)} rows carry it)"
        )
        assert rows[0]["role"] == role

    assistant_rows = _rows_containing(messages, AUTH_ASSISTANT)
    calls = _tool_calls_of(assistant_rows[0])
    assert [c.get("id") for c in calls] == ["call_1"], (
        f"{label}: the mixed assistant row lost its tool_calls"
    )

    tool_rows = [
        m for m in messages
        if isinstance(m, dict) and m.get("role") == "tool"
        and m.get("tool_call_id") == "call_1"
    ]
    assert len(tool_rows) == 1, (
        f"{label}: the tool result of a mixed row became an orphan row"
    )


def _append_only_result(store):
    return [dict(m) for m in store] + [
        {"role": "user", "content": "next question", "timestamp": 7.0},
        {"role": "assistant", "content": "next answer", "timestamp": 8.0},
    ]


def _compacted_result():
    return [
        {"role": "assistant", "content": CARD_CONTENT, "timestamp": 6.5},
        {"role": "user", "content": "next question", "timestamp": 7.0},
        {"role": "assistant", "content": "next answer", "timestamp": 8.0},
    ]


def _settle(store, branch):
    result = _append_only_result(store) if branch == "append-only" else _compacted_result()
    return _merge_display_messages_after_agent_result(
        [dict(m) for m in store],
        [dict(m) for m in store],
        result,
        "next question",
    )


@pytest.fixture()
def session_store(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    return session_dir


@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
def test_mixed_block_row_is_not_a_standalone_card(part_type):
    for role, authentic in (("user", AUTH_USER), ("assistant", AUTH_ASSISTANT)):
        row = _mixed_row(role, authentic, part_type)
        assert is_context_compression_marker(row) is True
        assert is_folded_compaction_carrier(row) is True
        projected = project_compaction_carrier_for_display(json.loads(json.dumps(row)))
        surviving = _rows_containing([projected], authentic)
        assert surviving, (
            f"{part_type}/{role}: the projector is expected to preserve the "
            "authored block - premise of the drop decision"
        )
        assert is_standalone_compaction_card(row) is False, (
            f"{part_type}/{role}: a mixed row whose authored block survives the "
            "projector was classified as a droppable synthetic card"
        )


@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
@pytest.mark.parametrize("branch", ["append-only", "compacted"])
def test_mixed_block_settlement_keeps_the_authored_text(part_type, branch):
    store = _stored_rows(part_type)
    merged = _settle(store, branch)

    _assert_authored_blocks_survived(merged, f"{part_type}/{branch} merge")
    assert _rows_containing(merged, "next answer"), (
        f"{part_type}/{branch}: the new turn was not appended"
    )


@pytest.mark.parametrize("branch", ["append-only", "compacted"])
def test_mixed_block_save_and_reload_keeps_the_authored_text(branch, session_store):
    store = _stored_rows("text")
    merged = _settle(store, branch)

    session_id = "s8709mixed" + ("a" if branch == "append-only" else "b")
    session = Session(session_id=session_id, title="mixed blocks", messages=merged)
    session.save(skip_index=True)

    raw = json.loads(
        (Path(session_store) / f"{session_id}.json").read_text(encoding="utf-8")
    )
    _assert_authored_blocks_survived(raw["messages"], f"{branch} session file")

    loaded = Session.load(session_id)
    assert loaded is not None
    _assert_authored_blocks_survived(loaded.messages, f"{branch} reloaded session")


@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
def test_controls_still_drop_and_keep_the_expected_rows(part_type):
    """Control: the repair must not weaken the existing drop/keep decisions."""
    pure_block = {
        "role": "assistant",
        "content": [{"type": part_type, "text": _synthetic_block()}],
        "_compressed_summary": True,
        "timestamp": 4.0,
    }
    bare_header = {
        "role": "assistant",
        "content": [{"type": part_type, "text": (
            HEADER + "\n\n" + SUMMARY + "\n\n" + END_MARKER
        )}],
        "_compressed_summary": True,
        "timestamp": 4.5,
    }
    card = {"role": "assistant", "content": CARD_CONTENT, "timestamp": 2.0}
    single = _single_block_row("user", AUTH_USER, part_type, timestamp=3.0)

    assert is_standalone_compaction_card(pure_block) is True
    assert is_standalone_compaction_card(bare_header) is True
    assert is_standalone_compaction_card(single) is False

    previous_display = [
        {"role": "user", "content": "first question", "timestamp": 1.0},
        card,
        pure_block,
        bare_header,
        single,
    ]
    for branch in ("append-only", "compacted"):
        merged = _merge_display_messages_after_agent_result(
            [dict(m) for m in previous_display],
            [dict(m) for m in previous_display],
            (
                [dict(m) for m in previous_display]
                + [
                    {"role": "user", "content": "next question", "timestamp": 7.0},
                    {"role": "assistant", "content": "next answer", "timestamp": 8.0},
                ]
                if branch == "append-only"
                else _compacted_result()
            ),
            "next question",
        )
        assert _rows_containing(merged, CARD_CONTENT) == [], (
            f"{part_type}/{branch}: a standalone card leaked into the transcript"
        )
        leaked_summary = [
            m for m in _rows_containing(merged, "padding detail line")
            if AUTH_USER not in str(m.get("content") or "")
        ]
        assert leaked_summary == [], (
            f"{part_type}/{branch}: a synthetic-only block leaked its summary"
        )
        rows = _rows_containing(merged, AUTH_USER)
        assert len(rows) == 1, (
            f"{part_type}/{branch}: the single-block merged carrier was dropped"
        )
