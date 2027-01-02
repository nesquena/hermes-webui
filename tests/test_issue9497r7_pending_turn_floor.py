"""#9497 r7: a pending turn must not drop a proved visible-count floor.

The aggregate transcript-walk budget (#9493) defers grown rows past the
per-build wall clock and retains them for priority retry (#9497).  A row whose
walk already proved a visible total keeps that total as a floor on a later
deferred build while its source revision only grew (#9497 r6).

A delegation wakeup turn appends a hidden user row to state.db and stamps the
session's ``pending_user_source``; when the turn settles the pending fields
clear and the visible reply lands.  Neither step lowers the visible total, but
both change the revision tuple.  Measured through the real production readers
(``all_sessions()`` and ``_build_session_list_cache_payload()``) the deferred
build dropped the proof and fell back to the sidecar's stale count: the row
reported 3, then 2, then 3 again.

The contract pinned here: a pending-turn change is not a shrink signal, so a
deferred build keeps the proved floor across the wakeup start and its settle.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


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


def _save_sidecar(sid, messages, updated_at, **kw):
    models.Session(
        session_id=sid, title=f"Session {sid}", workspace="/tmp", model="test-model",
        messages=messages, created_at=updated_at - 10, updated_at=updated_at, **kw,
    ).save(touch_updated_at=False)


def _seed_two_grown_rows(monkeypatch, tmp):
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


def _builder_counts(sids):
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
    rows = models.all_sessions(sidebar_metadata_only=True, include_lineage_metadata=False)
    by = {row.get("session_id"): row.get("visible_message_count") for row in rows}
    for sid in sids:
        assert sid in by, f"{sid} missing from the sidebar payload"
    return {sid: by[sid] for sid in sids}


def _sidecar_messages(sid, base):
    return [
        {"role": "user", "content": f"{sid}-q1", "timestamp": base},
        {"role": "assistant", "content": f"{sid}-a1", "timestamp": base + 1},
    ]


@pytest.mark.parametrize(
    "reader", [_builder_counts, _model_counts], ids=["list-builder", "model"]
)
def test_pending_wakeup_turn_keeps_the_proved_floor(monkeypatch, tmp_path, reader):
    sids = ["probe-old", "probe-new"]
    now = _seed_two_grown_rows(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    # Build 1: one row is walked (proved total 3), the other is deferred.
    first = reader(sids)
    assert first["probe-new"] == 3, f"the walked row must prove its total: {first}"

    # A delegation wakeup turn starts on the walked row: a hidden user row
    # lands in state.db and the session carries the pending source.
    _append_state_rows(tmp_path, "probe-new", [
        {"role": "user", "content": "wakeup", "timestamp": now + 20},
    ])
    _save_sidecar(
        "probe-new",
        _sidecar_messages("probe-new", now - 200),
        now + 19,
        pending_user_source="delegation_wakeup",
    )

    # Build 2: the deferred row is retried first, so the wakeup row is deferred
    # with a changed revision.  Its visible total did not shrink.
    second = reader(sids)
    assert second["probe-new"] >= 3, (
        "a pending wakeup turn only adds a hidden row; the deferred build must "
        f"keep the proved floor instead of the sidecar's stale count: {second}"
    )

    # The wakeup settles: the visible reply lands and the pending fields clear.
    _append_state_rows(tmp_path, "probe-new", [
        {"role": "assistant", "content": "wakeup-reply", "timestamp": now + 30},
    ])
    _save_sidecar(
        "probe-new",
        _sidecar_messages("probe-new", now - 200),
        now + 29,
    )

    third = reader(sids)
    assert third["probe-new"] >= second["probe-new"], (
        "settling the wakeup turn adds a visible reply; the count must not "
        f"regress: {second} -> {third}"
    )
