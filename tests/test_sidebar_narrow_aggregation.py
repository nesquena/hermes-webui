"""Wide session metadata must not be copied into message-cardinality sorts."""
from contextlib import closing
import json
import sqlite3
import sys

import pytest

from api import agent_sessions


@pytest.fixture(scope="session", autouse=True)
def test_server():
    """These read-only SQLite tests do not need a running Agent or HTTP server."""


def _database(path, *, indexed=True):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, model TEXT,
                model_config TEXT, message_count INTEGER, started_at REAL, source TEXT);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,
                timestamp REAL, role TEXT, content TEXT);
        """)
        if indexed:
            db.executescript("""
                CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
                CREATE INDEX idx_messages_session_timestamp_role ON messages(session_id, timestamp, role);
            """)
        config = json.dumps({"padding": "x" * 32768})
        db.executemany("INSERT INTO sessions VALUES (?, ?, 'test', ?, 1, ?, 'cli')",
                       [("hot", "Wide session", config, 1), ("cold", "Small session", "{}", 2)])
        db.executemany("INSERT INTO messages(session_id, timestamp, role, content) VALUES ('hot', ?, ?, 'body')",
                       [(i + 10, "user" if i % 2 == 0 else "assistant") for i in range(2000)])
        db.execute("INSERT INTO messages(session_id,timestamp,role,content) VALUES ('cold',3,'user','body')")
        db.commit()


def _disk_sort_reader(monkeypatch):
    opener = agent_sessions.open_state_db_readonly

    def open_reader(*args, **kwargs):
        db = opener(*args, **kwargs)
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-256")
        db.execute("PRAGMA temp.cache_size=-256")
        return db

    monkeypatch.setattr(agent_sessions, "open_state_db_readonly", open_reader)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process I/O accounting")
@pytest.mark.parametrize("limit", [None, 20])
@pytest.mark.parametrize("indexed", [False, True])
def test_wide_metadata_does_not_spill_per_message(tmp_path, monkeypatch, record_testsuite_property, limit, indexed):
    import resource

    path = tmp_path / "state.db"
    _database(path, indexed=indexed)
    _disk_sort_reader(monkeypatch)
    before = resource.getrusage(resource.RUSAGE_SELF).ru_oublock
    rows = agent_sessions.read_importable_agent_session_rows(path, limit=limit, exclude_sources=None)
    written = (resource.getrusage(resource.RUSAGE_SELF).ru_oublock - before) * 512
    record_testsuite_property(f"temporary_bytes_indexed_{indexed}_limit_{limit}", written)
    assert [row["id"] for row in rows] == ["hot", "cold"]
    assert [row["actual_message_count"] for row in rows] == [2000, 1]
    assert all("model_config" not in row for row in rows)
    # Returned metadata is <40KiB. Allow 4MiB of incidental temporary I/O, not
    # the ~64MiB produced by repeating the config on all 2,000 message rows.
    assert written < 4 * 1024**2, f"sidebar query wrote {written:,} temporary bytes"


@pytest.mark.parametrize("limit", [None, 20])
def test_equal_activity_retains_grouped_session_id_order(tmp_path, limit):
    path = tmp_path / "state.db"
    _database(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("DELETE FROM messages")
        db.execute("UPDATE sessions SET started_at=100 WHERE id='hot'")
        db.executemany("INSERT INTO messages(session_id,timestamp,role) VALUES (?,1000,'user')",
                       [("hot",), ("cold",)])
        db.commit()
    rows = agent_sessions.read_importable_agent_session_rows(path, limit=limit, exclude_sources=None)
    # The previous GROUP BY s.id emitted equal-activity groups in id order,
    # not candidate started_at order. Removing that group must not reorder ties.
    assert [row["id"] for row in rows] == ["cold", "hot"]
