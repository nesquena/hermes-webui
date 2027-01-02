from api.models import (
    _deduplicate_steer_replay_messages,
    merge_session_messages_append_only,
)
from api.streaming import _strip_oob_markers_from_messages


def test_plain_sidecar_steer_and_typed_durable_oob_row_reconcile_once():
    """A display-side steer must not be appended again from state.db."""
    timestamp = 1798700843.2542048
    prompt = {"role": "user", "content": "prompt", "timestamp": timestamp - 2}
    response = {"role": "assistant", "content": "response", "timestamp": timestamp + 1}
    sidecar_steer = {
        "role": "user",
        "content": "Steer 2",
        "display_kind": "steer",
        "timestamp": timestamp,
        "steer_id": "138", "session_id": "sess",
    }
    durable_steer = {
        "id": 97614,
        "role": "user",
        "content": (
            "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\n"
            "Steer 2\n"
            "[/OUT-OF-BAND USER MESSAGE]"
        ),
        "display_kind": "steer",
        "timestamp": timestamp,
        "steer_id": "138", "session_id": "sess",
        "message_uid": "952faa0c9bac4410b22f00149c4d07f0",
        "display_order": 97614,
    }

    merged = merge_session_messages_append_only(
        [prompt, sidecar_steer, response],
        [prompt, durable_steer, response],
        incoming_provenance="state_db", session_id="sess",
    )
    _strip_oob_markers_from_messages(merged)

    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 1, f"expected one steer row, got {len(steers)}: {merged}"


def test_existing_identical_sidecar_steer_copies_are_reconciled_with_durable_row():
    """The live sidecar can already contain a settlement replay copy."""
    timestamp = 1798700843.2542048
    prompt = {"role": "user", "content": "prompt", "timestamp": timestamp - 2}
    response = {"role": "assistant", "content": "response", "timestamp": timestamp + 1}
    sidecar_steer = {
        "role": "user",
        "content": "Steer 2",
        "display_kind": "steer",
        "timestamp": timestamp,
        "steer_id": "138", "session_id": "sess",
    }
    durable_steer = {
        "id": 97614,
        "role": "user",
        "content": (
            "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\n"
            "Steer 2\n"
            "[/OUT-OF-BAND USER MESSAGE]"
        ),
        "display_kind": "steer",
        "timestamp": timestamp,
        "steer_id": "138", "session_id": "sess",
        "message_uid": "952faa0c9bac4410b22f00149c4d07f0",
        "display_order": 97614,
    }

    merged = merge_session_messages_append_only(
        [prompt, dict(sidecar_steer), response, dict(sidecar_steer)],
        [prompt, durable_steer, response],
        incoming_provenance="state_db", session_id="sess",
    )
    _strip_oob_markers_from_messages(merged)

    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 1, f"expected one steer row, got {len(steers)}: {merged}"


def test_ambiguous_or_distinct_steer_rows_are_preserved():
    timestamp = 1798700843.2542048
    without_id = {
        "role": "user", "content": "Steer 2", "display_kind": "steer",
        "timestamp": timestamp,
    }
    other_id = dict(without_id, steer_id="139")
    first_id = dict(without_id, steer_id="138")

    merged = merge_session_messages_append_only(
        [without_id, dict(without_id), other_id, first_id],
        [],
        incoming_provenance="state_db", session_id="sess",
    )

    steers = [m for m in merged if m.get("display_kind") == "steer"]
    assert len(steers) == 4
    assert [m.get("steer_id") for m in steers] == [None, None, "139", "138"]


def test_plain_and_oob_copies_with_same_steer_identity_collapse():
    timestamp = 1798700843.2542048
    plain = {
        "role": "user", "content": "Steer 2", "display_kind": "steer",
        "timestamp": timestamp, "steer_id": "138", "session_id": "sess",
    }
    wrapped = dict(
        plain,
        content=(
            "[OUT-OF-BAND USER MESSAGE — a direct message from the user]\n"
            "Steer 2\n"
            "[/OUT-OF-BAND USER MESSAGE]"
        ),
        message_uid="952faa0c9bac4410b22f00149c4d07f0",
    )

    deduplicated, removed = _deduplicate_steer_replay_messages([plain, wrapped], session_id="sess")

    assert removed == 1
    assert deduplicated == [plain]


def test_same_steer_id_with_different_text_is_not_a_replay():
    timestamp = 1798700843.2542048
    first = {
        "role": "user", "content": "Steer 2", "display_kind": "steer",
        "timestamp": timestamp, "steer_id": "138", "session_id": "sess",
    }
    different = dict(first, content="Steer 3")

    deduplicated, removed = _deduplicate_steer_replay_messages([first, different], session_id="sess")

    assert removed == 0
    assert deduplicated == [first, different]


def test_session_save_deduplicates_only_identified_steer_replays(tmp_path, monkeypatch):
    import json
    import api.models as models

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    timestamp = 1798700843.2542048
    identified = {
        "role": "user", "content": "Steer 2", "display_kind": "steer",
        "timestamp": timestamp, "steer_id": "138", "session_id": "sess",
    }
    unidentified = {
        "role": "user", "content": "Steer 2", "display_kind": "steer",
        "timestamp": timestamp,
    }
    other_id = dict(identified, steer_id="139")
    session = models.Session(
        session_id="steer-replay-save",
        workspace=str(tmp_path),
        messages=[identified, dict(identified), unidentified, dict(unidentified), other_id],
    )

    session.save(touch_updated_at=False, skip_index=True)

    payload = json.loads((session_dir / "steer-replay-save.json").read_text(encoding="utf-8"))
    steers = [m for m in payload["messages"] if m.get("display_kind") == "steer"]
    assert len(steers) == 4
    assert [m.get("steer_id") for m in steers] == ["138", None, None, "139"]
