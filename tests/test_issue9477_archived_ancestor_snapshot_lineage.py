"""#9477 runtime finding: an archived ancestor must not hide a snapshot.

Master parity keeps archived ``_index.json`` rows in the sidecar-metadata
refresh input, so ``_stale_snapshot_metadata_refresh_ids`` sees the archived
parent as the visible non-snapshot member of the lineage group and repairs a
legacy zero-count pre-compression snapshot from its sidecar instead of letting
it drop out of the sidebar and search.

Real store, as in the sibling #9477 contract tests: sidecars written by
``Session.save()``, the snapshot marked by the real
``_preserve_pre_compression_snapshot``, a real ``_index.json`` and a real
``all_sessions()``. The stale zero-count index row and the unavailable
continuation id are the controlled legacy inputs.
"""
from __future__ import annotations

import json
import os

import pytest

from api import models
from api import streaming
from api.streaming import _preserve_pre_compression_snapshot


@pytest.fixture
def store(monkeypatch, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    # The snapshot writer resolves sidecars through its own SESSION_DIR binding.
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_enrich_sidebar_lineage_metadata", lambda rows: None)
    monkeypatch.setattr(models, "_apply_sidebar_state_db_overrides", lambda rows: None)
    models.SESSIONS.clear()
    try:
        yield models
    finally:
        models.SESSIONS.clear()


def _save(store, sid, count, ts, **fields):
    session = store.Session(
        session_id=sid,
        title=sid,
        created_at=ts - 1,
        updated_at=ts + count,
        messages=[
            {
                "id": f"{sid}-{i}",
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"recovered history {i}",
                "timestamp": ts + i,
            }
            for i in range(count)
        ],
        **fields,
    )
    session.save(touch_updated_at=False)
    return session


def _stale_snapshot_store(store, link="parent"):
    """Archived two-message parent; a six-message snapshot child whose index row is stale.

    ``link`` is how the snapshot names the parent: ``parent`` through
    ``parent_session_id``, ``root`` through an explicit ``_lineage_root_id``,
    and ``padded_root`` through an explicit root that the lineage grouping
    strips before use.
    """
    parent = _save(store, "archived-parent", 2, 1000, archived=True)
    fields = {"parent_session_id": parent.session_id} if link == "parent" else {}
    child = _save(store, "snapshot-child", 6, 2000, **fields)
    assert _preserve_pre_compression_snapshot(child, child.session_id, "missing-continuation")

    index = json.loads(store.SESSION_INDEX_FILE.read_text())
    rows = {row["session_id"]: row for row in index}
    # The archived parent is a complete, self-contained row: the #9474 split holds it aside.
    can_hold = getattr(store, "_can_hold_archived_index_row_aside", None)
    if can_hold is not None:
        assert can_hold(rows["archived-parent"])
    # Legacy/incomplete cached snapshot row; the sidecar stays authoritative.
    rows["snapshot-child"].update(
        message_count=0, user_message_count=0, last_message_at=20, updated_at=20,
    )
    if link == "root":
        rows["snapshot-child"]["_lineage_root_id"] = parent.session_id
    elif link == "padded_root":
        rows["snapshot-child"]["_lineage_root_id"] = f" {parent.session_id} "
    store.SESSION_INDEX_FILE.write_text(json.dumps(list(rows.values())))
    os.utime(store.SESSION_DIR / "snapshot-child.json", (10_000.0, 10_000.0))
    store.SESSIONS.clear()
    return parent


@pytest.mark.parametrize("link", ["parent", "root", "padded_root"])
def test_snapshot_with_archived_only_visible_ancestor_is_repaired(store, link):
    _stale_snapshot_store(store, link)

    rows = {row["session_id"]: row for row in store.all_sessions(include_lineage_metadata=False)}

    # Master parity: the repaired snapshot represents the lineage. Without the
    # repair the stale snapshot drops out and the archived ancestor is served
    # in its place.
    assert sorted(rows) == ["snapshot-child"], sorted(rows)
    assert rows["snapshot-child"]["message_count"] == 6


@pytest.mark.parametrize("link", ["parent", "root"])
def test_resident_ancestor_wins_over_its_held_index_row(store, link):
    """An in-memory row for a referenced ancestor wins over its archived index row.

    Master parity: when the ancestor was unarchived and renamed in memory but
    not saved yet, its ``_index.json`` row is still archived, and the
    in-memory overlay must win over the index row during lineage refresh.
    """
    parent = _save(store, "archived-parent", 2, 1000, archived=True)
    fields = {"parent_session_id": parent.session_id} if link == "parent" else {}
    _save(store, "live-child", 4, 2000, **fields)
    if link == "root":
        index = json.loads(store.SESSION_INDEX_FILE.read_text())
        for row in index:
            if row["session_id"] == "live-child":
                row["_lineage_root_id"] = parent.session_id
        store.SESSION_INDEX_FILE.write_text(json.dumps(index))
    store.SESSIONS.clear()
    parent.archived = False
    parent.title = "resident title"
    store.SESSIONS[parent.session_id] = parent

    rows = {row["session_id"]: row for row in store.all_sessions(include_lineage_metadata=False)}

    assert rows["archived-parent"]["title"] == "resident title"
    assert not rows["archived-parent"]["archived"]
    assert rows["live-child"]["message_count"] == 4


def test_held_ancestor_is_not_reread_from_its_sidecar(store, monkeypatch):
    """Master parity: a self-contained archived ancestor does not trigger a sidecar read."""
    _stale_snapshot_store(store)
    read_ids: list[str] = []
    original = store.Session.load_metadata_only.__func__

    def _spy(cls, sid, **kwargs):
        read_ids.append(str(sid))
        return original(cls, sid, **kwargs)

    monkeypatch.setattr(store.Session, "load_metadata_only", classmethod(_spy))

    store.all_sessions(include_lineage_metadata=False)

    assert "archived-parent" not in read_ids
