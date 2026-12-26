"""#9497 r5: a pending count refresh must keep progressing, not repeat its stale count.

A store whose newest row keeps appending must refresh both the newly grown
row and the older pending rows: the sidebar count for an eligible row has to
advance as the transcript advances, never fall back to the sidecar's stale
value between retries.

Measured on the integration head (charged deterministic clock, default
per-build budget, real sidecars + real state.db, no test doubles of the
metadata reader):

  * a row whose completed reconciliation already proved its CURRENT source
    revision is walked again on every build.  It stays "grown" for the growth
    guard (state.db is ahead of the sidecar and nothing persists the sidecar
    count), so it keeps spending the whole per-build budget on a no-op.
  * the pending tail row is therefore deferred on alternating builds, and on
    every deferred build its proof no longer matches the new source revision,
    so the response falls back to the sidecar's stale count: the schedule
    repeats ``2, 4, 2, 6, 2, 8`` instead of advancing.

On frozen master the same schedule walks every grown row on every build and
reports ``3, 4, 5, 6, 7, 8``.

The contract pinned here:

* repeated real list-builder builds and repeated model-only builds report a
  non-decreasing visible count for a growing tail while it is retried, and
  reach the reconciled total (the state.db active count) within the observed
  builds;
* the steady-store control keeps its retained proved count and does not roll
  back either.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


# ---------------------------------------------------------------------------
# registry isolation (the deferral/proof registries are process-wide state).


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


def _state_active_count(tmp, sid):
    conn = sqlite3.connect(str(tmp / "state.db"))
    try:
        cur = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND active = 1", (sid,)
        )
        return int(cur.fetchone()[0])
    finally:
        conn.close()


def _save_sidecar(sid, messages, updated_at):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at,
    ).save(touch_updated_at=False)


def _seed_pair(monkeypatch, tmp):
    """One newer grown row (unchanged after build 0) and one older grown tail."""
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
    """Deterministic budget: every completed reconciliation charges 1.5 s."""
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


def _builder_visible(sid):
    import api.routes as routes

    payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
        include_archived=False,
    )
    hit = [row for row in payload["sessions"] if row.get("session_id") == sid]
    assert hit, f"{sid} missing from the list-builder payload"
    return hit[0].get("visible_message_count")


def _model_visible(sid):
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    hit = [row for row in rows if row.get("session_id") == sid]
    assert hit, f"{sid} missing from the sidebar payload"
    return hit[0].get("visible_message_count")


# ---------------------------------------------------------------------------
# (1) defect: a growing transcript must keep advancing its sidebar count.


@pytest.mark.parametrize("reader", [_builder_visible, _model_visible], ids=["list-builder", "model"])
def test_growing_transcript_keeps_advancing_the_refreshed_count(
    monkeypatch, tmp_path, reader
):
    now = _seed_pair(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = []
    for build in range(6):
        seen.append(reader("probe-tail"))
        if build < 5:
            _append_state_rows(tmp_path, "probe-tail", [
                {"role": "assistant", "content": f"a{2 + build}", "timestamp": now - 240 + build},
            ])
    truth = _state_active_count(tmp_path, "probe-tail")

    assert seen[-1] == truth, (
        f"the repeated refresh schedule must reach the reconciled total {truth}; saw {seen}"
    )
    for idx in range(1, len(seen)):
        assert seen[idx] >= seen[idx - 1], (
            "an eligible row's refreshed count must keep progressing while the store "
            f"appends and the pending retry advances; it fell back at build {idx}: {seen}"
        )


# ---------------------------------------------------------------------------
# (2) control: the steady store still keeps its retained proved count.


def test_steady_store_keeps_the_proved_count_across_repeated_builds(monkeypatch, tmp_path):
    _seed_pair(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = [_model_visible("probe-tail") for _ in range(6)]

    assert seen[1] == 3, f"control: the retry build must reconcile the row, saw {seen}"
    assert seen[1:] == [3] * 5, (
        "with no transcript change the proved count must be retained, not re-derived "
        f"or rolled back: {seen}"
    )
