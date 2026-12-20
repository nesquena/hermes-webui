#!/usr/bin/env python3
"""Compare sidebar reads before/after maintenance on disposable synthetic state.

No existing database is opened. The fixture includes large transcript bodies so
non-covering role counts pay for reading table pages. Timings are informational;
row equality and the production query's covering plan are the acceptance gates.
"""
import argparse
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from api import agent_sessions
from scripts.ensure_state_db_read_indexes import ensure_read_indexes


def _positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def benchmark(*, sessions=200, messages_per_session=200, body_bytes=4096, repeats=3, cold=False):
    if cold and not all(hasattr(os, name) for name in ("posix_fadvise", "POSIX_FADV_DONTNEED")):
        raise RuntimeError("--cold requires posix_fadvise/POSIX_FADV_DONTNEED")
    with tempfile.TemporaryDirectory(prefix="webui-sidebar-benchmark-") as directory:
        path = Path(directory) / "state.db"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE schema_version(version INTEGER NOT NULL);
                INSERT INTO schema_version VALUES (30);
                CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, model TEXT,
                    message_count INTEGER, started_at REAL, source TEXT, last_activity_at REAL);
                CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,
                    timestamp REAL, role TEXT, content TEXT);
                CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
                CREATE INDEX idx_messages_session_role ON messages(session_id, role COLLATE NOCASE);
                CREATE INDEX idx_messages_session_active ON messages(session_id, timestamp, id);
            """)
            body = "x" * body_bytes
            for index in range(sessions):
                sid = f"session-{index:06d}"
                db.execute("INSERT INTO sessions VALUES (?, ?, 'test', ?, ?, 'cli', ?)",
                           (sid, sid, messages_per_session, index, index + messages_per_session))
                db.executemany("INSERT INTO messages(session_id, timestamp, role, content) VALUES (?, ?, ?, ?)",
                               ((sid, index + offset / messages_per_session,
                                 "user" if offset % 10 == 0 else "assistant", body)
                                for offset in range(messages_per_session)))
            db.commit()
        original_opener = agent_sessions.open_state_db_readonly
        statements = []

        def tracing_opener(db_path: Path, log: logging.Logger | None = None) -> sqlite3.Connection:
            db = original_opener(db_path, log=log)
            db.set_trace_callback(statements.append)
            return db

        with patch.object(agent_sessions, "open_state_db_readonly", tracing_opener):
            def measure():
                times = []
                expected = None
                for _ in range(repeats):
                    if cold:
                        # Advise only this owned synthetic file, never global caches.
                        with path.open("rb") as handle:
                            os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    start = time.perf_counter()
                    rows = agent_sessions.read_importable_agent_session_rows(path, limit=20)
                    times.append(time.perf_counter() - start)
                    if expected is not None and rows != expected:
                        raise RuntimeError("projection changed between repeats")
                    expected = rows
                return expected, times

            before_rows, before = measure()
            before_bytes = path.stat().st_size
            statuses = ensure_read_indexes(path, confirmed_drained=True)
            added_bytes = path.stat().st_size - before_bytes
            statements.clear()
            after_rows, after = measure()
            if before_rows != after_rows:
                raise RuntimeError("maintenance changed the projected rows")
            queries = [sql for sql in statements if "AS actual_user_message_count" in sql]
            if not queries:
                raise RuntimeError("production aggregate was not exercised")
            with closing(sqlite3.connect(path)) as db:
                plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + queries[-1])]
            joins = [detail for detail in plan if detail.startswith(("SEARCH m ", "SCAN m "))]
            if not joins or not all("COVERING INDEX" in detail for detail in joins):
                raise RuntimeError(f"message aggregate is not covering: {plan}")
            return {
                "synthetic": True,
                "cold_file_cache_requested": cold,
                "sessions": sessions,
                "messages": sessions * messages_per_session,
                "body_bytes": body_bytes,
                "before_seconds": before,
                "after_seconds": after,
                "median_speedup": statistics.median(before) / statistics.median(after),
                "database_bytes_before": before_bytes,
                "maintenance_added_bytes": added_bytes,
                "projected_rows_equal": True,
                "message_aggregate_plan": joins,
                "maintenance": statuses,
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=_positive, default=200)
    parser.add_argument("--messages-per-session", type=_positive, default=200)
    parser.add_argument("--body-bytes", type=_positive, default=4096)
    parser.add_argument("--repeats", type=_positive, default=3)
    parser.add_argument("--cold", action="store_true",
                        help="request eviction of only the synthetic file before each read (POSIX)")
    args = parser.parse_args()
    print(json.dumps(benchmark(**vars(args)), indent=2))


if __name__ == "__main__":
    main()
