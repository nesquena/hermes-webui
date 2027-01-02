"""#8748 (review 2026-12-04T22:26:33Z) — a prefix is not proof that a neighbor block is synthetic.

A structured carrier row can hold a proven-synthetic handoff block **and** a
separate authored text block whose text merely *starts* with one of the
compaction-card / header / delimiter prefixes::

    [{"type": "text", "text": HEADER + DELIMITER + SUMMARY},
     {"type": "text", "text": "Context compaction made my chat lose the table, see above."}]

The display projector keeps that second block, but
``_folded_carrier_retains_authentic_text()`` skipped it on the bare prefix
match and then classified the newline join of the blocks, whose authentic head
is empty. ``is_standalone_compaction_card()`` therefore returned True and the
settlement filters of ``_merge_display_messages_after_agent_result()`` deleted
the authored user/assistant rows (and the assistant ``tool_calls``) before the
save and after a cold reload, in both the append-only and the compacted branch.

The whole-row drop decision must be conservative for supported nonempty text
and marker-like notes the projector preserves: only the canonical envelope
ladder may prove a block synthetic. The ordinary/single-block repairs and the
synthetic-only controls keep their previous answers.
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
CARD_CONTENT = (
    "[context compaction \u2014 reference only] earlier turns were compacted.\n"
    "## Goal\nolder summary\n" + END_MARKER
)

AUTHORED_NEIGHBORS = (
    "Context compaction made my chat lose the table, see above.",
    "[PRIOR CONTEXT] user-authored quote or notes",
    "[END OF PRIOR CONTEXT] literal delimiter notes written by the user",
)
ORDINARY_NEIGHBOR = "Authentic retained text outside the synthetic block."

CARRIER_TOOL_CALLS = [
    {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }
]

TEXT_PART_TYPES = ("text", "input_text", "output_text")
BRANCHES = ("append-only", "compacted")


def _synthetic_block():
    return HEADER + "\n\n" + DELIMITER + "\n\n" + SUMMARY + "\n\n" + END_MARKER


def _row(blocks, role="user", *, tool_calls=None, timestamp=3.0):
    message = {
        "role": role,
        "content": [{"type": "text", "text": block} for block in blocks],
        "_compressed_summary": True,
        "timestamp": timestamp,
    }
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return message


def _typed_row(blocks, role, part_type, *, tool_calls=None, timestamp=3.0):
    message = _row(blocks, role, tool_calls=tool_calls, timestamp=timestamp)
    message["content"] = [{"type": part_type, "text": b} for b in blocks]
    return message


def _stored_rows(part_type, authored):
    return [
        {"role": "user", "content": "first question", "timestamp": 1.0},
        {"role": "assistant", "content": "first answer", "timestamp": 2.0},
        _typed_row([_synthetic_block(), authored], "user", part_type, timestamp=3.0),
        _typed_row(
            [_synthetic_block(), authored],
            "assistant",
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


def _assert_authored_neighbor_survived(messages, authored, label):
    rows = _rows_containing(messages, authored)
    assert len(rows) >= 1, (
        f"{label}: the authored neighbor block was dropped with its carrier row "
        f"({len(rows)} rows carry it)"
    )
    assistant_rows = [m for m in rows if m.get("role") == "assistant"]
    if assistant_rows:
        calls = _tool_calls_of(assistant_rows[0])
        assert [c.get("id") for c in calls] == ["call_1"], (
            f"{label}: the assistant row lost its tool_calls"
        )
    tool_rows = [
        m for m in messages
        if isinstance(m, dict) and m.get("role") == "tool"
        and m.get("tool_call_id") == "call_1"
    ]
    assert len(tool_rows) == 1, f"{label}: the tool result became an orphan row"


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


@pytest.mark.parametrize("authored", AUTHORED_NEIGHBORS)
@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
def test_prefix_authored_neighbor_is_not_a_standalone_card(part_type, authored):
    for role in ("user", "assistant"):
        row = _typed_row([_synthetic_block(), authored], role, part_type)
        assert is_context_compression_marker(row) is True
        assert is_folded_compaction_carrier(row) is True
        projected = project_compaction_carrier_for_display(json.loads(json.dumps(row)))
        assert _rows_containing([projected], authored), (
            f"{part_type}/{role}: the projector is expected to preserve the "
            "authored neighbor - premise of the drop decision"
        )
        assert is_standalone_compaction_card(row) is False, (
            f"{part_type}/{role}/{authored[:32]!r}: a row whose authored neighbor "
            "survives the projector was classified as a droppable synthetic card"
        )


@pytest.mark.parametrize("authored", AUTHORED_NEIGHBORS)
@pytest.mark.parametrize("branch", BRANCHES)
def test_prefix_neighbor_settlement_keeps_the_authored_rows(authored, branch):
    store = _stored_rows("text", authored)
    merged = _settle(store, branch)

    _assert_authored_neighbor_survived(merged, authored, f"{branch} merge")
    assert _rows_containing(merged, "next answer"), f"{branch}: the new turn was not appended"


@pytest.mark.parametrize("authored", AUTHORED_NEIGHBORS)
@pytest.mark.parametrize("branch", BRANCHES)
def test_prefix_neighbor_save_and_reload_keeps_the_authored_rows(
    authored, branch, session_store
):
    store = _stored_rows("text", authored)
    merged = _settle(store, branch)

    session_id = "s8748prefix{}{}".format(
        AUTHORED_NEIGHBORS.index(authored), "a" if branch == "append-only" else "b"
    )
    session = Session(session_id=session_id, title="prefix neighbors", messages=merged)
    session.save(skip_index=True)

    raw = json.loads(
        (Path(session_store) / f"{session_id}.json").read_text(encoding="utf-8")
    )
    _assert_authored_neighbor_survived(raw["messages"], authored, f"{branch} session file")

    loaded = Session.load(session_id)
    assert loaded is not None
    _assert_authored_neighbor_survived(
        loaded.messages, authored, f"{branch} reloaded session"
    )


@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
def test_ordinary_mixed_block_still_kept(part_type):
    row = _typed_row([_synthetic_block(), ORDINARY_NEIGHBOR], "user", part_type)
    assert is_standalone_compaction_card(row) is False


@pytest.mark.parametrize("part_type", TEXT_PART_TYPES)
@pytest.mark.parametrize("branch", BRANCHES)
def test_synthetic_only_controls_still_drop(part_type, branch):
    pure_block = _typed_row([_synthetic_block()], "assistant", part_type, timestamp=4.0)
    two_synthetic = _typed_row(
        [_synthetic_block(), _synthetic_block()], "assistant", part_type, timestamp=4.2
    )
    bare_header = _typed_row(
        [HEADER + "\n\n" + SUMMARY + "\n\n" + END_MARKER],
        "assistant",
        part_type,
        timestamp=4.5,
    )
    card_pair = _typed_row(
        [CARD_CONTENT, "context compaction \u2014 reference only] leftover card tail"],
        "assistant",
        part_type,
        timestamp=4.7,
    )

    single = _typed_row(
        [HEADER + "\n" + ORDINARY_NEIGHBOR + "\n\n" + DELIMITER + "\n\n" + SUMMARY],
        "user",
        part_type,
        timestamp=3.0,
    )

    assert is_standalone_compaction_card(pure_block) is True
    assert is_standalone_compaction_card(two_synthetic) is True
    assert is_standalone_compaction_card(bare_header) is True
    assert is_standalone_compaction_card(card_pair) is True
    assert is_standalone_compaction_card(single) is False

    previous_display = [
        {"role": "user", "content": "first question", "timestamp": 1.0},
        pure_block,
        two_synthetic,
        bare_header,
        single,
    ]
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
    leaked_summary = [
        m for m in _rows_containing(merged, "padding detail line")
        if ORDINARY_NEIGHBOR not in str(m.get("content") or "")
    ]
    assert leaked_summary == [], (
        f"{part_type}/{branch}: a synthetic-only block leaked its summary"
    )
    assert len(_rows_containing(merged, ORDINARY_NEIGHBOR)) == 1, (
        f"{part_type}/{branch}: the single-block merged carrier was dropped"
    )
