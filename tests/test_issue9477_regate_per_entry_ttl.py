"""#9477 re-review: per-entry adaptive TTL + master parity of all_sessions ordering.

The maintainer's 2026-12-13 review accepted the adaptive idle TTL idea but asked
for the archived-row split in ``api/models.py`` to be removed (it changes the
tie order of ``all_sessions`` rows and, with a tied messaging count, changes the
messaging representative and the reported ``archived_count``), and for the build
duration to be stored per cache entry and dropped together with that entry.

These tests pin the requested contract:

* a slow build for one cache key scales only that key's idle window;
* ``_session_list_cache_clear()`` (whole-cache and per-profile) drops the
  duration with the entry it belongs to;
* the measured build duration is forwarded from the cached-payload builder
  paths (owner path and the safety fallback path);
* a source-stamp change still invalidates ahead of the scaled TTL;
* the archived/live messaging tie keeps master's order and ``archived_count``.
"""
from __future__ import annotations

import json
import threading

import pytest

from api import models
import api.routes as routes


@pytest.fixture(autouse=True)
def _clean_session_list_cache():
    routes._session_list_cache_clear()
    with routes._SESSIONS_CACHE_LOCK:
        routes._SESSIONS_CACHE_INFLIGHT.clear()
    yield
    routes._session_list_cache_clear()
    with routes._SESSIONS_CACHE_LOCK:
        routes._SESSIONS_CACHE_INFLIGHT.clear()


def _payload(marker: str) -> dict:
    return {
        "sessions": [{"session_id": marker}],
        "cli_count": 0,
        "all_profiles": False,
        "active_profile": None,
        "other_profile_count": 0,
    }


def _key(profile: str = "default") -> tuple:
    return routes._session_list_cache_key(
        active_profile=profile,
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
    )


def _age_cache_entry(key: tuple, seconds: float) -> None:
    with routes._SESSIONS_CACHE_LOCK:
        ts, stamp, payload = routes._SESSIONS_CACHE[key]
        routes._SESSIONS_CACHE[key] = (ts - seconds, stamp, payload)


@pytest.fixture
def stable_source(monkeypatch):
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp", lambda k: ("stable",))
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: set())


def test_slow_build_window_is_scoped_to_its_own_cache_entry(stable_source):
    """A fast build for another key must not shorten the slow entry's window."""
    slow_key = _key("default")
    fast_key = _key("work")

    assert routes._session_list_cache_set(slow_key, _payload("slow"), build_seconds=6.0)
    assert routes._session_list_cache_set(fast_key, _payload("fast"), build_seconds=0.05)

    # The slow entry is still inside its own 2x6s window after the base TTL.
    _age_cache_entry(slow_key, routes._SESSIONS_CACHE_TTL_SECONDS + 2.5)
    payload, fresh = routes._session_list_cache_get(slow_key)
    assert payload == _payload("slow") and fresh is True

    # Control: the fast entry keeps the historical base window.
    _age_cache_entry(fast_key, routes._SESSIONS_CACHE_TTL_SECONDS + 0.5)
    fast_payload, fast_fresh = routes._session_list_cache_get(fast_key)
    assert fast_payload is None and fast_fresh is False


def test_clear_drops_the_duration_together_with_the_entry(stable_source):
    """A duration must not survive a clear and leak into the next entry."""
    key = _key("default")
    assert routes._session_list_cache_set(key, _payload("slow"), build_seconds=6.0)

    routes._session_list_cache_clear()

    # Rebuilt without a measured duration: the base idle window applies again.
    assert routes._session_list_cache_set(key, _payload("after-clear"))
    _age_cache_entry(key, routes._SESSIONS_CACHE_TTL_SECONDS + 0.5)
    payload, fresh = routes._session_list_cache_get(key)
    assert payload is None and fresh is False


def test_profile_clear_drops_only_that_profiles_duration(stable_source):
    """Per-profile clear drops the cleared profile's duration, keeps the others."""
    alpha_key = _key("alpha")
    beta_key = _key("beta")
    assert routes._session_list_cache_set(alpha_key, _payload("alpha"), build_seconds=6.0)
    assert routes._session_list_cache_set(beta_key, _payload("beta"), build_seconds=6.0)

    routes._session_list_cache_clear(profile="alpha")

    # Beta keeps its scaled window.
    _age_cache_entry(beta_key, routes._SESSIONS_CACHE_TTL_SECONDS + 2.5)
    beta_payload, beta_fresh = routes._session_list_cache_get(beta_key)
    assert beta_payload == _payload("beta") and beta_fresh is True

    # Alpha's next entry starts from the base window again.
    assert routes._session_list_cache_set(alpha_key, _payload("alpha-rebuilt"))
    _age_cache_entry(alpha_key, routes._SESSIONS_CACHE_TTL_SECONDS + 0.5)
    alpha_payload, alpha_fresh = routes._session_list_cache_get(alpha_key)
    assert alpha_payload is None and alpha_fresh is False


