"""Index rows must not retain a stale profile owner across metadata refresh or upgrade (#9012)."""

from __future__ import annotations

import json
from collections import OrderedDict

import pytest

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


def test_upgrade_persists_complete_row_owner_once(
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

    first = models.all_sessions(include_lineage_metadata=False)
    by_id = {row["session_id"]: row for row in first}
    assert by_id["late-profile"]["profile"] == "work"
    assert json.loads(index_file.read_bytes())[0]["profile"] == "work"

    reads = _track_transcript_parses(monkeypatch)
    second = models.all_sessions(include_lineage_metadata=False)
    by_id_second = {row["session_id"]: row for row in second}
    assert by_id_second["late-profile"]["profile"] == "work"
    assert not reads


def test_refresh_eligible_late_profile_sidecar_keeps_real_owner(tmp_path, monkeypatch):
    """Refresh resolves a late owner without saving duplicate partial repairs."""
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

    sidecar["profile"] = None
    sidecar["title"] = "Restored root session"
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    [changed] = models.all_sessions(include_lineage_metadata=False)
    assert changed["title"] == sidecar["title"]
    assert changed["profile"] == "default"


def test_refresh_hides_unverified_owner_until_sidecar_recovers(tmp_path, monkeypatch):
    index = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index)
    monkeypatch.setattr(models, "SESSIONS", {})

    row = dict(session_id="late-owner", title="Pending", created_at=1.0, updated_at=2.0,
               message_count=1, last_message_at=2.0)
    cached = dict(row, profile="work", has_pending_user_message=True)
    index.write_bytes(json.dumps([cached]).encode())
    path = tmp_path / "late-owner.json"
    # An external writer can put the owner after the metadata-only prefix.
    sidecar = dict(row, messages=[{"role": "user", "content": "hi", "timestamp": 2.0}], profile=42)
    invalid = json.dumps(sidecar).encode()
    path.write_bytes(invalid)

    assert models.all_sessions(include_lineage_metadata=False) == []
    assert path.read_bytes() == invalid
    assert json.loads(index.read_bytes()) == [cached]

    sidecar["profile"] = "personal"
    path.write_bytes(json.dumps(sidecar).encode())
    [restored] = models.all_sessions(include_lineage_metadata=False)
    assert restored["profile"] == "personal"


def _track_transcript_parses(monkeypatch):
    reads = []
    loads = json.loads

    def track(*args, **kwargs):
        data = loads(*args, **kwargs)
        if isinstance(data, dict) and data.get("messages"):
            reads.append(data.get("session_id"))
        return data

    monkeypatch.setattr(json, "loads", track)
    return reads


@pytest.mark.parametrize("layout", ["root", "cached-legacy", "cached-root", "late"])
def test_listing_does_not_reparse_unchanged_transcripts(tmp_path, monkeypatch, layout):
    index_file = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})
    monkeypatch.setattr(models, "_LEGACY_SIDECAR_FACTS", OrderedDict())

    row = dict(session_id=layout, title="Session", created_at=1.0, updated_at=2.0,
               message_count=2, last_message_at=2.0)
    data = dict(row)
    if layout == "root":
        data["profile"] = None
    elif layout.startswith("cached-"):
        del data["message_count"]
    data["messages"] = [{"role": "user", "content": "hi", "timestamp": 1.0},
                        {"role": "assistant", "content": "hello", "timestamp": 2.0}]
    if layout != "root":
        data["profile"] = None if layout == "cached-root" else "work"
        row["has_pending_user_message"] = True
    row["profile"] = data["profile"]
    (tmp_path / f"{layout}.json").write_text(json.dumps(data), encoding="utf-8")
    index_file.write_text(json.dumps([row]), encoding="utf-8")
    if layout.startswith("cached-"):
        assert models._load_session_for_listing(layout).profile == row["profile"]
    elif layout == "late":
        models.all_sessions(include_lineage_metadata=False)

    reads = _track_transcript_parses(monkeypatch)
    for _ in range(2):
        [listed] = models.all_sessions(include_lineage_metadata=False)
        assert listed["profile"] == (row["profile"] or "default")
    assert reads == []


@pytest.mark.parametrize("missing", [False, True])
def test_upgrade_retries_unverified_cached_owner(tmp_path, monkeypatch, missing):
    index_file = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", {})
    monkeypatch.setattr(models, "_LEGACY_SIDECAR_FACTS", OrderedDict())

    sid = "restored"
    path = tmp_path / f"{sid}.json"
    data = dict(session_id=sid, title="Restored", created_at=1.0, updated_at=2.0)
    row = dict(data, message_count=2, last_message_at=2.0, profile=None)
    index_file.write_text(json.dumps([row]), encoding="utf-8")
    data["messages"] = [
        {"role": "user", "content": "hi", "timestamp": 1.0},
        {"role": "assistant", "content": "hello", "timestamp": 2.0},
    ]
    data["profile"] = 42
    if not missing:
        path.write_text(json.dumps(data), encoding="utf-8")
        assert models._load_session_for_listing(sid) is not None
    assert models.all_sessions(include_lineage_metadata=False) == []
    assert json.loads(index_file.read_bytes())[0]["profile"] is None

    # An outside writer finishes restoring the owner after the first poll.
    data["profile"] = "work"
    path.write_text(json.dumps(data), encoding="utf-8")
    [restored] = models.all_sessions(include_lineage_metadata=False)
    assert restored["profile"] == "work"
    assert json.loads(index_file.read_bytes())[0]["profile"] == "work"


@pytest.mark.parametrize("owner", ["work", 42])
def test_recovery_verifies_late_owner_after_index_upgrade(tmp_path, monkeypatch, owner):
    index = tmp_path / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index)
    monkeypatch.setattr(models, "SESSIONS", {})

    row = dict(session_id="anchor", title="Anchor", created_at=1.0, updated_at=2.0,
               message_count=1, last_message_at=2.0, profile="default")
    index.write_text(json.dumps([row]), encoding="utf-8")
    index.with_suffix(".format").write_bytes(b"2")
    messages = [{"role": "user", "content": "hi", "timestamp": 2.0}]
    (tmp_path / "anchor.json").write_bytes(json.dumps(dict(row, messages=messages)).encode())
    # External writers can store the owner beyond the metadata prefix.
    recovered = dict(session_id="late", title="Late", created_at=1.0, updated_at=2.0,
                     message_count=1, last_message_at=2.0, messages=messages, profile=owner)
    path = tmp_path / "late.json"
    original = json.dumps(recovered).encode()
    path.write_bytes(original)

    expected = {"anchor": "default"}
    if owner == "work":
        expected["late"] = "work"
    for _ in range(2):
        listed = models.all_sessions(include_lineage_metadata=False)
        assert {r["session_id"]: r["profile"] for r in listed} == expected
        assert {r["session_id"]: r["profile"] for r in json.loads(index.read_bytes())} == expected
        assert path.read_bytes() == original
