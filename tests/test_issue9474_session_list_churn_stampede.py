"""#9474: session-list requests must not build beside a live rebuild under state.db churn.

An agent store that several gateways write every few seconds moves the state.db
fingerprint between almost every pair of ``GET /api/sessions`` requests, so the
shared session-list entry is source-stale whenever a request arrives. The owner
of the rebuild still rebuilds synchronously (committed rows stay visible at
once), and a request that finds that rebuild in flight reuses the stale payload
instead of building again (``test_session_list_cache_source_changed_owner_
rebuilds_while_follower_reuses_stale``).

The first such waiter re-probed strictly, which EVICTS a source-stale entry.
Every later request during the same rebuild then found nothing cached, waited
``_SESSIONS_CACHE_WAIT_SECONDS`` and ran the "owner died" fallback build beside
the live owner: N overlapping full builds per slow rebuild, each also running
its own CLI projection. These tests drive the real cache and the real stamp
producer over a real SQLite state.db; only file locations are pinned.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import api.routes as routes
from tests.test_issue8986_session_list_no_hold import _commit, _ids, _real_state_db_env


def test_waiters_during_a_source_stale_rebuild_reuse_the_shared_entry(tmp_path, monkeypatch):
    env = _real_state_db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_SESSIONS_CACHE_STALE_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(routes, "_SESSIONS_CACHE_WAIT_SECONDS", 0.02)
    building = threading.Event()
    release = threading.Event()
    waiter_builds = []
    replies: dict = {}

    def owner_build():
        building.set()
        assert release.wait(5.0)
        return env.read()

    def waiter_build():
        waiter_builds.append(threading.get_ident())
        return env.read()

    try:
        seeded = routes._get_cached_session_list_payload(key=env.key, builder=env.read)
        _commit(env, "s1")  # an agent write: the shared entry is now source-stale
        owner = threading.Thread(
            target=lambda: replies.__setitem__(
                "owner", routes._get_cached_session_list_payload(key=env.key, builder=owner_build)
            )
        )
        owner.start()
        try:
            assert building.wait(5.0)
            for n in range(3):
                _commit(env, f"w{n}")  # writes keep landing while the owner builds
                replies[n] = routes._get_cached_session_list_payload(key=env.key, builder=waiter_build)
        finally:
            release.set()
            owner.join(5.0)
        assert not owner.is_alive()
        assert waiter_builds == [], "a request built the session list beside the live owner"
        for n in range(3):
            assert replies[n] == seeded, f"waiter {n} did not reuse the shared stale payload"
        assert "s1" in _ids(replies["owner"]), "the owner must still rebuild synchronously"
        # Freshness holds: writes that landed during the owner's build are picked
        # up by the next request, which rebuilds because the source moved again.
        latest = routes._get_cached_session_list_payload(key=env.key, builder=env.read)
        assert {"s1", "w0", "w1", "w2"} <= set(_ids(latest))
    finally:
        release.set()
        routes._session_list_cache_clear()


def test_polls_under_continuous_state_db_writes_never_overlap_builds(tmp_path, monkeypatch):
    env = _real_state_db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_SESSIONS_CACHE_STALE_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(routes, "_SESSIONS_CACHE_WAIT_SECONDS", 0.02)
    lock = threading.Lock()
    state = {"active": 0, "max": 0, "builds": 0}

    def slow_build():
        with lock:
            state["active"] += 1
            state["builds"] += 1
            state["max"] = max(state["max"], state["active"])
        try:
            time.sleep(0.25)
            return env.read()
        finally:
            with lock:
                state["active"] -= 1

    stop = threading.Event()

    def writer():
        with sqlite3.connect(env.db) as conn:
            n = 0
            while not stop.is_set():
                n += 1
                conn.execute("INSERT INTO messages(session_id) VALUES(?)", (f"churn{n}",))
                conn.commit()
                time.sleep(0.01)

    polls = []
    try:
        routes._get_cached_session_list_payload(key=env.key, builder=env.read)
        churn = threading.Thread(target=writer)
        churn.start()
        try:
            for _ in range(10):
                poll = threading.Thread(
                    target=routes._get_cached_session_list_payload,
                    kwargs={"key": env.key, "builder": slow_build},
                )
                poll.start()
                polls.append(poll)
                time.sleep(0.04)
            for poll in polls:
                poll.join(10.0)
        finally:
            stop.set()
            churn.join(5.0)
        assert not any(poll.is_alive() for poll in polls)
        assert state["builds"] >= 1
        assert state["max"] == 1, f"{state['max']} session-list builds overlapped under state.db churn"
    finally:
        stop.set()
        routes._session_list_cache_clear()

def test_cold_followers_do_not_start_parallel_sidebar_scans(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    env = _real_state_db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(routes, "_SESSIONS_CACHE_WAIT_SECONDS", 0.01)
    started, release, duplicate = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def build():
        calls.append(threading.get_ident())
        if len(calls) > 1:
            duplicate.set()
        started.set()
        assert release.wait(5)
        return env.read()

    with ThreadPoolExecutor(max_workers=5) as pool:
        try:
            jobs = [pool.submit(routes._get_cached_session_list_payload, key=env.key, builder=build)
                    for _ in range(5)]
            assert started.wait(2)
            assert not duplicate.wait(0.15)
        finally:
            release.set()
        assert all(j.result() == env.read() for j in jobs)
        assert len(calls) == 1


def test_one_recovery_scan_when_cold_owner_exits_without_publishing(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    env = _real_state_db_env(tmp_path, monkeypatch)
    missed = threading.Barrier(4)
    original = routes._session_list_cache_claim_rebuild
    event, owner = original(env.key)
    assert owner
    calls = []

    def claim(key):
        result = original(key)
        missed.wait(timeout=5)
        return result

    def build():
        calls.append(1)
        time.sleep(0.05)
        return env.read()

    monkeypatch.setattr(routes, '_session_list_cache_claim_rebuild', claim)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(routes._get_cached_session_list_payload, key=env.key, builder=build)
                for _ in range(3)]
        try:
            missed.wait(timeout=5)
        finally:
            routes._session_list_cache_done(env.key, event)
        assert all(j.result() == env.read() for j in jobs)
        assert calls == [1]