def test_owner_path_forwards_the_measured_build_duration(monkeypatch):
    """The owner rebuild path publishes the duration it measured."""
    clock = [1000.0]
    monkeypatch.setattr(routes.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp", lambda k: ("stable",))
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: set())
    key = _key("default")

    def builder():
        clock[0] += 6.0
        return _payload("slow")

    assert routes._get_cached_session_list_payload(key=key, builder=builder) == _payload("slow")

    clock[0] += routes._SESSIONS_CACHE_TTL_SECONDS + 2.5
    payload, fresh = routes._session_list_cache_get(key)
    assert payload == _payload("slow") and fresh is True


def test_fallback_path_forwards_the_measured_build_duration(monkeypatch):
    """The safety fallback rebuild path (owner died) also publishes its duration."""
    clock = [1000.0]
    monkeypatch.setattr(routes.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp", lambda k: ("stable",))
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: set())
    monkeypatch.setattr(
        routes, "_session_list_cache_claim_rebuild", lambda key: (threading.Event(), False)
    )
    monkeypatch.setattr(routes, "_session_list_cache_done", lambda *a, **k: None)
    key = _key("default")

    def builder():
        clock[0] += 6.0
        return _payload("slow-fallback")

    result = routes._get_cached_session_list_payload(key=key, builder=builder)
    assert result == _payload("slow-fallback")

    clock[0] += routes._SESSIONS_CACHE_TTL_SECONDS + 2.5
    payload, fresh = routes._session_list_cache_get(key)
    assert payload == _payload("slow-fallback") and fresh is True


def test_source_change_invalidates_ahead_of_the_scaled_ttl(monkeypatch):
    """A moved source stamp is still a miss inside the adaptive window."""
    stamp = {"value": ("v1",)}
    monkeypatch.setattr(routes, "_session_list_cache_source_stamp", lambda k: stamp["value"])
    monkeypatch.setattr(routes, "_active_stream_ids", lambda: set())
    key = _key("default")

    assert routes._session_list_cache_set(key, _payload("v1"), build_seconds=6.0)
    stamp["value"] = ("v2",)
    payload, fresh = routes._session_list_cache_get(key)
    assert payload is None and fresh is False


# ── master parity: tied messaging count with an archived row in the index ────
#
# Two saved, messageful messaging sessions in the same profile: archived A
# precedes live B in the index and both carry the same last-message timestamp.
# Master keeps the A,B tie order, so the messaging representative is A and the
# default payload reports archived_count 1. Holding archived rows aside and
# re-inserting them after the sort flipped the representative to B and reported
# archived_count 0 (#9477 review).


@pytest.fixture
def store(monkeypatch, tmp_path):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_enrich_sidebar_lineage_metadata", lambda rows: None)
    monkeypatch.setattr(models, "_apply_sidebar_state_db_overrides", lambda rows: None)
    monkeypatch.setattr(routes, "get_cli_sessions", lambda *a, **k: [])
    models.SESSIONS.clear()
    try:
        yield models
    finally:
        models.SESSIONS.clear()


TIE_TS = 1500.0


def _save_messaging(store, sid, *, archived):
    session = store.Session(
        session_id=sid,
        title=sid,
        messages=[
            {"id": f"{sid}-u", "role": "user", "content": "hi", "timestamp": TIE_TS},
            {"id": f"{sid}-a", "role": "assistant", "content": "yo", "timestamp": TIE_TS},
        ],
        raw_source="weixin",
    )
    session.archived = archived
    session.save(touch_updated_at=False)
    return session


def _force_index_order(store, order):
    index = json.loads(store.SESSION_INDEX_FILE.read_text())
    rows = {row["session_id"]: row for row in index}
    store.SESSION_INDEX_FILE.write_text(
        json.dumps([rows[sid] for sid in order if sid in rows])
    )


def test_tied_messaging_count_keeps_master_order_and_archived_count(store):
    _save_messaging(store, "mess-archived-a", archived=True)
    _save_messaging(store, "mess-live-b", archived=False)
    _force_index_order(store, ["mess-archived-a", "mess-live-b"])

    rows = store.all_sessions(include_lineage_metadata=False)
    assert [row["session_id"] for row in rows] == ["mess-archived-a", "mess-live-b"]

    default_payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=True,
        show_claude_code_sessions=True,
        include_archived=False,
    )
    assert default_payload.get("archived_count") == 1
    assert [s["session_id"] for s in default_payload.get("sessions", [])] == ["mess-live-b"]

    archive_payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=True,
        show_claude_code_sessions=True,
        include_archived=True,
    )
    assert archive_payload.get("archived_count") == 1
    assert [s["session_id"] for s in archive_payload.get("sessions", [])] == ["mess-archived-a"]
