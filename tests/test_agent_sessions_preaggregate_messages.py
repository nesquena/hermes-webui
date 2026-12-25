"""Regression tests for pre-aggregating ``messages`` before joining ``sessions``.

Joining ``sessions`` (with wide ``model_config`` payloads) directly to ``messages``
before ``GROUP BY s.id`` forced SQLite to copy ``s.model_config`` into a temp
B-tree once per joined message row. Aggregating ``messages`` per ``session_id``
first keeps both the bounded (``limit``) and unbounded (``limit=None``) queries
free of a per-message ``sessions`` ``GROUP BY`` while preserving exact row output.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

import api.agent_sessions as agent_sessions

_REAL_SQLITE_CONNECT = sqlite3.connect


def _make_wide_model_config_db(path, *, with_index: bool = True, messages_on_heavy: int = 300):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            session_source TEXT,
            title TEXT,
            model TEXT,
            model_config TEXT,
            started_at REAL NOT NULL,
            message_count INTEGER DEFAULT 0,
            parent_session_id TEXT,
            ended_at REAL,
            end_reason TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            content TEXT,
            timestamp REAL
        );
        """
    )
    big_config = json.dumps({"_prepared_compaction_summary": "x" * 65_536})
    # Heavy session with a large model_config and many messages.
    conn.execute(
        "INSERT INTO sessions VALUES (?, 'cli', 'cli', 'Heavy', 'm', ?, ?, ?, NULL, NULL, NULL)",
        ("cli-heavy", big_config, 500.0, messages_on_heavy),
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, 'body', ?)",
        [
            ("cli-heavy", "user" if i % 10 == 0 else "assistant", 500.0 + i)
            for i in range(messages_on_heavy)
        ],
    )
    # Regular CLI sessions.
    for i in range(25):
        sid = f"cli-{i:03d}"
        started = 100.0 + i
        conn.execute(
            "INSERT INTO sessions VALUES (?, 'cli', 'cli', ?, 'm', NULL, ?, 2, NULL, NULL, NULL)",
            (sid, f"CLI {i}", started),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', 'hi', ?)",
            (sid, started + 0.1),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'assistant', 'ok', ?)",
            (sid, started + 0.2),
        )
    # Old session resumed most recently.
    conn.execute(
        "INSERT INTO sessions VALUES ('cli-resumed', 'cli', 'cli', 'Resumed', 'm', NULL, 1.0, 2, NULL, NULL, NULL)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('cli-resumed', 'user', 'old', 1.0)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('cli-resumed', 'assistant', 'now', 9999.0)"
    )
    # Zero-message session (must stay hidden via actual_message_count == 0, not crash).
    conn.execute(
        "INSERT INTO sessions VALUES ('cli-empty', 'cli', 'cli', 'Empty', 'm', NULL, 9000.0, 0, NULL, NULL, NULL)"
    )
    # Desktop session with NULL-only roles (legacy fallback keeps it visible).
    conn.execute(
        "INSERT INTO sessions VALUES ('desk-null-role', 'desktop', 'desktop', 'Desk Null', 'm', NULL, 9100.0, 2, NULL, NULL, NULL)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('desk-null-role', NULL, 'a', 9100.1)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('desk-null-role', NULL, 'b', 9100.2)"
    )
    # Desktop session with assistant-only role (must stay hidden).
    conn.execute(
        "INSERT INTO sessions VALUES ('desk-asst-only', 'desktop', 'desktop', 'Desk Asst', 'm', NULL, 9200.0, 1, NULL, NULL, NULL)"
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('desk-asst-only', 'assistant', 'a', 9200.1)"
    )
    if with_index:
        conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    conn.commit()
    conn.close()


def _capture_sql(monkeypatch):
    statements: list[str] = []

    def _connect(*args, **kwargs):
        conn = _REAL_SQLITE_CONNECT(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(agent_sessions.sqlite3, "connect", _connect)
    return statements


def _explain_listing(db_path, statements: list[str]) -> tuple[str, list[str]]:
    listing = [s for s in statements if "FROM sessions s" in s]
    assert len(listing) == 1, listing
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + listing[0])]
    return listing[0], plan


@pytest.mark.parametrize("limit", [10, None])
def test_indexed_listing_preaggregates_messages_without_temp_btree_group_by(tmp_path, monkeypatch, limit):
    """Neither bounded nor unbounded indexed listings may copy ``s.model_config``
    into a per-message ``GROUP BY`` temp B-tree."""
    db = tmp_path / "state.db"
    _make_wide_model_config_db(db, with_index=True)

    statements = _capture_sql(monkeypatch)
    rows = agent_sessions.read_importable_agent_session_rows(db, limit=limit, exclude_sources=("webui",))
    assert isinstance(rows, list)

    sql, plan = _explain_listing(db, statements)
    assert "GROUP BY s.id" not in sql, sql
    assert not any("USE TEMP B-TREE FOR GROUP BY" in step for step in plan), plan
    assert any("message_stats" in step for step in plan), plan

    by_id = {row["id"]: row for row in rows}
    assert rows[0]["id"] == "cli-resumed"
    assert "desk-null-role" in by_id
    assert by_id["desk-null-role"]["actual_message_count"] == 2
    assert by_id["desk-null-role"]["actual_user_message_count"] == 2
    assert "desk-asst-only" not in by_id
    assert "cli-empty" not in by_id
    assert "cli-heavy" in by_id
    assert by_id["cli-heavy"]["actual_message_count"] == 300
    assert by_id["cli-heavy"]["actual_user_message_count"] == 30
    assert by_id["cli-heavy"]["last_activity"] == pytest.approx(799.0)
    assert all("model_config" not in row for row in rows)


def test_unindexed_limit_reuses_latest_messages_without_rescanning_messages(tmp_path, monkeypatch):
    """On an unindexed DB, ``latest_messages`` computes counts and max timestamp in
    a single pass instead of scanning ``messages`` twice or grouping ``sessions``."""
    db = tmp_path / "state.db"
    _make_wide_model_config_db(db, with_index=False, messages_on_heavy=50)

    statements = _capture_sql(monkeypatch)
    rows = agent_sessions.read_importable_agent_session_rows(db, limit=10, exclude_sources=("webui",))
    assert isinstance(rows, list)

    sql, plan = _explain_listing(db, statements)
    assert "GROUP BY s.id" not in sql, sql
    assert any("latest_messages" in step for step in plan), plan
    message_scans = [step for step in plan if "SCAN m" in step]
    assert len(message_scans) == 1, plan

    by_id = {row["id"]: row for row in rows}
    assert rows[0]["id"] == "cli-resumed"
    assert by_id["cli-heavy"]["actual_message_count"] == 50
    assert by_id["cli-heavy"]["actual_user_message_count"] == 5
    assert by_id["desk-null-role"]["actual_user_message_count"] == 2
    assert "desk-asst-only" not in by_id
