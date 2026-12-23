"""#9497 r6: a budget-deferred row must not lose a visible count it already proved.

The aggregate transcript-walk budget (#9493) stops the sidebar reconciliation
once the per-build wall clock is spent; rows the build could not walk are
retained for a priority retry on the next build (#9497).  Measured through the
two real production paths -- the model path ``all_sessions()`` and the list
builder ``_build_session_list_cache_payload()`` -- a store with two grown rows
that both keep appending flips each row's reported visible count between the
sidecar's stale value and the reconciled total:

  * the row a build walks proves the new source revision;
  * the other row's proved total is bound to the OLD revision, and the next
    build, which defers it behind the first row, drops it back to the
    sidecar's stale count.

Observed on the integration head (charged deterministic clock, default
budget): one row reports ``2, 4, 2, 6, ...`` and the other ``3, 2, 5, 2, ...``
across builds.  Frozen master reconciles every grown row on every build and
reports a monotone sequence there.

The contract pinned here:

* a row whose transcript only grew must never report a lower
  ``visible_message_count`` than a total already proved for it: a deferred
  build re-applies the proved total as a floor while the new source revision
  is a growth of the proved one;
* both production paths (model and list builder) keep that continuity;
* a shrink signal keeps its authority: the archival control below never
  credits archived rows and a truncation boundary is not floored (covered by
  the existing truncation control in the r2 file).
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
    monkeypatch.setenv("HERMES_WEBUI_STATE_DB_OVERRIDE_TOP_N", "50")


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
# (1) defect: both production paths must never lower a growing row's count.


@pytest.mark.parametrize(
    "reader", [_builder_counts, _model_counts], ids=["list-builder", "model"]
)
def test_a_growing_rows_visible_count_never_regresses(monkeypatch, tmp_path, reader):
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
