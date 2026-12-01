"""#9493: GET /api/sessions never returned under a warm cache.

Root cause measured on origin/master: the sidebar builder's transcript
reconciliation walk is unbounded in aggregate. ``_apply_sidebar_state_db_override_rows``
runs one full sidecar+state.db merge for every row whose state.db count grew
(~0.19 s per 1576-message row, measured by the reporter), and every concurrent
request that misses the cache runs its own build. On a store with hundreds of
grown rows one build takes minutes, so requests never answer and each one leaves
an entry in ``_SESSIONS_CACHE_INFLIGHT`` until ``inflight_rebuilds`` ratchets.

These tests pin the two fixes:
  * the reconciliation walk is bounded by an aggregate per-build wall-clock
    budget with the pre-existing raw-delta fallback, and
  * the in-flight marker carries a lease, so an abandoned owner is reclaimed
    instead of pinning the marker forever.
"""

from __future__ import annotations

import threading
import time

import pytest

from api import models
from api import route_session_list_cache as cache
from api import routes


def _key() -> tuple:
    return cache._session_list_cache_key(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
    )


def _grown_rows(count: int) -> tuple[list[dict], dict[str, dict]]:
    """Rows whose state.db count grew past the sidecar, newest state.db first."""
    rows: list[dict] = []
    metadata: dict[str, dict] = {}
    for i in range(count):
        sid = f"grow{i:04d}"
        rows.append({
            "session_id": sid,
            "title": f"Grown {i}",
            "message_count": 10,
            "visible_message_count": 10,
            "last_message_at": 100.0,
            "updated_at": 100.0,
        })
        metadata[sid] = {
            "_state_db_source": "webui",
            "_state_db_message_count": 20,
            "_state_db_active_message_count": 20,
            "_state_db_last_message_at": 200.0,
        }
    return rows, metadata


@pytest.fixture(autouse=True)
def _clean_cache():
    cache._SESSIONS_CACHE.clear()
    cache._SESSIONS_CACHE_INFLIGHT.clear()
    yield
    cache._SESSIONS_CACHE.clear()
    cache._SESSIONS_CACHE_INFLIGHT.clear()


# --------------------------------------------------------------------------
# (a) the builder's expensive walk is bounded per build.


def test_sidebar_reconcile_walk_is_bounded_aggregate(monkeypatch):
    """The aggregate walk must stop at the budget, not at the last grown row.

    Fails on HEAD: without a budget the walk runs for every grown row, so 20
    rows x 0.2 s = 4 s, far past the 1 s deadline asserted here.
    """
    walked: list[str] = []

    def slow_walk(session_id, **_kwargs):
        walked.append(session_id)
        time.sleep(0.2)
        return 12

    monkeypatch.setattr(models, "_reconciled_visible_count_for_sidebar", slow_walk)
    monkeypatch.setenv("HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS", "0.05")

    rows, metadata = _grown_rows(20)
    started = time.monotonic()
    models._apply_sidebar_state_db_override_rows(rows, metadata)
    elapsed = time.monotonic() - started

    assert elapsed < 0.6, f"walk ran {elapsed:.2f}s past its budget"
    assert len(walked) == 1, "budget must stop the walk after the first over-budget row"
    # The walked row reports the reconciled total; rows past the budget keep the
    # visible count they already had (#9497: a deferred row is not an unreadable
    # one, so the raw state.db delta -- which includes archived rows -- must not
    # be credited to a visible total) and their work is retained for a later
    # build.
    assert [row["visible_message_count"] for row in rows] == [12] + [10] * 19


def test_sidebar_reconcile_budget_is_env_tunable(monkeypatch):
    monkeypatch.setenv("HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS", "2.5")
    assert models._sidebar_reconcile_budget_seconds() == pytest.approx(2.5)
    monkeypatch.setenv("HERMES_WEBUI_SIDEBAR_RECONCILE_BUDGET_SECONDS", "not-a-number")
    assert models._sidebar_reconcile_budget_seconds() == models._SIDEBAR_RECONCILE_BUDGET_SECONDS_DEFAULT


# --------------------------------------------------------------------------
# (b) the in-flight marker always drains.


def test_orphaned_inflight_marker_is_reclaimed_after_its_lease(monkeypatch):
    """An owner that never calls done() must not pin the marker forever.

    Fails on HEAD: a second claim returns the dead owner's event with
    is_owner=False, so the marker (and ``inflight_rebuilds``) can never drain.
    """
    key = _key()
    monkeypatch.setattr(cache, "_SESSIONS_CACHE_INFLIGHT_LEASE_SECONDS", 0.05)

    dead_event, owner = cache._session_list_cache_claim_rebuild(key)
    assert owner is True
    time.sleep(0.12)  # the owner never reaches done()

    fresh_event, reclaimed = cache._session_list_cache_claim_rebuild(key)
    assert reclaimed is True
    assert fresh_event is not dead_event

    cache._session_list_cache_done(key, fresh_event)
    assert key not in cache._SESSIONS_CACHE_INFLIGHT


def test_inflight_marker_drains_after_concurrent_builds(monkeypatch):
    """Concurrent callers all return and the marker set is empty afterwards."""
    monkeypatch.setattr(cache, "_session_list_cache_resolved_source_stamp", lambda _key: ("stable",) * 8)
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp_snapshot", lambda _key: ("stable",) * 8)
    monkeypatch.setattr(routes, "_session_list_cache_certified_stamp", lambda _key, pre: pre)

    key = _key()
    gate = threading.Event()
    returned: list[dict] = []
    errors: list[BaseException] = []

    def builder():
        gate.wait(2.0)
        return {"sessions": [], "settings": {"show_cli_sessions": False}}

    def caller():
        try:
            returned.append(routes._get_cached_session_list_payload(key=key, builder=builder))
        except BaseException as exc:  # noqa: BLE001 - surfaced in the assertion
            errors.append(exc)

    threads = [threading.Thread(target=caller, name=f"http-{i}") for i in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    gate.set()
    for thread in threads:
        thread.join(timeout=5.0)

    assert not errors, errors
    assert len(returned) == len(threads)
    assert key not in cache._SESSIONS_CACHE_INFLIGHT


def test_inflight_marker_drains_when_builder_raises(monkeypatch):
    monkeypatch.setattr(cache, "_session_list_cache_resolved_source_stamp", lambda _key: ("stable",) * 8)
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp_snapshot", lambda _key: ("stable",) * 8)
    monkeypatch.setattr(routes, "_session_list_cache_certified_stamp", lambda _key, pre: pre)

    key = _key()

    def failing_builder():
        raise RuntimeError("builder exploded")

    with pytest.raises(RuntimeError):
        routes._get_cached_session_list_payload(key=key, builder=failing_builder)

    assert key not in cache._SESSIONS_CACHE_INFLIGHT


def test_health_diagnostic_keeps_inflight_rebuilds_field(monkeypatch):
    key = _key()
    cache._session_list_cache_claim_rebuild(key)
    snapshot = cache.get_session_list_cache_snapshot()
    assert snapshot["available"] is True
    assert snapshot["inflight_rebuilds"] == 1
