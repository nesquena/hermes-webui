"""Regression tests for steer acceptance records across session reloads."""

from api.models import Session


def test_session_reload_restores_steer_acceptance_records(tmp_path):
    records = [{"steer_id": "7", "text": "continue"}]
    deleted = ["sess-1:7"]
    session = Session(session_id="sess-1", workspace=str(tmp_path))
    session.steer_ids = records
    session.deleted_steers = deleted

    payload = session.compact()
    assert payload["steer_ids"] == records

    restored = Session(**payload)
    assert getattr(restored, "steer_ids", None) == records
    assert restored.deleted_steers == deleted
    assert restored.compact()["steer_ids"] == records


def test_metadata_only_reload_restores_steer_ids(tmp_path, monkeypatch):
    import api.models as models

    records = [{"steer_id": "7", "text": "continue"}]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()

    session = Session(session_id="sess-1", workspace=str(tmp_path))
    session.steer_ids = records
    session.save(touch_updated_at=False, skip_index=True)
    models.SESSIONS.clear()

    loaded = Session.load_metadata_only("sess-1")
    assert loaded is not None
    assert loaded.steer_ids == records


def test_metadata_only_reload_reads_legacy_steer_ids_after_messages(tmp_path, monkeypatch):
    import json
    import api.models as models

    records = [{"steer_id": "7", "text": "continue"}]
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    (session_dir / "sess-1.json").write_text(json.dumps({
        "session_id": "sess-1",
        "title": "Test",
        "workspace": str(tmp_path),
        "created_at": 1,
        "updated_at": 1,
        "message_count": 0,
        "visible_message_count": 0,
        "anchor_scene_index": {},
        "messages": [],
        "tool_calls": [],
        "steer_ids": records,
    }), encoding="utf-8")

    loaded = Session.load_metadata_only("sess-1")
    assert loaded is not None
    assert loaded.steer_ids == records
