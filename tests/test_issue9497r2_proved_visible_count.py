"""#9497 r3: a proved visible count must not fall back on a later deferred build.

The aggregate walk budget (#9493) stops the transcript reconciliation once the
per-build wall clock is spent, and the rows it could not walk are retained for
a priority retry on a later build (#9497). The retry walks the row, reports the
reconciled visible total -- and the next build reloads the sidecar's older
value and, if the budget is spent again before reaching it, reports the older
count once more. Measured through ``all_sessions()`` with a real sidecar and a
real state.db, the same row reports ``2, 3, 2, 3, 2, 3`` across six builds
with no intervening append or truncation: the retry produces a temporary
correction, not retained progress.

The contract pinned here:

* a visible total produced by a completed reconciliation walk is remembered per
  (store, session) together with the source revision it was proved for, and a
  later budget-deferred build re-applies it instead of rolling the row back to
  the sidecar's stale count;
* the proof is bound to the actual store and session (a same-id row reading a
  different state.db never receives it) and to a valid source revision: a
  changed transcript or a truncation boundary invalidates it;
* a deferred row with no proof keeps the count it already had (unchanged);
* the unreadable-source fallback is arithmetic, not a proof: it is never
  retained as a recollected total.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


# ---------------------------------------------------------------------------
# unit-level shapes -- exactly the row/metadata the sidebar overlay receives.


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


def _meta(*, raw=3, active=3):
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
        "_state_db_active_message_count": active,
        "_state_db_last_message_at": 200.0,
    }


def _apply(rows, metadata):
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    return rows


# ---------------------------------------------------------------------------
# end-to-end store: real sidecar files, real SQLite state.db, real all_sessions.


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


def _seed_pair(monkeypatch, tmp):
    """One newer grown row that spends the budget, one older grown tail row.

    ``probe-tail`` has two sidecar messages and a third row appended to
    state.db only: the reconciled visible total is 3 while its own
    ``visible_message_count`` stays 2 until a walk completes.
    """
    _install_store(monkeypatch, tmp)
    _make_state_db(tmp)
    now = time.time()

    filler_sidecar = [
        {"role": "user", "content": "f1", "timestamp": now - 100},
        {"role": "assistant", "content": "f2", "timestamp": now - 99},
    ]
    _save_sidecar("probe-filler", filler_sidecar, now - 99)
    _append_state_rows(tmp, "probe-filler", filler_sidecar)
    _append_state_rows(tmp, "probe-filler", [
        {"role": "user", "content": "f3", "timestamp": now - 90},
        {"role": "assistant", "content": "f4", "timestamp": now - 89},
    ])

    tail_sidecar = [
        {"role": "user", "content": "q1", "timestamp": now - 300},
        {"role": "assistant", "content": "a1", "timestamp": now - 299},
    ]
    _save_sidecar("probe-tail", tail_sidecar, now - 299)
    _append_state_rows(tmp, "probe-tail", tail_sidecar)
    _append_state_rows(tmp, "probe-tail", [
        {"role": "user", "content": "q2", "timestamp": now - 250},
    ])
    return now


def _install_charged_clock(monkeypatch):
    """Deterministic budget: every completed reconciliation charges 1.5 s.

    The default 1.0 s per-build budget then allows exactly one walk per build,
    so which row is deferred depends only on claim order, never on machine
    speed.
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


def _visible(sid):
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    hit = [row for row in rows if row.get("session_id") == sid]
    assert hit, f"{sid} missing from the sidebar payload"
    return hit[0].get("visible_message_count")


# ---------------------------------------------------------------------------
# (1) defect: the corrected count must not roll back on the next deferred build.


