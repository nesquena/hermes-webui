"""The actual sidebar projection must not fetch transcript pages for role counts."""
from contextlib import closing
import sqlite3

import pytest

from api import agent_sessions
from scripts.ensure_state_db_read_indexes import ensure_read_indexes


COVERING_INDEX = "idx_messages_session_timestamp_role"


@pytest.fixture(scope="session", autouse=True)
def test_server():
    """Exercise disposable SQLite databases without booting an Agent runtime."""


def _database(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE schema_version(version INTEGER NOT NULL);
            INSERT INTO schema_version VALUES (30);
            CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, model TEXT,
                message_count INTEGER, started_at REAL, source TEXT,
                last_activity_at REAL, parent_session_id TEXT, end_reason TEXT);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,
                timestamp REAL, role TEXT, content TEXT);
            CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
            CREATE INDEX idx_messages_session_active ON messages(session_id, timestamp, id);
            CREATE INDEX idx_messages_session_role ON messages(session_id, role COLLATE NOCASE);
        """)
        # Include stale declared counts, mixed-case roles, and Desktop's NULL-role
        # fallback. Visibility and lineage must survive the physical read change.
        for sid, source, roles in [
            ("cli", "cli", ["user", "assistant", "tool"]),
            ("desktop", "desktop", ["USER", "assistant"]),
            ("legacy", "desktop", [None, None]),
            ("internal", "desktop", ["assistant", "tool"]),
            ("empty", "cli", []),
        ]:
            db.execute("INSERT INTO sessions VALUES (?, ?, 'model', 99, 1, ?, 1, NULL, NULL)",
                       (sid, sid, source))
            db.executemany("INSERT INTO messages(session_id, timestamp, role, content) VALUES (?, ?, ?, ?)",
                           [(sid, index + 2, role, "transcript" * 1024) for index, role in enumerate(roles)])
        db.commit()


@pytest.mark.parametrize("limit", [None, 2, 20])
def test_maintained_sidebar_query_is_covering_and_preserves_rows(tmp_path, monkeypatch, limit):
    path = tmp_path / "state.db"
    _database(path)
    before = agent_sessions.read_importable_agent_session_rows(path, limit=limit, exclude_sources=None)
    result = ensure_read_indexes(path, confirmed_drained=True)
    assert result[COVERING_INDEX] == "created"

    statements = []
    opener = agent_sessions.open_state_db_readonly

    def traced(*args, **kwargs):
        db = opener(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(agent_sessions, "open_state_db_readonly", traced)
    after = agent_sessions.read_importable_agent_session_rows(path, limit=limit, exclude_sources=None)
    assert after == before
    queries = [sql for sql in statements if "AS actual_user_message_count" in sql]
    assert queries, "must exercise the production aggregate, not a stand-in SELECT"
    with closing(sqlite3.connect(path)) as db:
        for sql in queries:
            plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql)]
            message_join = [detail for detail in plan if detail.startswith("SEARCH m ") or detail.startswith("SCAN m ")]
            assert message_join and all("COVERING INDEX" in detail for detail in message_join), plan
    assert ensure_read_indexes(path, confirmed_drained=True)[COVERING_INDEX] == "existing"


@pytest.mark.parametrize("definition", [
    "ON messages(session_id, timestamp)",
    "ON messages(session_id, timestamp, role COLLATE NOCASE)",
    "ON messages(session_id, timestamp, role) WHERE role = 'user'",
    "ON sessions(id, started_at, source)",
])
def test_incompatible_covering_index_rolls_back_other_maintenance(tmp_path, definition):
    path = tmp_path / "state.db"
    _database(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP INDEX idx_messages_session_role")
        db.execute(f"CREATE INDEX {COVERING_INDEX} {definition}")
        db.commit()
        before = db.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    with pytest.raises(RuntimeError, match=f"Incompatible index: {COVERING_INDEX}"):
        ensure_read_indexes(path, confirmed_drained=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == before


def test_synthetic_benchmark_runs_real_projection():
    from scripts.benchmark_sidebar_read_indexes import benchmark

    result = benchmark(sessions=3, messages_per_session=2, body_bytes=256, repeats=1)
    assert result["synthetic"] is True
    assert result["messages"] == 6
    assert result["projected_rows_equal"] is True
    assert result["maintenance"][COVERING_INDEX] == "created"
    assert all("COVERING INDEX" in detail for detail in result["message_aggregate_plan"])
    assert result["maintenance_added_bytes"] > 0


def test_cold_benchmark_discards_only_its_disposable_database(monkeypatch):
    import os
    from scripts.benchmark_sidebar_read_indexes import benchmark

    calls = []

    def advise(fd, offset, length, advice):
        assert os.fstat(fd).st_size > 0
        assert (offset, length, advice) == (0, 0, 4)
        calls.append(fd)

    monkeypatch.setattr(os, "posix_fadvise", advise, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    result = benchmark(sessions=3, messages_per_session=2, body_bytes=256, repeats=2, cold=True)
    assert result["cold_file_cache_requested"] is True
    assert len(calls) == 4
