import json

from api import models


def test_bad_format_marker_does_not_force_transcript_scans(tmp_path, monkeypatch):
    index = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index)
    monkeypatch.setattr(models, "SESSIONS", {})
    row = dict(session_id="marker", title="Session", created_at=1.0, updated_at=2.0,
               message_count=1, last_message_at=2.0, profile="work")
    transcript = dict(row, messages=[dict(role="user", content="hi", timestamp=2.0)])
    (tmp_path / "marker.json").write_text(json.dumps(transcript), encoding="utf-8")
    index.write_text(json.dumps([row]), encoding="utf-8")
    index.with_suffix(".format").write_bytes(b"\xff")

    reads = []
    loads = json.loads

    def track(*args, **kwargs):
        data = loads(*args, **kwargs)
        if isinstance(data, dict) and data.get("messages"):
            reads.append(data["session_id"])
        return data

    monkeypatch.setattr(json, "loads", track)
    for _ in range(2):
        [listed] = models.all_sessions(include_lineage_metadata=False)
        assert listed["profile"] == "work"
    assert reads == []
