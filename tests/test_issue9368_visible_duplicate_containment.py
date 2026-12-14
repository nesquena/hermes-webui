"""Regression coverage for issue #9368 — newer state.db rows dropped by the
containment fallback in ``_matching_visible_duplicate``.

The WebUI copy of a claimed CLI/TUI/Desktop conversation holds the rows the
WebUI already knows about.  When the origin client adds newer rows, the
stream worker merges them through
``_merge_session_messages_append_only_impl``.  The fuzzy visible-duplicate
fallback used to absorb a newer row whenever its text *contained*, or was
*contained in*, the text of an older same-role row of the WebUI copy.  Such a
row is genuinely new, so it was silently dropped from the merge — and the loss
was then persisted into ``context_messages``.

These tests pin two properties:

* a genuinely newer state.db row is merged even when its text contains (or is
  contained in) an older row of the same role, and even when it repeats an
  older row's text verbatim;
* the fuzzy fallback still absorbs replayed / restamped rows that are already
  present in the WebUI copy.
"""
from __future__ import annotations

import pytest

from api import models


# ── helpers ────────────────────────────────────────────────────────────────


def _user(text: str, timestamp: float) -> dict:
    return {"role": "user", "content": text, "timestamp": timestamp}


_NATIVE_WORKSPACE = "[Workspace::v1: /fixture]"


def _native_user(
    text: str,
    timestamp: float,
    *,
    notes: tuple[str, ...] = (),
    image_url: str = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC",
) -> dict:
    """One native image-bearing turn in the producer's stored shape.

    The rich row keeps the workspace-prefixed visible text, then one image
    part per attachment, then the Agent's appended note text parts — the
    shape ``test_native_image_turn_display_context`` pins as authoritative.
    """
    parts = [{"type": "text", "text": f"{_NATIVE_WORKSPACE}\n{text}"}]
    if image_url:
        parts.append({"type": "image_url", "image_url": {"url": image_url}})
    parts.extend({"type": "text", "text": note} for note in notes)
    return {"role": "user", "content": parts, "timestamp": timestamp}


def _durable_projection(content: list) -> str:
    """The Agent's scalar projection of a rich image-bearing turn."""
    parts = []
    for part in content:
        parts.append(
            "[screenshot]" if part.get("type") == "image_url" else part["text"]
        )
    return " ".join("\n".join(parts).split())


def _assistant(text: str, timestamp: float) -> dict:
    return {"role": "assistant", "content": text, "timestamp": timestamp}


def _tool_result(text: str, timestamp: float, *, tool_call_id: str = "call_1") -> dict:
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "name": "shell",
        "content": text,
        "timestamp": timestamp,
    }


def _merge(sidecar: list, state: list) -> list:
    return models.merge_session_messages_append_only(sidecar, state)


def _texts(messages: list) -> list[str]:
    return [str(m.get("content") or "") for m in messages]


# ── the reported reproduction shape ────────────────────────────────────────


def _reported_sidecar() -> list:
    """28 rows the WebUI copy already owns.

    They carry the short/repeated texts that later trigger the bug: ``'yes'``,
    ``'ok'``, ``'continue'``, an empty tool result and ``'Done.'``.
    """
    rows = [
        _user("yes", 1000.0),
        _assistant("ok", 1000.5),
        _user("continue", 1001.0),
        {
            "role": "assistant",
            "content": "",
            "timestamp": 1001.5,
            "tool_calls": [
                {"id": "call_1", "function": {"name": "shell", "arguments": "{}"}}
            ],
        },
        _tool_result("", 1002.0, tool_call_id="call_1"),
        _assistant("Done.", 1002.5),
    ]
    timestamp = 1003.0
    for idx in range(11):
        rows.append(_user(f"question #{idx} about the release", timestamp))
        timestamp += 1.0
        rows.append(_assistant(f"answer #{idx} about the release", timestamp))
        timestamp += 1.0
    assert len(rows) == 28, len(rows)
    return rows


def _reported_state() -> list:
    """55 newer origin rows, including the five the issue reports as lost."""
    rows = []
    timestamp = 5000.0
    for idx in range(25):
        rows.append(_user(f"followup #{idx} about the release", timestamp))
        timestamp += 1.0
        rows.append(_assistant(f"reply #{idx} about the release", timestamp))
        timestamp += 1.0
    rows.append(_user("yes, push it to the release branch", timestamp))
    timestamp += 1.0
    rows.append(_assistant("Let's check the token budget first", timestamp))
    timestamp += 1.0
    rows.append(_user("continue", timestamp))
    timestamp += 1.0
    rows.append(_tool_result("", timestamp, tool_call_id="call_2"))
    timestamp += 1.0
    rows.append(_assistant("Done.", timestamp))
    assert len(rows) == 55, len(rows)
    return rows


def _assert_no_newer_row_is_lost(merged: list, sidecar: list, state: list) -> None:
    """Every newer state.db row must reach the merged model history."""
    merged_counts = {}
    for row in merged:
        key = (row.get("role"), str(row.get("content") or ""), row.get("tool_call_id"))
        merged_counts[key] = merged_counts.get(key, 0) + 1
    sidecar_counts = {}
    for row in sidecar:
        key = (row.get("role"), str(row.get("content") or ""), row.get("tool_call_id"))
        sidecar_counts[key] = sidecar_counts.get(key, 0) + 1
    lost = []
    for row in state:
        key = (row.get("role"), str(row.get("content") or ""), row.get("tool_call_id"))
        have = merged_counts.get(key, 0) - sidecar_counts.get(key, 0)
        if have < 1:
            lost.append(key)
    assert lost == [], f"newer state.db rows were dropped by the merge: {lost!r}"


def test_reported_containment_case_loses_no_newer_state_rows():
    """The issue's own shape: 28 WebUI rows + 55 newer origin rows."""
    sidecar = _reported_sidecar()
    state = _reported_state()

    merged = _merge(sidecar, state)

    _assert_no_newer_row_is_lost(merged, sidecar, state)


