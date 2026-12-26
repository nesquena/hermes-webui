"""#9497 CR r4: the list builder's lineage pass must not consume deferred reconciliation.

The count overlay inside ``all_sessions(include_lineage_metadata=False)``
performs the bounded transcript reconciliation: a row the per-build wall-clock
budget could not walk is retained for priority retry on a later build, and a
completed walk records its proved visible total for the exact source revision.

The route's ordinary list builder then runs a *second* overlay,
``_enrich_sidebar_lineage_metadata(scoped)`` (``api/routes.py``), which supplies
source/lineage metadata only -- no message counts.  That overlay used to prune
the proved-total registry and claim (and therefore consume) the pending
retries before determining whether it had count metadata at all.  The retried
rows were dropped on the floor, so repeated normal list-builder builds reported
``2, 2, 2, 2, 2, 2`` for the tail where model-only builds reported
``2, 3, 3, 3, 3, 3``.

The contract pinned here:

* a source/title/lineage-only overlay never consumes deferred retries and
  never prunes proved totals;
* an overlay over a partial row set (e.g. a filtered or paged sidebar view)
  goes through the partial entry point and is not a complete store census: it
  never deletes proved totals for sessions absent from its row set, even when
  it carries count metadata; the lineage and old-fork overlays do exactly that;
* a full-store census count overlay still prunes proved totals for sessions
  that no longer exist (real cleanup stays);
* the repeated real list-builder schedule -- the count overlay followed by the
  real lineage pass -- retains the corrected visible count just like the
  model-only schedule.
"""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict

import pytest

from api import models

SIDEBAR_RECONCILE_BUDGET = "HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS"


# ---------------------------------------------------------------------------
# registry isolation


@pytest.fixture(autouse=True)
def _isolate_reconcile_registries():
    deferred = dict(models._SIDEBAR_RECONCILE_DEFERRED)
    proved = dict(models._SIDEBAR_RECONCILE_PROVED)
    models._SIDEBAR_RECONCILE_DEFERRED.clear()
    models._SIDEBAR_RECONCILE_PROVED.clear()
    yield
    models._SIDEBAR_RECONCILE_DEFERRED.clear()
    models._SIDEBAR_RECONCILE_DEFERRED.update(deferred)
    models._SIDEBAR_RECONCILE_PROVED.clear()
    models._SIDEBAR_RECONCILE_PROVED.update(proved)


# ---------------------------------------------------------------------------
# unit-level shapes -- the row/metadata the sidebar overlay receives.


def _row(sid, *, count=10, visible=10, **extra):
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


def _meta(*, raw=20, active=20):
    return {
        "_state_db_source": "webui",
        "_state_db_message_count": raw,
        "_state_db_active_message_count": active,
        "_state_db_last_message_at": 200.0,
    }


def _grown(sids):
    rows, metadata = [], {}
    for sid in sids:
        rows.append(_row(sid))
        metadata[sid] = _meta()
    return rows, metadata


class _Walk:
    """Records the order in which rows are reconciled; each walk spends budget."""

    def __init__(self, result=12, seconds=0.2):
        self.result = result
        self.seconds = seconds
        self.order: list[str] = []

    def __call__(self, session_id, **_kwargs):
        self.order.append(session_id)
        time.sleep(self.seconds)
        return self.result


def _pin_store(monkeypatch, store="store-a/state.db"):
    import api.profiles as profiles

    monkeypatch.setattr(models, "_active_state_db_path", lambda: store, raising=False)
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default", raising=False)
    return store


# ---------------------------------------------------------------------------
# (1) defect: a lineage-only overlay must not consume the pending retry.


def test_lineage_only_overlay_does_not_consume_the_deferred_retry(monkeypatch):
    store = _pin_store(monkeypatch)
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    rows, metadata = _grown(["a-first", "a-tail"])
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    assert walk.order == ["a-first"], "control: the budget defers the tail"
    assert (store, "a-tail") in models._SIDEBAR_RECONCILE_DEFERRED

    # The route's lineage pass carries source/lineage metadata only: no counts.
    models._enrich_sidebar_lineage_metadata([dict(r) for r in rows])

    assert (store, "a-tail") in models._SIDEBAR_RECONCILE_DEFERRED, (
        "a source/lineage-only overlay cannot perform the deferred transcript "
        "reconciliation and must leave the retained retry pending"
    )

    rows2, metadata2 = _grown(["a-first", "a-tail"])
    models._apply_sidebar_state_db_override_rows(rows2, metadata2)
    assert walk.order[1] == "a-tail", (
        "the retry retained by the count overlay must still be walked first on "
        f"the next count build; walked {walk.order}"
    )


# ---------------------------------------------------------------------------
# (2) defect: a source-only overlay must not consume the pending retry either.


