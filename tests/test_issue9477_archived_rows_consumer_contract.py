"""#9477 gate certificate: archived rows must keep the ``all_sessions`` contract.

Master parity requires archived ``_index.json`` rows to keep the full
``all_sessions()`` contract across backfill, sidecar refresh, and runtime
overlays:

* legacy archived index rows missing ``last_message_at`` and counts are
  backfilled from their sidecar via ``_load_session_for_listing``;
* stale zero-message archived rows whose sidecar is newer are repaired by the
  sidecar-metadata refresh;
* complete, self-contained archived index rows are served from the index with
  ``is_streaming`` stamped and without unnecessary sidecar reads.

These tests drive the real store: real sidecar written by ``Session.save()``,
real ``_index.json``, real ``all_sessions()``. No stubbed pipeline.
"""
from __future__ import annotations

import json
import os

import pytest

from api import models

ROWS = [
    {"id": "u1", "role": "user", "content": "hello", "timestamp": 10.0},
    {"id": "a1", "role": "assistant", "content": "there", "timestamp": 11.0},
    {"id": "u2", "role": "user", "content": "again", "timestamp": 12.0},
]


@pytest.fixture
def store(monkeypatch, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_enrich_sidebar_lineage_metadata", lambda rows: None)
    monkeypatch.setattr(models, "_apply_sidebar_state_db_overrides", lambda rows: None)
    models.SESSIONS.clear()
    try:
        yield models
    finally:
        models.SESSIONS.clear()


def _save(store, sid, title, *, archived=False, messages=ROWS):
    session = store.Session(
        session_id=sid,
        title=title,
        messages=[dict(row) for row in messages],
    )
    session.archived = archived
    session.save()
    return session


def _rewrite_index_row(store, sid, row):
    index = json.loads(store.SESSION_INDEX_FILE.read_text())
    for position, entry in enumerate(index):
        if entry.get("session_id") == sid:
            index[position] = row
            break
    else:
        index.append(row)
    store.SESSION_INDEX_FILE.write_text(json.dumps(index))


def _by_id(rows):
    return {row["session_id"]: row for row in rows}


def test_legacy_archived_row_without_counts_stays_listed(store):
    """A pre-#5854 archived index row has no title/counts; its sidecar does.

    Master parity: ``all_sessions()`` backfills the row (``last_message_at``
    missing) so it is served instead of being dropped as an Untitled/zero row
    by the #1171 keep-filter.
    """
    _save(store, "live", "Live row")
    _save(store, "arch-legacy", "Archived legacy", archived=True)
    _rewrite_index_row(store, "arch-legacy", {"session_id": "arch-legacy", "archived": True})

    rows = _by_id(store.all_sessions(include_lineage_metadata=False))

    assert "arch-legacy" in rows
    assert rows["arch-legacy"]["title"] == "Archived legacy"
    assert rows["arch-legacy"]["message_count"] == 3


def test_stale_zero_archived_row_is_still_repaired_from_its_sidecar(store):
    """A stale zero-count archived row keeps the sidecar's real count.

    ``_row_may_need_sidecar_metadata_refresh`` answers True here (zero count
    with a positive user count and a newer sidecar), so master parity repairs
    it from its sidecar instead of serving ``message_count: 0`` and the old
    ``last_message_at`` to the archived list and to search.
    """
    _save(store, "live", "Live row")
    _save(store, "arch-zero", "Archived zero", archived=True)
    _rewrite_index_row(
        store,
        "arch-zero",
        {
            "session_id": "arch-zero",
            "title": "Archived zero",
            "profile": "default",
            "archived": True,
            "message_count": 0,
            "user_message_count": 3,
            "updated_at": 20,
            "last_message_at": 20,
        },
    )
    # Make the sidecar mtime newer than the indexed logical timestamp.
    os.utime(store.SESSION_DIR / "arch-zero.json", (10_000.0, 10_000.0))

    rows = _by_id(store.all_sessions(include_lineage_metadata=False))

    assert "arch-zero" in rows
    assert rows["arch-zero"]["message_count"] == 3
    assert rows["arch-zero"]["last_message_at"] > 20


def test_complete_archived_row_skips_its_sidecar_and_keeps_its_fields(store, monkeypatch):
    """Master parity: a self-contained archived row is served from the index.

    Control for the two cases above — this row must NOT pay a sidecar read, and
    it must still come back with its index fields and the ``is_streaming`` flag
    ``all_sessions`` stamps on every index row.
    """
    _save(store, "live", "Live row")
    _save(store, "arch-complete", "Archived complete", archived=True)
    _rewrite_index_row(
        store,
        "arch-complete",
        {
            "session_id": "arch-complete",
            "title": "Archived complete",
            "profile": "default",
            "archived": True,
            "message_count": 3,
            "user_message_count": 3,
            "updated_at": 20,
            "last_message_at": 20,
        },
    )

    read_ids: list[str] = []
    original = store.Session.load_metadata_only.__func__

    def _spy(cls, sid, **kwargs):
        read_ids.append(str(sid))
        return original(cls, sid, **kwargs)

    monkeypatch.setattr(store.Session, "load_metadata_only", classmethod(_spy))

    rows = _by_id(store.all_sessions(include_lineage_metadata=False))

    assert "arch-complete" in rows
    assert rows["arch-complete"]["title"] == "Archived complete"
    assert rows["arch-complete"]["message_count"] == 3
    assert rows["arch-complete"]["last_message_at"] == 20
    assert rows["arch-complete"].get("is_streaming") is False
    assert "arch-complete" not in read_ids