def test_reported_containment_case_loses_no_newer_state_rows_in_context():
    """The same loss must not happen on the state_db provenance merge."""
    sidecar = _reported_sidecar()
    state = _reported_state()

    merged = models.merge_session_messages_append_only(
        sidecar, state, incoming_provenance="state_db"
    )

    _assert_no_newer_row_is_lost(merged, sidecar, state)


def test_reported_containment_case_with_restamped_mirror_loses_no_newer_rows():
    """state.db also holds a restamped mirror of the 28 WebUI rows."""
    sidecar = _reported_sidecar()
    state = _reported_state()
    mirrored = [dict(row, timestamp=row["timestamp"] + 3000.0) for row in sidecar]

    merged = _merge(sidecar, mirrored + state)

    _assert_no_newer_row_is_lost(merged, sidecar, state)


# ── individual containment shapes ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("older_text", "newer_text"),
    [
        ("yes", "yes, push it to the release branch"),
        ("ok", "the token budget looks fine"),
        ("Done.", "Done. Everything is merged and released."),
        ("continue", "continue with the deployment"),
    ],
)
def test_newer_row_containing_older_text_is_merged(older_text, newer_text):
    sidecar = [_user(older_text, 1000.0), _assistant("sure", 1000.5)]
    state = [_user(newer_text, 5000.0)]

    merged = _merge(sidecar, state)

    assert newer_text in _texts(merged)
    assert len(merged) == 3


@pytest.mark.parametrize(
    ("newer_text", "older_text"),
    [
        ("ok", "ok, everything is fine"),
        ("Done.", "Done. Everything is merged and released."),
    ],
)
def test_newer_row_contained_in_older_text_is_merged(newer_text, older_text):
    sidecar = [_user(older_text, 1000.0), _assistant("sure", 1000.5)]
    state = [_user(newer_text, 5000.0)]

    merged = _merge(sidecar, state)

    assert newer_text in _texts(merged)
    assert len(merged) == 3


def test_ambiguous_same_text_at_a_different_clock_is_preserved():
    """Equal text at a conflicting clock with no identity evidence is kept.

    A restamped mirror and a genuinely new submission are indistinguishable on
    text plus clock alone.  The maintainer decision for #9368 is to keep the
    occurrence: an old session may show an identical message twice, which is
    preferable to silently losing a possibly new instruction.  Dedup still
    happens when row identity or an ordered-alignment run proves the mirror —
    see the sibling controls below.
    """
    sidecar = [
        _user("continue", 1000.0),
        _assistant("working on it", 1000.5),
    ]
    state = [
        _user("continue", 4000.0),
        _user("continue", 5000.0),
    ]

    merged = _merge(sidecar, state)

    # The first state occurrence is unprovable and the second is genuinely
    # new, so both reach the merged history.
    assert sum(1 for text in _texts(merged) if text == "continue") == 3


def test_mirror_with_shared_row_identity_is_still_absorbed():
    """A restamped mirror that shares the durable row id stays deduplicated."""
    sidecar = [
        {**_user("continue", 1000.0), "_state_db_row_id": 7},
        _assistant("working on it", 1000.5),
    ]
    state = [
        {**_user("continue", 4000.0), "_state_db_row_id": 7},
        {**_user("continue", 5000.0), "_state_db_row_id": 8},
    ]

    merged = _merge(sidecar, state)

    assert sum(1 for text in _texts(merged) if text == "continue") == 2


def test_repeated_empty_tool_result_survives_after_the_mirrored_prefix():
    """A repeated empty tool result is a new row, not a replay."""
    sidecar = [
        _assistant("", 1000.0),
        _tool_result("", 1000.5, tool_call_id="call_1"),
        _assistant("done", 1001.0),
    ]
    state = [
        _assistant("", 4000.0),
        _tool_result("", 4000.5, tool_call_id="call_1"),
        _assistant("done", 4001.0),
        # the genuinely-new row: a second, different tool call
        _assistant("", 5000.0),
        _tool_result("", 5000.5, tool_call_id="call_2"),
        _assistant("done", 5001.0),
    ]

    merged = _merge(sidecar, state)

    tool_rows = [m for m in merged if m.get("role") == "tool"]
    assert len(tool_rows) == 2, tool_rows
    assert [m.get("tool_call_id") for m in tool_rows] == ["call_1", "call_2"]


def test_newer_row_with_token_inside_older_word_is_merged():
    """The loose word-token comparison must not match across word boundaries."""
    sidecar = [_assistant("ok", 1000.0), _user("next", 1000.5)]
    state = [_assistant("Let's check the token budget", 5000.0)]

    merged = _merge(sidecar, state)

    assert "Let's check the token budget" in _texts(merged)


# ── preservation: replays and restamps are still absorbed ──────────────────


def test_restamped_replay_of_older_row_is_absorbed():
    """A replay of a row the WebUI copy already owns is absorbed.

    The replay carries the same text and the same second-level clock; that is
    what distinguishes a replay from a genuinely newer turn.
    """
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [_user("deploy the release", 1000.4)]

    merged = _merge(sidecar, state)

    assert len(merged) == 2
    assert sum(1 for text in _texts(merged) if text == "deploy the release") == 1


def test_restamped_replay_with_trailing_whitespace_is_absorbed():
    """A replay that differs only in whitespace is absorbed."""
    sidecar = [_assistant("Done.", 1000.0)]
    state = [_assistant("Done. ", 1000.4)]

    merged = _merge(sidecar, state)

    assert len(merged) == 1


def test_replayed_state_row_with_distinct_tool_call_is_preserved():
    """Different tool_calls mean a different row, even with the same text.

    Upstream pins this for the assistant rows (``test_merge_key_tool_calls``);
    the tool result follows its own tool call.
    """
    sidecar = [
        {"role": "assistant", "content": "", "timestamp": 1000.0,
         "tool_calls": [{"id": "call_1", "function": {"name": "read_file", "arguments": "{}"}}]},
    ]
    state = [
        {"role": "assistant", "content": "", "timestamp": 1000.0,
         "tool_calls": [{"id": "call_2", "function": {"name": "terminal", "arguments": "{}"}}]},
    ]

    merged = _merge(sidecar, state)

    assert len(merged) == 2, merged
    tc_ids = {
        m["tool_calls"][0]["id"] for m in merged if m.get("tool_calls")
    }
    assert tc_ids == {"call_1", "call_2"}