def test_source_only_overlay_does_not_consume_the_deferred_retry(monkeypatch):
    store = _pin_store(monkeypatch)
    walk = _Walk()
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", walk)
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0.05")

    rows, metadata = _grown(["a-first", "a-tail"])
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    assert walk.order == ["a-first"]
    assert (store, "a-tail") in models._SIDEBAR_RECONCILE_DEFERRED

    source_meta = {
        "a-tail": {
            "_state_db_source": "webui",
            "_state_db_source_tag": "webui",
            "_state_db_raw_source": "webui",
            "_state_db_session_source": "webui",
            "_state_db_source_label": "WebUI",
        },
    }
    models._apply_sidebar_state_db_override_metadata([_row("a-tail")], source_meta)

    assert (store, "a-tail") in models._SIDEBAR_RECONCILE_DEFERRED, (
        "a source/title-only overlay has no message counts and must not consume "
        "the reconciliation work it cannot perform"
    )


# ---------------------------------------------------------------------------
# (3) defect: a partial lineage overlay must not prune unrelated proved totals.


def test_partial_lineage_overlay_does_not_prune_an_unrelated_proved_total(monkeypatch):
    store = _pin_store(monkeypatch)
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-a", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows([row], {"proved-a": _meta(raw=3, active=3)})
    assert row["visible_message_count"] == 3, "control: the walk proved the total"
    assert (store, "proved-a") in models._SIDEBAR_RECONCILE_PROVED

    # A partial row set -- e.g. the route's visible/filtered/paged subset -- that
    # does not include proved-a is not a complete store census.
    models._enrich_sidebar_lineage_metadata([_row("other-b", count=2, visible=2)])

    assert (store, "proved-a") in models._SIDEBAR_RECONCILE_PROVED, (
        "an overlay over a partial row set must not delete proved totals for "
        "sessions that are simply outside its view"
    )
    monkeypatch.setenv(SIDEBAR_RECONCILE_BUDGET, "0")
    deferred = _row("proved-a", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows(
        [deferred], {"proved-a": _meta(raw=3, active=3)}
    )
    assert deferred["visible_message_count"] == 3, (
        "the preserved proof must still be re-applied on a later deferred build"
    )


# ---------------------------------------------------------------------------
# (4) defect: even a count-carrying overlay is not a census if rows are partial.


def test_partial_count_overlay_does_not_prune_an_unrelated_proved_total(monkeypatch):
    store = _pin_store(monkeypatch)
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-a", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows([row], {"proved-a": _meta(raw=3, active=3)})
    assert (store, "proved-a") in models._SIDEBAR_RECONCILE_PROVED

    # A partial-row-set count overlay is not a census: the partial entry point
    # applies the counts without pruning store-wide proved totals.
    models._apply_sidebar_state_db_override_metadata_partial(
        [_row("other-b", count=2, visible=2)],
        {"other-b": _meta(raw=2, active=2)},
    )

    assert (store, "proved-a") in models._SIDEBAR_RECONCILE_PROVED, (
        "a partial row set must not be treated as a complete store census for "
        "deleting unrelated proved totals"
    )


# ---------------------------------------------------------------------------
# (5) control: the full-store census count overlay still cleans up.


def test_full_census_count_overlay_still_prunes_proved_totals_of_removed_rows(monkeypatch):
    store = _pin_store(monkeypatch)
    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", lambda *_a, **_k: 3)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    row = _row("proved-a", count=2, visible=2)
    models._apply_sidebar_state_db_override_rows([row], {"proved-a": _meta(raw=3, active=3)})
    assert (store, "proved-a") in models._SIDEBAR_RECONCILE_PROVED

    # The complete store row set no longer lists proved-a: the row is gone.
    models._apply_sidebar_state_db_override_rows(
        [_row("other-b", count=2, visible=2)],
        {"other-b": _meta(raw=2, active=2)},
    )

    assert (store, "proved-a") not in models._SIDEBAR_RECONCILE_PROVED, (
        "real full-store cleanup must still drop proved totals for sessions "
        "that are absent from the complete census"
    )


# ---------------------------------------------------------------------------
# (6) defect (end to end): the repeated real list-builder schedule.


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


def test_real_list_builder_retains_the_proved_tail_count_across_repeated_builds(
    monkeypatch, tmp_path,
):
    _seed_pair(monkeypatch, tmp_path)
    _install_charged_clock(monkeypatch)
    monkeypatch.delenv(SIDEBAR_RECONCILE_BUDGET, raising=False)

    seen = [_builder_visible("probe-tail") for _ in range(6)]

    assert seen[1] == 3, f"control: the retry build must reconcile the row, saw {seen}"
    assert seen[1:] == [3] * (len(seen) - 1), (
        "the ordinary list builder (count overlay followed by its real lineage "
        "pass) must retain the proved visible count across later deferred "
        f"builds; the row rolled back: {seen}"
    )
