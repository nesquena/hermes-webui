"""#9474: the CLI projection stays fresh for a request that starts after a commit.

Under state.db churn, a tempting fix for the sidebar stampede is to share one CLI
projection rebuild across state.db revisions and hand every request that finds
it in flight the projection's last-known-good rows. That serves a request rows
older than a commit that landed BEFORE the request began, and the session-list
owner that called ``get_cli_sessions()`` then certifies those rows with its
pre-build stamp (#8694), so the entry is served as fresh without the commit.

These tests pin the contract on a real SQLite state.db: while another rebuild of
the same projection is in flight, a request that started after a commit still
sees it, at the CLI layer and through the session-list cache.
"""

from __future__ import annotations

import sqlite3
import threading

import api.models as models
import api.profiles as profiles
import api.routes as routes
from tests.test_issue8986_session_list_no_hold import _commit, _real_state_db_env


def _cli_env(tmp_path, monkeypatch):
    env = _real_state_db_env(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: str(tmp_path))
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(models, "_active_stream_ids", lambda: set(), raising=False)
    models.clear_cli_sessions_cache()
    gate: dict = {"block": None, "entered": threading.Event()}

    def loader(*_args, **_kwargs):
        block = gate["block"]
        if block is not None:
            gate["entered"].set()
            assert block.wait(5.0)
        with sqlite3.connect(env.db) as conn:
            ids = [row[0] for row in conn.execute("SELECT id FROM sessions ORDER BY id")]
        return [{"session_id": sid, "title": sid} for sid in ids]

    monkeypatch.setattr(models, "_load_cli_sessions_uncached", loader)
    return env, gate


def _start_blocked_rebuild(env, gate):
    """Start another caller's CLI rebuild (a lookup fallback, an SSE snapshot) and hold it."""
    _commit(env, "s1")  # move the revision so that caller misses the cache and rebuilds
    release = threading.Event()
    gate["block"] = release
    other = threading.Thread(target=models.get_cli_sessions)
    other.start()
    assert gate["entered"].wait(5.0)
    _commit(env, "s2")  # lands while that rebuild runs, before the request under test
    gate["block"] = None
    return other, release


def _ids(rows):
    return sorted(row["session_id"] for row in rows)


def test_a_cli_request_after_a_commit_sees_it_while_another_rebuild_runs(tmp_path, monkeypatch):
    env, gate = _cli_env(tmp_path, monkeypatch)
    try:
        models.get_cli_sessions()
        other, release = _start_blocked_rebuild(env, gate)
        try:
            rows = models.get_cli_sessions()
        finally:
            release.set()
            other.join(5.0)
        assert {"s1", "s2"} <= set(_ids(rows))
    finally:
        models.clear_cli_sessions_cache()


def test_a_session_list_build_never_certifies_cli_rows_older_than_its_stamp(tmp_path, monkeypatch):
    env, gate = _cli_env(tmp_path, monkeypatch)

    def builder():
        payload = env.read()
        payload["sessions"] = [dict(row) for row in models.get_cli_sessions()]
        return payload

    try:
        routes._get_cached_session_list_payload(key=env.key, builder=builder)
        other, release = _start_blocked_rebuild(env, gate)
        try:
            first = routes._get_cached_session_list_payload(key=env.key, builder=builder)
        finally:
            release.set()
            other.join(5.0)
        second = routes._get_cached_session_list_payload(key=env.key, builder=builder)
        assert {"s1", "s2"} <= set(_ids(first["sessions"]))
        assert {"s1", "s2"} <= set(_ids(second["sessions"])), "an entry was certified without s2"
    finally:
        routes._session_list_cache_clear()
        models.clear_cli_sessions_cache()