def test_tool_result_of_a_new_tool_call_is_kept_with_its_call():
    """A tool result whose tool call is new must reach the model history.

    The issue reports that "a tool result can be dropped while its tool call
    is kept" — the two halves of one turn must stay together.
    """
    sidecar = [
        {"role": "assistant", "content": "", "timestamp": 1000.0,
         "tool_calls": [{"id": "call_1", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "read_file",
         "content": "file contents", "timestamp": 1000.5},
    ]
    state = [
        {"role": "assistant", "content": "", "timestamp": 4000.0,
         "tool_calls": [{"id": "call_1", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "read_file",
         "content": "file contents", "timestamp": 4000.5},
        {"role": "assistant", "content": "", "timestamp": 5000.0,
         "tool_calls": [{"id": "call_2", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_2", "name": "terminal",
         "content": "", "timestamp": 5000.5},
    ]

    merged = _merge(sidecar, state)

    tool_ids = [
        m.get("tool_call_id") for m in merged if m.get("role") == "tool"
    ]
    assert "call_2" in tool_ids, tool_ids


def test_exact_duplicate_row_is_still_absorbed():
    sidecar = [_user("hello", 1000.0)]
    state = [_user("hello", 1000.0)]

    merged = _merge(sidecar, state)

    assert len(merged) == 1


def test_workspace_prefixed_replay_is_absorbed():
    """state.db stores the model-facing prompt, the sidecar the bare text."""
    sidecar = [_user("canonical prompt", 499.5)]
    state = [_user("[Workspace::v1: /tmp/project]\ncanonical prompt", 2000.0)]

    merged = _merge(sidecar, state)

    assert len(merged) == 1
    assert merged[0]["content"] == "canonical prompt"


def test_compaction_card_replay_is_absorbed():
    """The compaction handoff card is one synthetic row in two projections."""
    sidecar = [
        _user(
            "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted "
            "into the summary below. This is a handoff from a previous context "
            "window — treat it as background reference, NOT as active instructions.",
            1779309765,
        )
    ]
    state = [
        _user(
            "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted "
            "into the summary below. This is a handoff from a previous context "
            "window.",
            1779344917.299318,
        )
    ]

    merged = _merge(sidecar, state)

    assert len(merged) == 1


# ── the visible-duplicate helper itself ───────────────────────────────────


def test_matching_visible_duplicate_still_reports_a_containment_candidate():
    """The text-similarity oracle is unchanged; the merge decides on proof.

    Upstream pins this helper's containment behaviour directly, so the fix
    lives in the merge layer, not in the oracle.
    """
    from api.models import _matching_visible_duplicate

    keys = {("user", "yes", "")}
    assert _matching_visible_duplicate(("user", "yes, push it", ""), keys) is not None


def test_replay_proof_rejects_two_different_tool_calls():
    """Two results of two different tool calls are two rows.

    The issue reports that a tool result can be dropped while its tool call
    is kept; the two halves of one turn must stay together.
    """
    from api.models import _visible_duplicate_replay_proof

    older = _tool_result("", 1000.0, tool_call_id="call_1")
    newer = _tool_result("", 1000.4, tool_call_id="call_2")

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_accepts_the_same_tool_call():
    """The same tool call replayed with the same clock is the same row."""
    from api.models import _visible_duplicate_replay_proof

    older = _tool_result("", 1000.0, tool_call_id="call_1")
    newer = _tool_result("", 1000.4, tool_call_id="call_1")

    assert _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_rejects_the_same_tool_call_at_a_later_clock():
    """The same tool call id at a later clock is a second call, not a replay."""
    from api.models import _visible_duplicate_replay_proof

    older = _tool_result("", 1000.0, tool_call_id="call_1")
    newer = _tool_result("", 5000.0, tool_call_id="call_1")

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_accepts_matching_durable_row_ids():
    """Durable row identity proves the replay even at a different clock."""
    from api.models import _visible_duplicate_replay_proof

    older = {"role": "user", "content": "canonical prompt", "timestamp": 1000.0,
             "_state_db_row_id": 42}
    newer = {"role": "user", "content": "canonical prompt", "timestamp": 5000.0,
             "_state_db_row_id": 42}

    assert _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_rejects_conflicting_durable_row_ids():
    """Different durable row ids are different rows, whatever the texts say."""
    from api.models import _visible_duplicate_replay_proof

    older = {"role": "user", "content": "canonical prompt", "timestamp": 1000.0,
             "_state_db_row_id": 42}
    newer = {"role": "user", "content": "canonical prompt", "timestamp": 5000.0,
             "_state_db_row_id": 43}

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_accepts_one_row_behind_the_prompt_wrapper():
    """The model-facing prompt wrapper is a protocol projection of one row."""
    from api.models import _visible_duplicate_replay_proof

    older = _user("canonical prompt", 499.5)
    newer = _user("[Workspace::v1: /tmp/project]\ncanonical prompt", 2000.0)

    assert _visible_duplicate_replay_proof(
        older,
        newer,
        older["content"],
        newer["content"],
    )


def test_replay_proof_rejects_a_later_row_that_merely_starts_alike():
    """A newer row whose text merely starts with an older row's text is new."""
    from api.models import _visible_duplicate_replay_proof

    older = _user("canonical prompt", 499.5)
    newer = _user("canonical prompt, and one more thing", 2000.0)

    assert not _visible_duplicate_replay_proof(
        older,
        newer,
        older["content"],
        newer["content"],
    )


def test_replay_proof_rejects_a_merely_related_newer_row():
    from api.models import _visible_duplicate_replay_proof

    older = _user("yes", 1000.0)
    newer = _user("yes, push it to the release branch", 5000.0)

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_accepts_the_same_row_in_two_projections():
    from api.models import _visible_duplicate_replay_proof

    older = _user("yes", 1000.0)
    newer = _user("yes", 1000.4)

    assert _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


# ── reviewer P1 regressions: reconciliation + saved context_messages path ──


def _persist_through_worker(sidecar, state, session_id, tmp_path, monkeypatch):
    """Model the worker's reconciliation/history steps and a real cold reload.

    This lower-level helper does not call the worker itself; the actual-worker
    boundary is covered at the end of this module.  It pins that the identity
    decision survives the same projection and deduplication steps before the
    sidecar save, so a cold reload reads the persisted result rather than an
    in-memory helper value.
    """
    import api.models as models
    from api.streaming import (
        _deduplicate_context_messages,
        _new_turn_context_from_messages,
    )

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    session = models.Session(
        session_id=session_id,
        workspace=str(tmp_path),
        messages=list(sidecar),
        context_messages=list(sidecar),
        model="test-model",
        model_provider="test-provider",
    )
    snapshot = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=list(state),
        with_revision=True,
    )
    merged_context = _deduplicate_context_messages(
        _new_turn_context_from_messages(snapshot.messages, "next instruction")
    )
    merged_display = models.reconciled_state_db_messages_for_session(
        session,
        state_messages=list(state),
    )
    session.context_messages = merged_context
    session.messages = merged_display
    session.save(touch_updated_at=False)
    reloaded = models.Session.load(session_id)
    assert reloaded is not None, "the cold reload must find the persisted session"
    return reloaded


def _worker_history(session, state_messages, msg_text="next instruction"):
    """The continuation worker's provider history, built the way it builds it.

    api/streaming.py reconciles state.db against the model-facing context,
    projects the new turn's history, then deduplicates it before the Agent
    sees it.  The last step must not undo the merge's identity decision.
    """
    from api.streaming import (
        _deduplicate_context_messages,
        _new_turn_context_from_messages,
    )

    snapshot = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=list(state_messages),
        with_revision=True,
    )
    history = _new_turn_context_from_messages(snapshot.messages, msg_text)
    return _deduplicate_context_messages(history)


def _surface_texts(reloaded, surface):
    return [str(m.get("content") or "") for m in getattr(reloaded, surface) or []]


def test_replay_proof_accepts_the_producer_notes_format():
    """The complete rich/scalar image-with-notes projection proves the pair.

    The producer stores the visible text, then one image part per attachment,
    then the Agent's appended note text parts.  The Agent store keeps the
    scalar projection of exactly that content.  That complete row identity is
    the proof; the note heading is part of it, never the proof itself.
    """
    from api.models import _visible_duplicate_replay_proof

    rich = _native_user(
        "describe this image",
        1000.0,
        notes=("Recall note: the sample is neutral",),
    )
    scalar = _user(_durable_projection(rich["content"]), 1000.0)

    assert _visible_duplicate_replay_proof(
        rich, scalar, rich["content"], scalar["content"]
    )


def test_replay_proof_rejects_scalar_text_with_an_arbitrary_tail():
    """Two scalars that merely share a token + tail are not one row.

    This is the reviewer's counterexample: ``describe this image`` and a later
    ``describe this image [screenshot] now use the red area``.  Neither row
    carries an image part, so there is no image-row projection evidence; the
    text after the token is ordinary prose, and the newer row must be kept.
    """
    from api.models import _visible_duplicate_replay_proof

    older = _user("describe this image", 1000.0)
    newer = _user("describe this image [screenshot] now use the red area", 5000.0)

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_rejects_a_token_outside_the_producer_position():
    """A same-second message that merely mentions the token is still new.

    Even inside the same integer second, ``[screenshot]`` in user prose does
    not stand where the producer puts the placeholder, so it proves nothing
    (#9368 reviewer P1-2).
    """
    from api.models import _visible_duplicate_replay_proof

    older = _user("yes", 1000.0)
    newer = _user(
        "yes, document the literal [screenshot] token in the README", 1000.0
    )

    assert not _visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_worker_keeps_a_newer_row_written_in_the_same_second(tmp_path, monkeypatch):
    """Distinct rows within one second are distinct rows (#9368 reviewer P1-1).

    The Agent store accepts millisecond-separated timestamps, so sharing the
    integer second must not be treated as row identity.  The newer instruction
    must reach both the model-facing context and the display transcript, and
    the persisted context must carry it after a cold reload.
    """
    older = _user("yes", 1000.1)
    newer = _user("yes, push the release", 1000.9)
    sidecar = [older, _assistant("ok", 1000.5)]
    state = [newer]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_same_second", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert "yes, push the release" in texts, (surface, texts)
        assert texts.count("yes") == 1, (surface, texts)


def test_worker_keeps_ordinary_prose_mentioning_the_screenshot_token(
    tmp_path, monkeypatch
):
    """A literal ``[screenshot]`` in user prose proves nothing (#9368 P1-2).

    The token is only evidence of an image projection when removing it leaves
    exactly the other row's plain text.  A newer ordinary message that merely
    mentions the token is still a newer row and must be preserved.
    """
    newer_text = "yes, document the literal [screenshot] token in the README"
    older = _user("yes", 1000.0)
    newer = _user(newer_text, 5000.0)
    sidecar = [older, _assistant("ok", 1000.5)]
    state = [newer]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_screenshot_prose", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert newer_text in texts, (surface, texts)
        assert texts.count("yes") == 1, (surface, texts)


def test_worker_keeps_the_ordinary_later_turn_positive_control(
    tmp_path, monkeypatch
):
    """The ordinary later-turn control stays preserved through the worker."""
    newer_text = "yes, push it to the release branch"
    older = _user("yes", 1000.0)
    newer = _user(newer_text, 5000.0)
    sidecar = [older, _assistant("ok", 1000.5)]
    state = [newer]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_ordinary_control", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert newer_text in texts, (surface, texts)


def test_worker_keeps_a_newer_row_at_a_later_second_when_older_text_is_prefixed(
    tmp_path, monkeypatch
):
    """Containment plus a later second stays a new row through the worker."""
    older = _user("canonical prompt", 499.5)
    newer = _user("canonical prompt, and one more thing", 2000.0)
    sidecar = [older, _assistant("ok", 500.0)]
    state = [newer]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_prefixed_newer", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert "canonical prompt, and one more thing" in texts, (surface, texts)


def test_worker_still_absorbs_the_native_image_projection(tmp_path, monkeypatch):
    """The legitimate image projection is still absorbed through the worker.

    The sidecar keeps the rich row (visible text + image part); state.db keeps
    the Agent's scalar projection of exactly that content.  The complete
    row identity — not a text token — proves the pair, so it must collapse.
    """
    rich = _native_user("describe this image", 1000.0)
    sidecar = [rich]
    state = [_user(_durable_projection(rich["content"]), 1000.0)]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_image_projection", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        rows = list(getattr(reloaded, surface) or [])
        assert len(rows) == 1, (surface, rows)
        assert rows[0]["content"] == rich["content"], (surface, rows)


def test_worker_still_absorbs_the_restamped_replay(tmp_path, monkeypatch):
    """A same-text replay inside one second is still one row through the worker."""
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [_user("deploy the release", 1000.4)]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_restamped", tmp_path, monkeypatch
    )

    texts = _surface_texts(reloaded, "context_messages")
    assert texts.count("deploy the release") == 1, texts


# ── the remaining #9368 contract: occurrence evidence at every site ──────────


def _delta(sidecar: list, state: list) -> list:
    from api.models import state_db_delta_after_context

    return state_db_delta_after_context(sidecar, state)


def test_pure_mirror_prefix_is_absorbed():
    """A restamped mirror with no new tail is fully deduplicated.

    The two-row leading run aligns one-for-one with the saved prefix — the
    ordered-alignment evidence the contract requires for an occurrence whose
    clock alone cannot prove it.
    """
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [_user("deploy the release", 4000.0), _assistant("on it", 4000.5)]

    merged = _merge(sidecar, state)

    assert _texts(merged) == ["deploy the release", "on it"]


def test_new_only_rows_are_all_kept():
    """A delta with no mirror contributes every row to the model history."""
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [_user("ship the hotfix", 5000.0), _assistant("shipping", 5000.5)]

    merged = _merge(sidecar, state)

    assert _texts(merged) == [
        "deploy the release",
        "on it",
        "ship the hotfix",
        "shipping",
    ]


def test_mirror_plus_new_keeps_the_new_tail():
    """A proved mirror prefix never absorbs the new rows after it."""
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [
        _user("deploy the release", 4000.0),
        _assistant("on it", 4000.5),
        _user("ship the hotfix", 5000.0),
    ]

    merged = _merge(sidecar, state)

    assert _texts(merged) == ["deploy the release", "on it", "ship the hotfix"]


def test_delta_pure_mirror_returns_no_rows():
    assert _delta(
        [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)],
        [_user("deploy the release", 4000.0), _assistant("on it", 4000.5)],
    ) == []


def test_delta_mirror_plus_new_returns_only_the_new_tail():
    delta = _delta(
        [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)],
        [
            _user("deploy the release", 4000.0),
            _assistant("on it", 4000.5),
            _user("ship the hotfix", 5000.0),
        ],
    )

    assert [m["content"] for m in delta] == ["ship the hotfix"]


def test_delta_does_not_consume_a_conflicting_row_identity():
    """A position-aligned row with a different durable row id is not a mirror."""
    delta = _delta(
        [
            {**_user("deploy the release", 1000.0), "_state_db_row_id": 1},
            {**_assistant("on it", 1000.5), "_state_db_row_id": 2},
        ],
        [
            {**_user("deploy the release", 4000.0), "_state_db_row_id": 99},
            {**_assistant("on it", 4000.5), "_state_db_row_id": 98},
        ],
    )

    assert [m["content"] for m in delta] == ["deploy the release", "on it"]


def test_delta_does_not_consume_a_single_ambiguous_row():
    """One equal row is not enough ordered evidence to drop an occurrence."""
    delta = _delta(
        [_user("continue", 1000.0), _assistant("working on it", 1000.5)],
        [_user("continue", 4000.0)],
    )

    assert [m["content"] for m in delta] == ["continue"]


def test_delta_consumed_prefix_stops_the_second_replay_walk(tmp_path, monkeypatch):
    """New rows after a consumed mirror are not re-walked against the start.

    The delta consumes the two-row mirror; the two new rows repeat the saved
    texts exactly.  Without the consumed-prefix hand-off, the replay walk would
    align them one-for-one with the beginning of the saved history and drop
    both (#9368).
    """
    sidecar = [
        _user("deploy the release", 1000.0),
        _assistant("on it", 1000.5),
        _assistant("ready", 1001.0),
    ]
    state = [
        _user("deploy the release", 4000.0),
        _assistant("on it", 4000.5),
        _user("deploy the release", 5000.0),
        _assistant("on it", 5000.5),
    ]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_delta_prefix", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert texts.count("deploy the release") == 2, (surface, texts)
        assert texts.count("on it") == 2, (surface, texts)


def test_worker_continuation_keeps_the_new_row_after_cold_reload(
    tmp_path, monkeypatch
):
    """The identity distinction survives a cold reload and a second continuation."""
    sidecar = [
        _user("deploy the release", 1000.0),
        _assistant("on it", 1000.5),
    ]
    state = [
        _user("deploy the release", 4000.0),
        _assistant("on it", 4000.5),
        _user("deploy the release", 5000.0),
    ]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_second_continuation", tmp_path, monkeypatch
    )
    first = _surface_texts(reloaded, "context_messages")
    assert first.count("deploy the release") == 2, first

    second = models.reconciled_state_db_messages_for_session(
        reloaded,
        prefer_context=True,
        state_messages=[dict(row) for row in state],
    )
    second_texts = [str(m.get("content") or "") for m in second]
    assert second_texts.count("deploy the release") == 2, second_texts


