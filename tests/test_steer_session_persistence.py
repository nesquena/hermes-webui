"""Regression tests for steer acceptance records across session reloads."""
import json
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("records", [None, [{"steer_id": "7", "text": "continue"}]])
def test_metadata_only_legacy_steer_layout_reads_transcript_once(tmp_path, monkeypatch, records):
    import api.models as models

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    sid = "legacy-poll"
    path = session_dir / f"{sid}.json"
    payload = {
        "session_id": sid,
        "title": "Legacy poll",
        "workspace": str(tmp_path),
        "created_at": 1,
        "updated_at": 1,
        "message_count": 1,
        "visible_message_count": 1,
        "anchor_scene_index": {},
        "messages": [{"role": "user", "content": "transcript body"}],
        "tool_calls": [],
    }
    if records is not None:
        payload["steer_ids"] = records
    path.write_text(json.dumps(payload), encoding="utf-8")

    opened = []
    original_open = Path.open

    def counting_open(self, *args, **kwargs):
        if self == path:
            opened.append(self)
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    first = Session.load_metadata_only(sid)
    second = Session.load_metadata_only(sid)
    expected = records or []
    assert first is not None and second is not None
    assert first.steer_ids == expected
    assert second.steer_ids == expected
    assert first.messages == []
    assert second.messages == []
    assert len(opened) == 1, opened

    # A sidecar edit must invalidate the cached legacy IDs.
    payload["steer_ids"] = [{"steer_id": "8", "text": "updated"}]
    path.write_text(json.dumps(payload), encoding="utf-8")
    opened.clear()
    third = Session.load_metadata_only(sid)
    assert third.steer_ids == payload["steer_ids"]
    assert third.messages == []
    assert len(opened) == 1, opened


def test_accepted_delivery_persists_steer_acceptance_record(tmp_path, monkeypatch):
    import api.models as models
    import api.streaming as streaming

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    session = Session(session_id="sess-accept", workspace=str(tmp_path))
    session.save(touch_updated_at=False, skip_index=True)
    monkeypatch.setattr(streaming, "get_session", lambda sid: session)
    monkeypatch.setattr(
        streaming,
        "_deliver_gateway_steer",
        lambda *args: {"accepted": True, "fallback": None, "stream_id": "stream-1"},
    )

    delivered = streaming._deliver_steer_with_tombstone(
        "sess-accept", {}, "continue", steer_id="steer-7"
    )
    assert delivered["accepted"] is True
    assert session.steer_ids == [{"session_id": "sess-accept", "steer_id": "steer-7"}]

    models.SESSIONS.clear()
    loaded = Session.load_metadata_only("sess-accept")
    assert loaded is not None
    assert loaded.steer_ids == [{"session_id": "sess-accept", "steer_id": "steer-7"}]
