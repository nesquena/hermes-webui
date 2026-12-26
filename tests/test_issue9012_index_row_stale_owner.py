"""Index rows must not retain a stale profile owner across metadata refresh or upgrade (#9012)."""

from __future__ import annotations

import json
from collections import OrderedDict

from api import models
from api.models import Session


def test_refresh_replaces_stale_profile_with_sidecar_none(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})

    root_session = Session(
        session_id="root-owned",
        title="Root profile title",
        profile=None,
        messages=[
            {"role": "user", "content": "hi", "timestamp": 1.0},
            {"role": "assistant", "content": "hello", "timestamp": 1.5},
        ],
    )
    root_session.save()

    # Refresh-eligible stale row (message_count is None) holding an old owner.
    stale_row = {
        "session_id": "root-owned",
        "title": "Old title",
        "profile": "work",
        "message_count": None,
    }
    refreshed = models._refresh_index_rows_from_sidecar_metadata(
        [stale_row],
        index_message_counts={},
    )

    assert len(refreshed) == 1
    assert refreshed[0]["title"] == "Root profile title"
    assert refreshed[0]["message_count"] == 2
    assert refreshed[0]["profile"] is None


def test_refresh_updates_profile_to_named_sidecar_owner(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})

    work_session = Session(
        session_id="work-owned",
        title="Work profile title",
        profile="work",
        messages=[
            {"role": "user", "content": "hi", "timestamp": 1.0},
            {"role": "assistant", "content": "hello", "timestamp": 1.5},
        ],
    )
    work_session.save()

    stale_row = {
        "session_id": "work-owned",
        "title": "Old title",
        "profile": None,
        "message_count": None,
    }
    refreshed = models._refresh_index_rows_from_sidecar_metadata(
        [stale_row],
        index_message_counts={},
    )

    assert len(refreshed) == 1
    assert refreshed[0]["title"] == "Work profile title"
    assert refreshed[0]["message_count"] == 2
    assert refreshed[0]["profile"] == "work"


def test_outdated_index_without_format_marker_rebuilds_complete_row_owner_once(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})

    # Sidecar with ``profile`` stored after ``messages`` (the pre-#9006 layout).
    sidecar_path = session_dir / "late-profile.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "session_id": "late-profile",
                "title": "Work late profile",
                "created_at": 1.0,
                "updated_at": 1.6,
                "message_count": 2,
                "messages": [
                    {"role": "user", "content": "hi", "timestamp": 1.0},
                    {"role": "assistant", "content": "hello", "timestamp": 1.6},
                ],
                "profile": "work",
            }
        ),
        encoding="utf-8",
    )
    # Pre-#9006 complete index row with stale ``profile: null`` and no format marker.
    index_file.write_text(
        json.dumps(
            [
                {
                    "session_id": "late-profile",
                    "title": "Work late profile",
                    "created_at": 1.0,
                    "updated_at": 1.6,
                    "last_message_at": 1.6,
                    "message_count": 2,
                    "profile": None,
                }
            ]
        ),
        encoding="utf-8",
    )

    rebuild_calls = 0
    real_write = models._write_session_index

    def _counting_write(updates=None, **kwargs):
        nonlocal rebuild_calls
        if updates is None:
            rebuild_calls += 1
        return real_write(updates=updates, **kwargs)

    monkeypatch.setattr(models, "_write_session_index", _counting_write)

    first = models.all_sessions(include_lineage_metadata=False)
    by_id = {row["session_id"]: row for row in first}
    assert by_id["late-profile"]["profile"] == "work"
    assert rebuild_calls == 1

    # Second poll uses the current format marker and does not rebuild again.
    second = models.all_sessions(include_lineage_metadata=False)
    by_id_second = {row["session_id"]: row for row in second}
    assert by_id_second["late-profile"]["profile"] == "work"
    assert rebuild_calls == 1


def test_refresh_eligible_late_profile_sidecar_keeps_real_owner(tmp_path, monkeypatch):
    """A prefix with message_count but no profile must full-load so refresh keeps 'work'."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})

    partial = {"role": "assistant", "content": "same", "_partial": True}
    sidecar_path = session_dir / "late-refresh.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "session_id": "late-refresh",
                "title": "Late Refresh",
                "created_at": 1.0,
                "updated_at": 1.6,
                "message_count": 3,
                "messages": [
                    {"role": "user", "content": "hi", "timestamp": 1.0},
                    dict(partial),
                    dict(partial),
                ],
                "profile": "work",
            }
        ),
        encoding="utf-8",
    )
    original_bytes = sidecar_path.read_bytes()

    loaded = Session.load_metadata_only("late-refresh")
    assert loaded is not None
    assert loaded._metadata_profile_present is False

    # Refresh-eligible row (missing last_message_at, e.g. after a pending turn).
    refresh_row = {
        "session_id": "late-refresh",
        "title": "Late Refresh",
        "profile": "work",
        "message_count": 3,
        "has_pending_user_message": True,
    }
    monkeypatch.setattr(
        Session,
        "save",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("refresh must never save")),
    )
    refreshed = models._refresh_index_rows_from_sidecar_metadata(
        [refresh_row],
        index_message_counts={"late-refresh": 3},
    )
    assert refreshed[0]["profile"] == "work"
    assert sidecar_path.read_bytes() == original_bytes


def test_pending_row_keeps_late_profile_on_legacy_cache_hit(tmp_path, monkeypatch):
    index_file = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})
    monkeypatch.setattr(models, "_LEGACY_SIDECAR_FACTS", OrderedDict())

    sid = "legacy-late-profile"
    path = tmp_path / f"{sid}.json"
    # A legacy prefix has neither message_count nor anchor_scene_index.
    sidecar = {
        "session_id": sid,
        "title": "Work session",
        "created_at": 1.0,
        "updated_at": 1.6,
        "messages": [
            {"role": "user", "content": "hi", "timestamp": 1.0},
            {"role": "assistant", "content": "hello", "timestamp": 1.6},
        ],
        "profile": "work",
    }
    original_bytes = json.dumps(sidecar).encode("utf-8")
    path.write_bytes(original_bytes)
    # Warm the legacy facts cache through a real read-only listing load.
    assert models._load_session_for_listing(sid).profile == "work"
    row = {
        "session_id": sid,
        "title": "Old title",
        "profile": "work",
        "message_count": 2,
        "last_message_at": 1.6,
        "has_pending_user_message": True,
    }
    index_file.write_text(json.dumps([row]), encoding="utf-8")

    [refreshed] = models.all_sessions(include_lineage_metadata=False)

    assert refreshed["title"] == "Work session"
    assert refreshed["profile"] == "work"
    assert path.read_bytes() == original_bytes