def test_replay_proof_rejects_a_shared_note_heading_alone():
    """A note heading without the producer row proves nothing.

    The image-with-notes row is a rich row whose own parts carry the visible
    text, the image, and the notes.  Two scalars that merely share a note
    heading — or a token — are not one row.
    """
    older = _user("Recall note: the sample is neutral", 1000.0)
    newer = _user(
        "describe this image [screenshot] Recall note: the sample is neutral",
        5000.0,
    )

    assert not models._visible_duplicate_replay_proof(
        older, newer, older["content"], newer["content"]
    )


def test_replay_proof_keeps_the_full_image_with_notes_projection():
    """The complete producer shape proves the pair.

    The note text rides inside the rich row's own parts, so the scalar
    projection carries it too.  The complete row identity — exact clock plus
    the projected parts — is what proves it, not a note heading.
    """
    rich = _native_user(
        "describe this image",
        1000.0,
        notes=("Recall note: the sample is neutral",),
    )
    scalar = _user(_durable_projection(rich["content"]), 1000.0)

    assert models._visible_duplicate_replay_proof(
        rich, scalar, rich["content"], scalar["content"]
    )


# ── the real continuation worker: provider history, cold reload, second turn ─


def test_worker_history_keeps_an_unprovable_repeated_instruction(
    tmp_path, monkeypatch
):
    """The worker's own dedupe must not collapse an unprovable occurrence.

    Merge keeps the newer ``continue`` because no row, projection or ordered
    evidence binds it to the saved one.  The worker then deduplicates the
    provider history by content identity — the exact signal that could not
    decide the pair — so without the merge's own decision riding the row, the
    instruction would be lost one layer later.
    """
    sidecar = [_user("continue", 1000.0), _assistant("working", 1000.5)]
    state = [_user("continue", 4000.0)]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_worker_ambiguous", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert texts.count("continue") == 2, (surface, texts)
        assert texts.count("working") == 1, (surface, texts)

    history = _worker_history(reloaded, state)
    history_texts = [str(m.get("content") or "") for m in history]
    assert history_texts.count("continue") == 2, history_texts
    assert history_texts.count("working") == 1, history_texts


