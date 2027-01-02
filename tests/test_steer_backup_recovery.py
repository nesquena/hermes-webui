import json


def _rows():
    timestamp = 1798700843.2542048
    identified = {
        "role": "user",
        "content": "Steer 2",
        "display_kind": "steer",
        "timestamp": timestamp,
        "steer_id": "138",
    }
    unidentified = {
        "role": "user",
        "content": "Steer 2",
        "display_kind": "steer",
        "timestamp": timestamp,
    }
    return identified, unidentified


def test_save_cleans_identified_steer_replays_from_shrink_backup(tmp_path, monkeypatch):
    import api.models as models

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    session_id = "backup-steer-replay"
    identified, unidentified = _rows()
    old_messages = [
        identified,
        dict(identified),
        unidentified,
        dict(unidentified),
    ]
    live_path = session_dir / f"{session_id}.json"
    live_path.write_text(
        json.dumps({"session_id": session_id, "messages": old_messages, "message_count": 4}),
        encoding="utf-8",
    )
    session = models.Session(
        session_id=session_id,
        workspace=str(tmp_path),
        messages=[identified],
    )

    session.save(touch_updated_at=False, skip_index=True)

    backup = json.loads(live_path.with_suffix(".json.bak").read_text(encoding="utf-8"))
    assert len(backup["messages"]) == 3
    assert [m.get("steer_id") for m in backup["messages"]] == ["138", None, None]


def test_recovery_does_not_restore_identified_steer_replays(tmp_path):
    from api.session_recovery import recover_session

    session_id = "recovery-steer-replay"
    live_path = tmp_path / f"{session_id}.json"
    backup_path = live_path.with_suffix(".json.bak")
    identified, _ = _rows()
    live_path.write_text(
        json.dumps({"session_id": session_id, "messages": [identified]}),
        encoding="utf-8",
    )
    backup_path.write_text(
        json.dumps({"session_id": session_id, "messages": [identified, dict(identified)]}),
        encoding="utf-8",
    )

    result = recover_session(live_path)

    assert result["recommend"] == "no_action"
    assert result["restored"] is False
    assert json.loads(live_path.read_text(encoding="utf-8"))["messages"] == [identified]
