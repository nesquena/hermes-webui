"""#9497 r9: a capped row whose rows were deactivated must not keep a stale proof.

The sidebar overlay reads the expensive state.db message aggregate (raw count,
active count, last-message timestamp) only for the top-N paint-priority rows
(``HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N``, #5132).  A row outside that window
carries the stored ``sessions.message_count`` counter only -- and that counter
is NOT an active-count guarantee: the native persistence API's
``deactivate_message`` verb (``UPDATE messages SET active = 0``) deliberately
leaves it unchanged, so the very same revision arrives for a row whose active
rows shrank.

Measured through the real production readers (``all_sessions()`` and
``_build_session_list_cache_payload()``) against a real native store: a capped
row whose walk proved 6 visible rows keeps reporting 6 on every following
deferred build after two of its rows are deactivated (4 active rows, 6 total,
counter 6).  Pinned-master production walks the row and reports 4.

The contract pinned here:

* a stored proof recorded without an active-count fact is never re-applied on
  the stored counter alone: the active rows are revalidated in the store
  first, and a shrink is honoured;
* the shrink response is bounded: this build keeps only the part the shrink
  cannot have removed (proved total minus the active rows the store lost), the
  stale proof is dropped, and the next build's walk re-proves the row exactly;
* a still-growing capped row keeps its proved floor, and both production
  readers keep the continuity.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"

try:  # the real native persistence API (installed Hermes Agent)
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.core.identity import SessionId
    from persistence_assembly import open_persistence, profile_scope
except ImportError:  # pragma: no cover - agent-dependent
    NewMessage = NewSession = SessionId = None
    open_persistence = profile_scope = None


pytestmark = pytest.mark.skipif(
    open_persistence is None, reason="native Hermes persistence API not available"
)


@pytest.fixture(autouse=True)
def _isolate_reconcile_registries():
    deferred = getattr(models, "_SIDEBAR_RECONCILE_DEFERRED", None)
    proved = getattr(models, "_SIDEBAR_RECONCILE_PROVED", None)
    saved_deferred = dict(deferred) if deferred is not None else None
    saved_proved = dict(proved) if proved is not None else None
    if deferred is not None:
        deferred.clear()
    if proved is not None:
        proved.clear()
    yield
    if deferred is not None:
        deferred.clear()
        deferred.update(saved_deferred or {})
    if proved is not None:
        proved.clear()
        proved.update(saved_proved or {})


def _install_store(monkeypatch, tmp):
    import api.config as config
    import api.profiles as profiles
    import api.routes as routes

    session_dir = tmp / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "_index.json"
    for module in (config, models):
        monkeypatch.setattr(module, "STATE_DIR", tmp, raising=False)
        monkeypatch.setattr(module, "SESSION_DIR", session_dir, raising=False)
        monkeypatch.setattr(module, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp / "state.db", raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp / "state.db", raising=False)
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": False})
    # The deciding fixture setting: only ONE row receives the expensive
    # count/timestamp aggregate; the other row carries the stored counter only.
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "1")


def _native_open(tmp):
    return open_persistence(profile_scope(home=tmp), eager=True)


def _save_sidecar(sid, messages, updated_at):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at,
    ).save(touch_updated_at=False)


def _seed_native_rows(tmp, sid, rows):
    """Write *rows* through the real native persistence API; return their ids."""
    store = _native_open(tmp)
    try:
        store.sessions.create(NewSession(session_id=SessionId(sid), source="webui", model="test-model"))
        return [
            store.messages.append(
                SessionId(sid),
                NewMessage(role=row["role"], content=row.get("content", ""), timestamp=row["timestamp"]),
            )
            for row in rows
        ]
    finally:
        store.close()


def _native_append(tmp, sid, row):
    store = _native_open(tmp)
    try:
        return store.messages.append(
            SessionId(sid),
            NewMessage(role=row["role"], content=row.get("content", ""), timestamp=row["timestamp"]),
        )
    finally:
        store.close()


def _native_deactivate(tmp, sid, row_ids):
    """The native deactivate_message verb: UPDATE messages SET active = 0."""
    store = _native_open(tmp)
    try:
        return [
            store.messages.deactivate_message(SessionId(sid), row_id)
            for row_id in row_ids
        ]
    finally:
        store.close()


def _store_counts(tmp, sid):
    conn = sqlite3.connect(str(tmp / "state.db"))
    try:
        active, total = conn.execute(
            "SELECT COALESCE(SUM(active), 0), COUNT(*) FROM messages WHERE session_id = ?",
            (sid,),
        ).fetchone()
        counter = conn.execute(
            "SELECT message_count FROM sessions WHERE id = ?", (sid,)
        ).fetchone()[0]
        return int(active), int(total), int(counter or 0)
    finally:
        conn.close()


def _install_charged_clock(monkeypatch):
    """Deterministic budget: every completed reconciliation charges 1.5 s.

    The default 1.0 s per-build budget then allows exactly one walk per build,
    so deferral depends only on the order the overlay processes rows, never on
    machine speed.
    """
    real_walk = models._reconciled_visible_count_for_sidebar
    clock = {"t": 1000.0}

    def fake_monotonic():
        return clock["t"]

    def charged_walk(session_id, **kwargs):
        out = real_walk(session_id, **kwargs)
        clock["t"] += 1.5
        return out

    monkeypatch.setattr(models.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", charged_walk)
    return clock


def _builder_counts(sids):
    """One real list-builder build; returns the visible count of each sid."""
    import api.routes as routes

    payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
        include_archived=False,
    )
    by = {row.get("session_id"): row.get("visible_message_count") for row in payload["sessions"]}
    for sid in sids:
        assert sid in by, f"{sid} missing from the list-builder payload"
    return {sid: by[sid] for sid in sids}


def _model_counts(sids):
    """One real model-path build; returns the visible count of each sid."""
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    by = {row.get("session_id"): row.get("visible_message_count") for row in rows}
    for sid in sids:
        assert sid in by, f"{sid} missing from the sidebar payload"
    return {sid: by[sid] for sid in sids}


SIDS = ["probe-new", "probe-old"]


def _seed_one_row_cap(monkeypatch, tmp_path):
    """Two native rows under a one-row count-metadata cap.

    ``probe-new`` is the newer row (index 0 -> the cap row) with two active
    rows; nothing grows it, so the first build's only walk is spent on
    ``probe-old``, which is OUTSIDE the count-metadata window and therefore
    records its proved total against a revision that carries the stored
    counter only.  Returns (row ids of probe-old, now).
    """
    _install_store(monkeypatch, tmp_path)
    now = time.time()
    new_base = now - 60
    new_sidecar = [
        {"role": "user", "content": "new-q1", "timestamp": new_base},
        {"role": "assistant", "content": "new-a1", "timestamp": new_base + 1},
    ]
    _save_sidecar("probe-new", new_sidecar, new_base + 1)
    _seed_native_rows(tmp_path, "probe-new", new_sidecar)

    old_base = now - 400
    old_sidecar = [
        {"role": "user", "content": "old-q1", "timestamp": old_base},
        {"role": "assistant", "content": "old-a1", "timestamp": old_base + 1},
    ]
    _save_sidecar("probe-old", old_sidecar, old_base + 1)
    old_rows = _seed_native_rows(tmp_path, "probe-old", old_sidecar + [
        {"role": "user", "content": f"old-x{i}", "timestamp": old_base + 2 + i}
        for i in range(4)
    ])
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    return old_rows, now


@pytest.mark.parametrize(
    "reader", [_builder_counts, _model_counts], ids=["list-builder", "model"]
)
def test_a_capped_row_does_not_keep_a_proof_the_store_refutes(monkeypatch, tmp_path, reader):
    old_rows, now = _seed_one_row_cap(monkeypatch, tmp_path)

    # Build 1: probe-old is outside the count-metadata window; its walk proves
    # 6 visible rows against the counter-only revision.
    first = reader(SIDS)
    assert first["probe-old"] == 6, f"control: the walk proves the row at 6: {first}"

    # The native deactivation verb makes two of its rows inactive.  The stored
    # counter is deliberately left at 6 (4 active rows, 6 total).
    _native_deactivate(tmp_path, "probe-old", old_rows[-2:])
    active, total, counter = _store_counts(tmp_path, "probe-old")
    assert (active, total, counter) == (4, 6, 6), (
        f"native deactivation contract: 4 active, 6 total, counter 6: {(active, total, counter)}"
    )

    seen = []
    for build in range(4):
        # the other row keeps receiving new work: it stays the cap row and the
        # walk's first row, so the stale-proof row is deferred every build
        _native_append(tmp_path, "probe-new", {
            "role": "assistant", "content": f"new-g{build}", "timestamp": now - 50 + build,
        })
        counts = reader(SIDS)
        seen.append(counts["probe-old"])

    assert seen == [4, 4, 4, 4], (
        "a capped row whose rows were deactivated must not keep the stale proved "
        f"total 6: got {seen}"
    )
    assert reader(SIDS)["probe-old"] == 4


@pytest.mark.parametrize(
    "reader", [_builder_counts, _model_counts], ids=["list-builder", "model"]
)
def test_a_still_growing_capped_row_keeps_its_proved_floor(monkeypatch, tmp_path, reader):
    """Control (the r8 contract): the same store with no deactivation keeps the floor."""
    _old_rows, now = _seed_one_row_cap(monkeypatch, tmp_path)

    first = reader(SIDS)
    assert first["probe-old"] == 6, f"control: the walk proves the row at 6: {first}"

    seen = []
    for build in range(4):
        _native_append(tmp_path, "probe-new", {
            "role": "assistant", "content": f"new-g{build}", "timestamp": now - 50 + build,
        })
        counts = reader(SIDS)
        seen.append(counts["probe-old"])

    assert seen == [6, 6, 6, 6], (
        f"a capped row whose active rows did not shrink keeps its proved floor: {seen}"
    )


# ---------------------------------------------------------------------------
# unit-level shapes -- the exact row/metadata the sidebar overlay receives.


def _row(sid, *, count=2, visible=2, **extra):
    row = {
        "session_id": sid,
        "title": f"Session {sid}",
        "message_count": count,
        "visible_message_count": visible,
        "last_message_at": 100.0,
        "updated_at": 100.0,
    }
    row.update(extra)
    return row


def _full_meta(*, raw, active, last=200.0):
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
        "_state_db_active_message_count": active,
        "_state_db_last_message_at": last,
    }


def _capped_meta(*, raw):
    """The row outside the count-metadata window: stored counter only."""
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
    }


def _skip_without_revalidation_api():
    if not hasattr(models, "_revalidated_capped_sidebar_proofs"):
        pytest.skip("this build has no capped-proof revalidation (pre-fix production)")


def test_an_unreadable_store_keeps_the_proof_and_applies_nothing(monkeypatch, tmp_path):
    _skip_without_revalidation_api()
    store_path = tmp_path / "missing" / "state.db"
    monkeypatch.setattr(
        models, "_active_state_db_path", lambda: store_path, raising=False,
    )
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-missing", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [row], {"proved-missing": _full_meta(raw=6, active=3)},
    )
    assert row["visible_message_count"] == 3, "control: the walk proved the total 3"
    key = (str(store_path), "proved-missing")
    assert key in models._SIDEBAR_RECONCILE_PROVED

    # Outside the window, with the store unreadable: the counter alone proves
    # nothing, so the floor is not applied -- but the record is kept.
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    capped = _row("proved-missing", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [capped], {"proved-missing": _capped_meta(raw=3)},
    )
    assert capped["visible_message_count"] == 2, (
        "an unreadable store must not re-apply the proved floor on the counter alone"
    )
    assert key in models._SIDEBAR_RECONCILE_PROVED, (
        "unknown evidence must not delete the stored proof"
    )


def test_revalidation_is_bounded_per_build_and_rotates(monkeypatch, tmp_path):
    _skip_without_revalidation_api()
    store_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(store_path))
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, timestamp REAL, active INTEGER)"
    )
    limit = models._SIDEBAR_RECONCILE_REVALIDATE_MAX
    total = limit + 3
    metadata = {}
    for i in range(total):
        sid = f"capped-{i:02d}"
        for _ in range(4):
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active) "
                "VALUES (?, 'user', 'm', 1.0, 1)",
                (sid,),
            )
        metadata[sid] = {"_state_db_source": "webui", "_state_db_message_count": 4}
        models._record_proved_sidebar_reconcile(
            sid, str(store_path), (4, None, 0.0, 0, "", False), 4,
        )
    conn.commit()
    conn.close()

    seen: set[str] = set()
    for _build in range(-(-total // limit) + 1):
        got = models._revalidated_capped_sidebar_proofs(metadata, str(store_path))
        assert len(got) <= limit, "revalidation work is bounded per build"
        seen.update(got)
    assert seen == set(metadata), (
        "every capped proof gets a revalidation turn within a bounded number of builds"
    )