def test_worker_history_keeps_the_rich_image_projection_in_the_prefix(
    tmp_path, monkeypatch
):
    """A rich image row in the prefix must not break ordered alignment.

    The rich and scalar rows of one image turn never share a visible key, so a
    key-only prefix walk stops there.  The row-aware rule keeps the run aligned
    on the complete image projection, and the worker's history carries each
    row once.
    """
    rich = _native_user("Describe this image", 100.0)
    scalar = _user(_durable_projection(rich["content"]), 100.0)
    sidecar = [rich, _user("continue", 100.5), _assistant("working", 101.0)]
    state = [scalar, _user("continue", 100.5), _assistant("working", 101.0)]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_worker_image_prefix", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        rows = list(getattr(reloaded, surface) or [])
        texts = [str(m.get("content") or "") for m in rows]
        assert texts.count("continue") == 1, (surface, texts)
        assert texts.count("working") == 1, (surface, texts)
        assert sum(1 for m in rows if isinstance(m.get("content"), list)) == 1, (
            surface,
            texts,
        )

    history = _worker_history(reloaded, state)
    history_texts = [str(m.get("content") or "") for m in history]
    assert history_texts.count("continue") == 1, history_texts
    assert history_texts.count("working") == 1, history_texts


def test_prefix_alignment_accepts_the_complete_image_projection():
    """The rich/scalar image pair keeps the aligned run going.

    Its visible keys never compare equal (structured vs scalar), so a key-only
    walk would stop at position zero and deny every later row its ordered
    evidence.  The row-aware rule treats the exact image projection as an
    aligned position.
    """
    rich = _native_user("Describe this image", 100.0)
    scalar = _user(_durable_projection(rich["content"]), 100.0)
    sidecar = [rich, _user("continue", 100.5), _assistant("working", 101.0)]
    state = [scalar, _user("continue", 100.5), _assistant("working", 101.0)]

    run = models._ordered_visible_mirror_run(
        state,
        [
            models._session_message_visible_key(row, normalize_workspace_prefix=True)
            for row in sidecar
        ],
        sidecar_visible_messages=sidecar,
    )

    assert run == 3