def test_a_proved_visible_count_survives_later_deferred_builds(monkeypatch, tmp_path):
    _seed_pair(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = [_visible("probe-tail") for _ in range(6)]

    assert seen[1] == 3, f"control: the retry build must reconcile the row, saw {seen}"
    assert seen[1:] == [3] * (len(seen) - 1), (
        "a visible total proved by a completed reconciliation must be re-applied "
        f"on later budget-deferred builds; the row rolled back: {seen}"
    )


# ---------------------------------------------------------------------------
# (2) control: a deferred row with no proof keeps its previous count.


def test_deferred_row_without_a_proved_count_keeps_its_visible_count(monkeypatch):
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    row = _row("proved-none", count=2, visible=2)
    _apply([row], {"proved-none": _meta(raw=3, active=3)})
    assert row["visible_message_count"] == 2, (
        "nothing was ever proved for this row and revision, so the deferred "
        "branch must keep the count the row already had"
    )


# ---------------------------------------------------------------------------
# (3) defect: a changed transcript invalidates the proof.


def test_a_changed_transcript_invalidates_the_proved_count(monkeypatch, tmp_path):
    now = _seed_pair(monkeypatch, tmp_path)
    clock = _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    # Two builds put the tail on a proved revision: first deferred, then walked.
    assert _visible("probe-tail") == 2
    assert _visible("probe-tail") == 3

    # The transcript advances past the proved revision (a fourth row lands in
    # state.db) while the sidecar still holds the older count.
    _append_state_rows(tmp_path, "probe-tail", [
        {"role": "assistant", "content": "a2", "timestamp": now - 200},
    ])

    # The next build must not re-apply the proved total for the older state
    # revision. The unchanged filler already has a proof covering its own
    # current revision, so the pending row is walked first (#9497 r5) and
    # the response reports the fresh total.
    clock["t"] += 0.0
    deferred = _visible("probe-tail")
    assert deferred == 4, (
        "a proved total for an older state revision must not be re-applied to "
        f"a transcript that has since changed; got {deferred}"
    )

    # With the work budget large enough to walk, the row is reconciled again.
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "1000")
    assert _visible("probe-tail") == 4


# ---------------------------------------------------------------------------
# (4) defect: a truncation boundary invalidates the proof.


def test_a_truncation_boundary_invalidates_the_proved_count(monkeypatch):
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3,
    )
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    row = _row("proved-truncated", count=2, visible=2)
    _apply([row], {"proved-truncated": _meta(raw=3, active=3)})
    assert row["visible_message_count"] == 3, "control: the walk proved the total"

    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    truncated = _row("proved-truncated", count=2, visible=2, truncation_boundary=5)
    _apply([truncated], {"proved-truncated": _meta(raw=3, active=3)})
    assert truncated["visible_message_count"] == 2, (
        "a row whose truncation boundary is set must not inherit a count proved "
        "without that boundary"
    )


# ---------------------------------------------------------------------------
# (5) defect: the proof belongs to the store that proved it.


def test_a_proved_count_never_crosses_to_another_store(monkeypatch):
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3,
    )
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    monkeypatch.setattr(
        models, "_active_state_db_path", lambda: "store-a/state.db", raising=False,
    )
    row = _row("proved-shared", count=2, visible=2)
    _apply([row], {"proved-shared": _meta(raw=3, active=3)})
    assert row["visible_message_count"] == 3, "control: store A proved the total"

    monkeypatch.setattr(
        models, "_active_state_db_path", lambda: "store-b/state.db", raising=False,
    )
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    foreign = _row("proved-shared", count=2, visible=2)
    _apply([foreign], {"proved-shared": _meta(raw=3, active=3)})
    assert foreign["visible_message_count"] == 2, (
        "the same session id reading a different store must not inherit a proof "
        "another store's build produced"
    )


# ---------------------------------------------------------------------------
# (6) control: the unreadable-source fallback is arithmetic, never a proof.


def test_the_unreadable_fallback_is_not_retained_as_a_proved_count(monkeypatch):
    monkeypatch.setattr(
        models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: None,
    )
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)
    row = _row("proved-fallback", count=4, visible=4)
    _apply([row], {"proved-fallback": _meta(raw=8, active=4)})
    assert row["visible_message_count"] == 8, (
        "control: the unreadable-source branch keeps its existing arithmetic"
    )

    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    deferred = _row("proved-fallback", count=4, visible=4)
    _apply([deferred], {"proved-fallback": _meta(raw=8, active=4)})
    assert deferred["visible_message_count"] == 4, (
        "a raw-growth arithmetic fallback is not a reconciled total and must "
        "not be remembered as one"
    )
