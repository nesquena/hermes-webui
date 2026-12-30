"""#9497 r8: proof retention across the one-row count-metadata cap boundary.

The sidebar overlay reads the expensive state.db message aggregate (raw
count, active count, last-message timestamp) only for the top-N
paint-priority rows (``HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N``, #5132).  Rows
outside that window carry the stored ``sessions.message_count`` counter only,
so a later revision for the same session can lack the active-count and
last-message facts that a proved revision carried.

Measured through the real production readers (``all_sessions()`` and
``_build_session_list_cache_payload()``) with a two-row store and the one-row
cap: the row outside the metadata window reports ``2, 4, 2, 6, 2, 8`` while
its transcripts only grow, because the proved visible-count floor is dropped
when the newer revision has no active-count fact, and the deferred branch
falls back to the sidecar's stale count.  Frozen master walks every grown row
and reports a monotone schedule.

The contract pinned here:

* missing metadata facts are unknown, never a shrink: a proved visible total
  stays a floor while the facts that ARE present contradict growth nowhere;
* a real shrink keeps its authority: an active-domain count that went down
  (archived rows) still drops the floor and is never credited as visible
  growth;
* a row leaving the metadata window keeps the proved count -- the stored
  active-domain counter and the capped-out aggregate raw count are compared in
  a compatible domain;
* both production readers keep the continuity.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


# ---------------------------------------------------------------------------
# registry isolation (the deferral/proof registries are process-wide state;
# they do not exist on frozen master, so the fixture tolerates their absence).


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


# ---------------------------------------------------------------------------
# real store: persisted sidecars, disposable SQLite state.db, real readers.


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
    # The deciding fixture difference: only ONE row receives the expensive
    # count/timestamp aggregate; the other row carries the stored counter only.
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "1")


def _make_state_db(tmp):
    conn = sqlite3.connect(str(tmp / "state.db"))
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, "
        "model TEXT, started_at REAL, message_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, timestamp REAL, tool_call_id TEXT, tool_calls TEXT, "
        "tool_name TEXT, active INTEGER)"
    )
    conn.commit()
    conn.close()


def _append_state_rows(tmp, sid, rows, *, active=1):
    conn = sqlite3.connect(str(tmp / "state.db"))
    try:
        for row in rows:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, active) "
                "VALUES (?, ?, ?, ?, ?)",
                (sid, row["role"], row.get("content", ""), float(row["timestamp"]), active),
            )
        conn.execute(
            "INSERT OR REPLACE INTO sessions (id, source, title, model, started_at, message_count) "
            "VALUES (?, 'webui', ?, 'test-model', 1000.0, "
            "(SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1))",
            (sid, f"Session {sid}", sid),
        )
        conn.commit()
    finally:
        conn.close()


def _save_sidecar(sid, messages, updated_at):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at,
    ).save(touch_updated_at=False)


def _seed_two_grown_rows(monkeypatch, tmp):
    """Two rows, each with a 2-message sidecar and one extra state.db row."""
    _install_store(monkeypatch, tmp)
    _make_state_db(tmp)
    now = time.time()
    for sid, base in (("probe-old", now - 400), ("probe-new", now - 200)):
        sidecar = [
            {"role": "user", "content": f"{sid}-q1", "timestamp": base},
            {"role": "assistant", "content": f"{sid}-a1", "timestamp": base + 1},
        ]
        _save_sidecar(sid, sidecar, base + 1)
        _append_state_rows(tmp, sid, sidecar)
        _append_state_rows(tmp, sid, [
            {"role": "user", "content": f"{sid}-q2", "timestamp": base + 2},
        ])
    return now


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


def _assert_never_regresses(seen):
    for sid, values in seen.items():
        for idx in range(1, len(values)):
            assert values[idx] >= values[idx - 1], (
                f"{sid}: a row whose transcript only grew reported a lower visible "
                f"count at build {idx}: {values}"
            )


# ---------------------------------------------------------------------------
# (1) defect: with the one-row metadata cap both readers must never lower a
# growing row's visible count.


@pytest.mark.parametrize(
    "reader", [_builder_counts, _model_counts], ids=["list-builder", "model"]
)
def test_a_capped_rows_visible_count_never_regresses(monkeypatch, tmp_path, reader):
    sids = ["probe-old", "probe-new"]
    now = _seed_two_grown_rows(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = {sid: [] for sid in sids}
    for build in range(6):
        counts = reader(sids)
        for sid in sids:
            seen[sid].append(counts[sid])
        if build < 5:
            for sid in sids:
                _append_state_rows(tmp_path, sid, [
                    {"role": "assistant", "content": f"g{build}", "timestamp": now - 150 + build},
                ])

    _assert_never_regresses(seen)


# ---------------------------------------------------------------------------
# (2) control: a static store settles on the reconciled total, never below.


def test_static_store_reaches_the_reconciled_total(monkeypatch, tmp_path):
    sids = ["probe-old", "probe-new"]
    _seed_two_grown_rows(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = {sid: [] for sid in sids}
    for _build in range(4):
        counts = _model_counts(sids)
        for sid in sids:
            seen[sid].append(counts[sid])

    _assert_never_regresses(seen)
    assert seen["probe-old"][-1] == 3 and seen["probe-new"][-1] == 3, (
        f"with no transcript change both grown rows must settle at the reconciled total 3: {seen}"
    )


# ---------------------------------------------------------------------------
# (3) control: archived rows are never credited to the visible count.


def test_archived_rows_stay_out_of_the_visible_count(monkeypatch, tmp_path):
    sids = ["probe-old", "probe-new"]
    now = _seed_two_grown_rows(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    # Four archived (active = 0) rows land in each session's state.db: the raw
    # total grows but the visible total must not exceed the three display rows.
    for sid in sids:
        _append_state_rows(
            tmp_path, sid,
            [{"role": "tool", "content": f"arch{i}", "timestamp": now - 100 + i} for i in range(4)],
            active=0,
        )

    for _build in range(4):
        counts = _model_counts(sids)
        for sid in sids:
            assert counts[sid] <= 3, (
                f"archived rows must stay out of the sidebar visible count: {counts}"
            )
    assert _model_counts(sids) == {"probe-old": 3, "probe-new": 3}


# ---------------------------------------------------------------------------
# unit-level shapes -- exactly the row/metadata the sidebar overlay receives.
# The capped row carries the stored sessions.message_count counter only: no
# active-count aggregate, no last-message timestamp.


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


# ---------------------------------------------------------------------------
# (4) defect: a revision that lacks the active/last facts (row outside the
# one-row metadata window) must not by itself undo the proved count.


def test_a_missing_active_fact_does_not_drop_the_proved_count(monkeypatch, tmp_path):
    # #9497 r9: the row outside the count-metadata window is revalidated against
    # the store before its proved floor is re-applied, so the store must be
    # readable and must agree with the proof (3 active rows, 6 stored rows).
    store_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(store_path))
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
        "role TEXT, content TEXT, timestamp REAL, active INTEGER)"
    )
    for i in range(6):
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) "
            "VALUES ('proved-capped', 'user', ?, ?, ?)",
            (f"m{i}", 100.0 + i, 1 if i < 3 else 0),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        models, "_active_state_db_path", lambda: store_path, raising=False,
    )
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3,
    )
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-capped", count=2, visible=2)
    # Inside the window: raw COUNT(*) 6 (3 active + 3 archived), active 3.
    models._apply_sidebar_state_db_override_rows(
        [row], {"proved-capped": _full_meta(raw=6, active=3)},
    )
    assert row["visible_message_count"] == 3, "control: the walk proved the total 3"

    # Outside the window: only the stored active-domain counter (3) arrives.
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    capped = _row("proved-capped", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [capped], {"proved-capped": _capped_meta(raw=3)},
    )
    assert capped["visible_message_count"] == 3, (
        "a revision that lacks the active/last facts because the row left the "
        "count-metadata window must not drop the proved floor; got "
        f"{capped['visible_message_count']}"
    )


# ---------------------------------------------------------------------------
# (5) control: a real active-domain shrink still drops the proved floor.


def test_an_active_domain_shrink_drops_the_proved_count(monkeypatch):
    monkeypatch.setattr(
        models, "_active_state_db_path", lambda: "store-shrink/state.db", raising=False,
    )
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 5,
    )
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-shrunk", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [row], {"proved-shrunk": _full_meta(raw=6, active=5)},
    )
    assert row["visible_message_count"] == 5, "control: the walk proved the total 5"

    # Four rows get archived (active 5 -> 3) and a new row lands (raw 6 -> 7):
    # the raw count grew but the active-domain count dropped.  A fresh walk
    # now reconciles 3; the proved total 5 must not be re-applied.
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3,
    )
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    shrunk = _row("proved-shrunk", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [shrunk], {"proved-shrunk": _full_meta(raw=7, active=3)},
    )
    assert shrunk["visible_message_count"] <= 3 and shrunk["visible_message_count"] != 5, (
        "an archived-row shrink must drop the proved floor instead of keeping "
        f"the old total; got {shrunk['visible_message_count']}"
    )