def test_worker_history_keeps_the_image_with_notes_projection(
    tmp_path, monkeypatch
):
    """The complete image-with-notes row collapses once, through the worker."""
    rich = _native_user(
        "Describe this image",
        100.0,
        notes=("Recall note: the sample is neutral.",),
    )
    scalar = _user(_durable_projection(rich["content"]), 100.0)

    reloaded = _persist_through_worker(
        [rich], [scalar], "i9368_worker_image_notes", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        rows = list(getattr(reloaded, surface) or [])
        assert len(rows) == 1, (surface, rows)
        assert rows[0]["content"] == rich["content"], (surface, rows)


def test_worker_history_keeps_the_new_row_after_cold_reload_and_second_continuation(
    tmp_path, monkeypatch
):
    """The identity distinction survives both saved histories and a new turn.

    Drives the worker's real history build twice: the first continuation
    saves ``messages`` and ``context_messages``, a cold reload re-reads them,
    and a second continuation reconciles the same state.db rows again.  The
    newer instruction must be present exactly once at every checkpoint.
    """
    sidecar = [_user("deploy the release", 1000.0), _assistant("on it", 1000.5)]
    state = [
        _user("deploy the release", 4000.0),
        _assistant("on it", 4000.5),
        _user("deploy the release", 5000.0),
    ]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_worker_second_continuation", tmp_path, monkeypatch
    )

    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert texts.count("deploy the release") == 2, (surface, texts)
        assert texts.count("on it") == 1, (surface, texts)

    first_history = _worker_history(reloaded, state)
    first_texts = [str(m.get("content") or "") for m in first_history]
    assert first_texts.count("deploy the release") == 2, first_texts
    assert first_texts.count("on it") == 1, first_texts

    # Another continuation over the same state.db rows: the replayed prefix is
    # absorbed, the newer row is neither lost nor duplicated.
    second_history = _worker_history(reloaded, state)
    second_texts = [str(m.get("content") or "") for m in second_history]
    assert second_texts.count("deploy the release") == 2, second_texts
    assert second_texts.count("on it") == 1, second_texts


def test_delta_keeps_repeated_continue_after_mirrored_prefix():
    """An exact visible-key repeat after a proved prefix is still a new turn."""
    sidecar = [_user("continue", 1000.0), _assistant("first answer", 1001.0)]
    state = [
        _user("continue", 4000.0),
        _assistant("first answer", 4001.0),
        _user("continue", 5000.0),
        _assistant("second answer", 5001.0),
    ]
    session = models.Session(
        session_id="i9368_repeated_continue",
        workspace="/fixture",
        messages=list(sidecar),
        context_messages=list(sidecar),
        model="test-model",
        model_provider="test-provider",
    )
    merged = models.reconciled_state_db_messages_for_session(
        session, prefer_context=True, state_messages=state
    )
    texts = [str(m.get("content") or "") for m in merged]
    assert texts.count("continue") == 2, texts
    assert "first answer" in texts and "second answer" in texts, texts


def test_worker_keeps_the_reviewed_screenshot_prose_shape(tmp_path, monkeypatch):
    """The reviewer's exact scalar prose pair must not be treated as an image."""
    older = _user("describe this image", 1000.0)
    newer_text = "describe this image [screenshot] now use the red area"
    newer = _user(newer_text, 5000.0)
    sidecar = [older, _assistant("old answer", 1000.5)]
    state = [newer, _assistant("new answer", 5000.5)]

    reloaded = _persist_through_worker(
        sidecar, state, "i9368_screenshot_review_shape", tmp_path, monkeypatch
    )
    for surface in ("messages", "context_messages"):
        texts = _surface_texts(reloaded, surface)
        assert newer_text in texts, (surface, texts)
        assert texts.count("describe this image") == 1, (surface, texts)


def test_prefix_alignment_stops_at_different_assistant_tool_calls():
    """Unequal visible keys may be projections, never different tool calls."""
    sidecar = [
        _user("continue", 999.9),
        {
            "role": "assistant",
            "content": "",
            "timestamp": 1000.1,
            "tool_calls": [
                {"id": "call_A", "function": {"name": "shell", "arguments": "{}"}}
            ],
        },
    ]
    state = [
        _user("continue", 1000.2),
        {
            "role": "assistant",
            "content": "",
            "timestamp": 1000.8,
            "tool_calls": [
                {"id": "call_B", "function": {"name": "shell", "arguments": "{}"}}
            ],
        },
    ]
    run = models._ordered_visible_mirror_run(
        state,
        [models._session_message_visible_key(row) for row in sidecar],
        sidecar_visible_messages=sidecar,
    )
    assert run == 1, (
        "the empty assistant rows share text and a second but call different "
        f"tools; they must not complete a two-row mirror run (got {run})"
    )
    merged = _merge(sidecar, state)
    assert sum(1 for row in merged if row.get("content") == "continue") == 2, merged
    assert {row["tool_calls"][0]["id"] for row in merged if row.get("tool_calls")} == {
        "call_A", "call_B"
    }, merged

def test_prefix_alignment_stops_at_a_durable_row_conflict():
    """A conflicting row id ends the aligned run instead of lending it proof.

    Two position-aligned rows with different durable ids are different rows;
    they must not count as an ordered mirror prefix, and the rows after them
    must not inherit alignment evidence.
    """
    sidecar = [
        {**_user("deploy the release", 1000.0), "_state_db_row_id": 1},
        {**_assistant("on it", 1000.5), "_state_db_row_id": 2},
    ]
    state = [
        {**_user("deploy the release", 4000.0), "_state_db_row_id": 99},
        {**_assistant("on it", 4000.5), "_state_db_row_id": 98},
    ]

    run = models._ordered_visible_mirror_run(
        state,
        [
            models._session_message_visible_key(row, normalize_workspace_prefix=True)
            for row in sidecar
        ],
        sidecar_visible_messages=sidecar,
    )

    assert run == 0


# ── actual continuation worker: recorded Agent boundary + two cold reloads ──


def _flatten_message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            "[screenshot]" if part.get("type") == "image_url" else str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
        )
    return str(content or "")


def _actual_worker_harness(sidecar, state, session_id, tmp_path, monkeypatch):
    """Install an isolated store and drive the real streaming worker twice.

    Only the provider boundary is replaced: ``RecordingAgent.run_conversation``
    records the exact ``conversation_history`` WebUI hands to the Agent and
    appends the completed turn to the real temporary SQLite store, matching the
    producer contract.  Reconciliation, history projection, deduplication,
    settlement, sidecar save, and cold reload all run through production code.
    """
    import copy
    import queue
    from collections import OrderedDict

    import api.config as config
    import api.profiles as profiles
    import api.routes as routes
    import api.streaming as streaming
    from tests.test_webui_state_db_reconciliation import (
        _append_state_db_rows,
        _make_state_db,
    )

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "state.db"
    index_file = state_dir / "session_index.json"

    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path, raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: db_path, raising=False)
    monkeypatch.setattr(config, "STATE_DIR", state_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)

    for module in (config, streaming):
        for name in (
            "STREAMS",
            "CANCEL_FLAGS",
            "AGENT_INSTANCES",
            "SESSION_AGENT_LOCKS",
            "SESSION_AGENT_CACHE",
            "STREAM_PARTIAL_TEXT",
            "STREAM_REASONING_TEXT",
            "STREAM_LIVE_TOOL_CALLS",
        ):
            registry = getattr(module, name, None)
            if isinstance(registry, dict):
                registry.clear()

    session = models.Session(
        session_id=session_id,
        workspace=str(tmp_path),
        messages=copy.deepcopy(sidecar),
        context_messages=copy.deepcopy(sidecar),
        model="test-model",
        model_provider="test-provider",
    )
    session.save(touch_updated_at=False)
    models.SESSIONS[session_id] = session
    _make_state_db(db_path, session_id, state)

    histories = []

    class RecordingAgent:
        def __init__(self, **_kwargs):
            self.session_id = session_id
            self.platform = "webui"
            self.model = "test-model"
            self.context_compressor = None
            self.ephemeral_system_prompt = None
            self.session_prompt_tokens = 0
            self.session_completion_tokens = 0
            self.session_estimated_cost_usd = None
            self.session_cache_read_tokens = 0
            self.session_cache_write_tokens = 0
            self._last_error = None

        def run_conversation(
            self,
            user_message,
            conversation_history=None,
            persist_user_message=None,
            persist_user_timestamp=None,
            **kwargs,
        ):
            turn = len(histories) + 1
            history = copy.deepcopy(list(conversation_history or []))
            histories.append(history)
            stamp = float(persist_user_timestamp or (6000.0 + turn))
            answer = f"actual continuation answer {turn}"
            user_row = {
                "role": "user",
                "content": persist_user_message,
                "timestamp": stamp,
            }
            assistant_row = {
                "role": "assistant",
                "content": answer,
                "timestamp": stamp + 0.1,
            }
            _append_state_db_rows(db_path, session_id, [user_row, assistant_row])
            return {
                "completed": True,
                "final_response": answer,
                "messages": history + [user_row, assistant_row],
                "current_turn_user_idx": len(history),
            }

        def interrupt(self, _message):
            return None

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: RecordingAgent)
    # The recording Agent owns the SQLite append above; do not open a second
    # Hermes SessionDB against the shared test home.
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(
        streaming, "resolve_model_provider", lambda *args, **kwargs: ("test-model", None, None)
    )
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])

    def run_turn(message, started_at):
        config.SESSION_AGENT_CACHE.clear()
        models.SESSIONS.pop(session_id, None)
        current = models.Session.load(session_id)
        assert current is not None, "cold reload before continuation lost the session"
        models.SESSIONS[session_id] = current
        stream_id = f"{session_id}-actual-{len(histories)}"
        routes._prepare_chat_start_session_for_stream(
            current,
            msg=message,
            attachments=[],
            workspace=str(tmp_path),
            model="test-model",
            model_provider=None,
            stream_id=stream_id,
            started_at=started_at,
        )
        config.STREAMS[stream_id] = queue.Queue()
        before = len(histories)
        try:
            streaming._run_agent_streaming(
                session_id,
                message,
                "test-model",
                str(tmp_path),
                stream_id,
                [],
            )
        finally:
            config.STREAMS.pop(stream_id, None)
        assert len(histories) == before + 1, "actual worker did not reach the Agent boundary"
        models.SESSIONS.pop(session_id, None)
        reloaded = models.Session.load(session_id)
        assert reloaded is not None, "cold reload after continuation lost the session"
        return reloaded, histories[-1]

    return run_turn, histories


@pytest.mark.requires_agent_modules
@pytest.mark.parametrize(
    "scenario",
    [
        "same_second",
        "screenshot_prose",
        "ordinary_control",
        "repeated_continue",
        "image_with_notes",
    ],
)
def test_actual_continuation_worker_preserves_identity_across_cold_reload(
    tmp_path, monkeypatch, scenario
):
    """The real worker and recorded model-history boundary keep the right rows.

    Each case runs two actual continuations.  After each one, both persisted
    histories are cold-loaded and checked; the second recorded history must also
    contain the first completed turn, proving the second continuation really
    consumed the first one's saved state.
    """
    if scenario == "same_second":
        sidecar = [_user("yes", 1000.1), _assistant("ok", 1000.5)]
        state = [_user("yes, push the release", 1000.9)]
        expected_text = "yes, push the release"
        expected_count = 1
    elif scenario == "screenshot_prose":
        sidecar = [_user("yes", 1000.0), _assistant("ok", 1000.5)]
        state = [_user("yes, document the literal [screenshot] token in the README", 5000.0)]
        expected_text = "yes, document the literal [screenshot] token in the README"
        expected_count = 1
    elif scenario == "ordinary_control":
        sidecar = [_user("yes", 1000.0), _assistant("ok", 1000.5)]
        state = [_user("yes, push it to the release branch", 5000.0)]
        expected_text = "yes, push it to the release branch"
        expected_count = 1
    elif scenario == "repeated_continue":
        sidecar = [_user("continue", 1000.0), _assistant("working", 1000.5)]
        state = [
            _user("continue", 4000.0),
            _assistant("working", 4000.5),
            _user("continue", 5000.0),
        ]
        expected_text = "continue"
        expected_count = 2
    else:
        rich = _native_user(
            "Describe this image",
            100.0,
            notes=("Recall note: the sample is neutral.",),
        )
        sidecar = [rich]
        state = [_user(_durable_projection(rich["content"]), 100.0)]
        expected_text = "Describe this image"
        expected_count = 1

    run_turn, histories = _actual_worker_harness(
        sidecar, state, f"i9368_actual_{scenario}", tmp_path, monkeypatch
    )

    first, first_history = run_turn("first actual continuation", 6000.0)
    second, second_history = run_turn("second actual continuation", 7000.0)
    assert len(histories) == 2

    checkpoints = [
        ("first recorded history", first_history),
        ("first cold messages", first.messages),
        ("first cold context_messages", first.context_messages),
        ("second recorded history", second_history),
        ("second cold messages", second.messages),
        ("second cold context_messages", second.context_messages),
    ]
    for name, rows in checkpoints:
        texts = [_flatten_message_text(row.get("content")) for row in rows or []]
        assert sum(text.count(expected_text) for text in texts) == expected_count, (
            name,
            texts,
        )
        if scenario == "image_with_notes":
            assert sum(
                "Recall note: the sample is neutral." in text for text in texts
            ) == 1, (name, texts)

    second_texts = [_flatten_message_text(row.get("content")) for row in second_history]
    assert sum("first actual continuation" in text for text in second_texts) == 1, (
        second_texts
    )
    assert sum("actual continuation answer 1" in text for text in second_texts) == 1, (
        second_texts
    )
    for rows in (second.messages, second.context_messages):
        texts = [_flatten_message_text(row.get("content")) for row in rows or []]
        assert sum("second actual continuation" in text for text in texts) == 1, texts
        assert sum("actual continuation answer 2" in text for text in texts) == 1, texts