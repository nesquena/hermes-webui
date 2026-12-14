import json
import sqlite3
from collections import OrderedDict
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = pytest.mark.requires_agent_modules


class _GetHandler:
    def __init__(self, path):
        self.path = path
        self.headers = {}
        self.client_address = ("127.0.0.1", 12345)
        self.status = None
        self.wfile = BytesIO()
        self.response_headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers.append((key, value))

    def end_headers(self):
        pass

    @property
    def response_json(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))

    @property
    def query(self):
        return parse_qs(urlparse(self.path).query)

    def log_message(self, *args, **kwargs):
        pass


def _make_state_db(path: Path, sid: str, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, model TEXT, started_at REAL, message_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, timestamp REAL, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT, api_content TEXT)"
    )
    conn.execute(
        "INSERT INTO sessions (id, source, title, model, started_at, message_count) VALUES (?, ?, ?, ?, ?, ?)",
        (sid, "webui", "Reconcile", "test-model", 1000.0, len(rows)),
    )
    for row in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, tool_call_id, tool_calls, tool_name, api_content) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                row["role"],
                row["content"],
                row.get("timestamp", 1000.0),
                row.get("tool_call_id"),
                row.get("tool_calls"),
                row.get("tool_name"),
                row.get("api_content"),
            ),
        )
    conn.commit()
    conn.close()


def _append_state_db_rows(path: Path, sid: str, rows):
    conn = sqlite3.connect(path)
    try:
        for row in rows:
            conn.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, tool_call_id, tool_calls, tool_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    sid,
                    row["role"],
                    row["content"],
                    row.get("timestamp", 1000.0),
                    row.get("tool_call_id"),
                    row.get("tool_calls"),
                    row.get("tool_name"),
                ),
            )
        conn.execute(
            "UPDATE sessions SET message_count = (SELECT COUNT(*) FROM messages WHERE session_id = ?) WHERE id = ?",
            (sid, sid),
        )
        conn.commit()
    finally:
        conn.close()


def _disjoint_parent_boundary(parent, child_messages):
    from api.models import (
        _compression_child_messages_digest,
        _compression_parent_messages_digest,
    )
    from api.process_event_utils import is_hidden_transcript_row

    return {
        "parent_session_id": parent.session_id,
        "message_count": len(parent.messages),
        "visible_message_count": sum(
            1 for message in parent.messages
            if isinstance(message, dict) and not is_hidden_transcript_row(message)
        ),
        "last_message_at": max(
            (
                float(message.get("timestamp") or 0)
                for message in parent.messages
                if isinstance(message, dict)
            ),
            default=0.0,
        ),
        "parent_updated_at": parent.updated_at,
        "parent_messages_digest": _compression_parent_messages_digest(parent.messages),
        "child_message_count": len(child_messages),
        "child_messages_digest": _compression_child_messages_digest(child_messages),
        "canonical_parent_proof": True,
    }


def _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages):
    import api.config as config
    import api.models as models
    import api.routes as routes
    import api.profiles as profiles

    monkeypatch.setattr(config, "STATE_DIR", tmp_path, raising=False)
    session_dir = tmp_path / "sessions"
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    session_dir.mkdir(parents=True, exist_ok=True)

    session = models.Session(
        session_id=sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=sidecar_messages,
        created_at=1000.0,
        updated_at=1001.0,
    )
    session.save(touch_updated_at=False)
    return session


def _large_timestamped_sidecar_messages(count=500):
    return [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(count)
    ]


def _state_db_source_metadata(source):
    from api.agent_sessions import normalize_agent_session_source

    source_meta = normalize_agent_session_source(source)
    return {
        "_state_db_source": source,
        "_state_db_source_tag": source,
        "_state_db_raw_source": source_meta["raw_source"],
        "_state_db_session_source": source_meta["session_source"],
        "_state_db_source_label": source_meta["source_label"],
    }


def test_sidebar_state_db_overlay_preserves_numeric_actual_count():
    import api.models as models

    sid = "webui_float_actual_count"
    sessions = [
        {
            "session_id": sid,
            "source_tag": "webui",
            "message_count": 2,
            "actual_message_count": 5.0,
            "last_message_at": 1001.0,
            "updated_at": 1001.0,
        }
    ]

    models._apply_sidebar_state_db_override_metadata(
        sessions,
        {
            sid: {
                "_state_db_source": "webui",
                "_state_db_message_count": 4,
                "_state_db_last_message_at": 1003.0,
            }
        },
    )

    assert sessions[0]["message_count"] == 4
    assert sessions[0]["actual_message_count"] == 5


def test_sidebar_state_db_overlay_reclassifies_authoritative_subagent_rows():
    import api.models as models

    def sidebar_row(sid, source=None, *, session_source=None, source_label=None, is_cli_session=True):
        row = {"session_id": sid, "is_cli_session": is_cli_session, "read_only": False}
        if source:
            row.update(
                source_tag=source,
                raw_source=source,
                session_source=session_source,
                source_label=source_label,
            )
        return row

    fork_like_subagent = sidebar_row(
        "row-02", "fork", session_source="fork", source_label="Fork"
    )
    fork_like_subagent["parent_session_id"] = "row-parent"
    sessions = [
        sidebar_row(
            "row-01", "webui", session_source="webui", source_label="WebUI", is_cli_session=False
        ),
        fork_like_subagent,
        sidebar_row("row-03"),
        sidebar_row("row-04", "tui", session_source="cli", source_label="TUI"),
    ]
    subagent_metadata = {
        sid: _state_db_source_metadata("subagent")
        for sid in ("row-01", "row-02", "row-03")
    }
    subagent_metadata["row-04"] = _state_db_source_metadata("tui")

    models._apply_sidebar_state_db_override_metadata(sessions, subagent_metadata)

    observed = [
        (
            session.get("source_tag"), session.get("raw_source"),
            session.get("session_source"), session.get("source_label"),
            session["is_cli_session"], session["read_only"],
        )
        for session in sessions
    ]
    assert observed[:3] == [("subagent", "subagent", "other", "Subagent", False, True)] * 3
    assert observed[3] == ("tui", "tui", "cli", "TUI", True, False)


def test_api_sessions_bulk_uses_batched_subagent_metadata_without_row_probes(
    monkeypatch, tmp_path
):
    import api.models as models
    import api.routes as routes

    db_path = tmp_path / "state.db"
    stale_rows = [
        {
            "session_id": f"row-{index:02d}",
            "source_tag": "webui",
            "raw_source": "webui",
            "session_source": "webui",
            "source_label": "WebUI",
        }
        for index in range(32)
    ]
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
        conn.executemany(
            "INSERT INTO sessions (id, source) VALUES (?, 'subagent')",
            ((row["session_id"],) for row in stale_rows),
        )
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)

    def fake_all_sessions(**_kwargs):
        rows = [
            dict(row, is_cli_session=True, read_only=False, message_count=1)
            for row in stale_rows
        ]
        models._apply_sidebar_state_db_overrides(rows)
        return rows

    monkeypatch.setattr(routes, "all_sessions", fake_all_sessions)
    monkeypatch.setattr(routes, "_enrich_sidebar_lineage_metadata", lambda _rows: None)
    monkeypatch.setattr(routes, "_reconcile_stale_stream_state_for_session_rows", lambda _rows: False)
    monkeypatch.setattr(routes, "_prune_orphaned_webui_zero_message_sessions", lambda rows, **_kwargs: list(rows))
    single_row_probes = []

    def record_single_row_probe(sid):
        single_row_probes.append(sid)
        return True

    monkeypatch.setattr(routes, "_is_subagent_child_session_id", record_single_row_probe)

    payload = routes._build_session_list_cache_payload(
        active_profile="default",
        all_profiles=False,
        show_cli_sessions=False,
        show_previous_messaging_sessions=False,
        show_cron_sessions=False,
        include_archived=False,
    )

    rows = {row["session_id"]: row for row in payload["sessions"]}
    assert single_row_probes == []
    assert set(rows) == {row["session_id"] for row in stale_rows}
    for row in rows.values():
        assert (
            row["source_tag"],
            row["raw_source"],
            row["session_source"],
            row["source_label"],
        ) == ("subagent", "subagent", "other", "Subagent")
        assert row["read_only"] is True
        assert row["is_cli_session"] is False


def test_sidebar_override_reader_uses_one_connection_and_500_id_chunks(
    monkeypatch, tmp_path
):
    import api.models as models

    db_path = tmp_path / "state.db"
    session_ids = [f"row-{index:04d}" for index in range(1001)]
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)"
        )
        conn.executemany(
            "INSERT INTO sessions (id, source) VALUES (?, 'subagent')",
            ((sid,) for sid in session_ids),
        )

    connections = []
    session_queries = []
    real_open = models.open_state_db_readonly

    def tracked_open(path):
        connection = real_open(path)
        connections.append(connection)

        def trace(statement):
            if "FROM sessions s" in statement and "s.id IN" in statement:
                session_queries.append(statement)

        connection.set_trace_callback(trace)
        return connection

    monkeypatch.setattr(models, "open_state_db_readonly", tracked_open)
    overrides = models._read_state_db_sidebar_overrides(db_path, set(session_ids))

    assert len(connections) == 1
    assert len(session_queries) == 3
    assert set(overrides) == set(session_ids)
    assert overrides[session_ids[0]] == _state_db_source_metadata("subagent")


def test_sidebar_override_reader_recovers_sources_after_rich_reader_error(
    monkeypatch, tmp_path
):
    import api.models as models

    db_path = tmp_path / "state.db"
    session_ids = [f"row-{index:04d}" for index in range(1001)]
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
        conn.executemany(
            "INSERT INTO sessions (id, source) VALUES (?, 'subagent')",
            ((sid,) for sid in session_ids),
        )

    class FailingCursor:
        def __init__(self, cursor):
            self._cursor = cursor

        def execute(self, statement, parameters=()):
            if "sqlite_master" in statement:
                raise sqlite3.OperationalError("controlled optional schema failure")
            self._cursor.execute(statement, parameters)
            return self

        def __getattr__(self, name):
            return getattr(self._cursor, name)

    first_closed = []

    class FailingConnection:
        def __init__(self, connection):
            self._connection = connection

        @property
        def row_factory(self):
            return self._connection.row_factory

        @row_factory.setter
        def row_factory(self, value):
            self._connection.row_factory = value

        def cursor(self):
            return FailingCursor(self._connection.cursor())

        def close(self):
            first_closed.append(True)
            self._connection.close()

    connections = []
    source_only_queries = []
    second_connection = None
    real_open = models.open_state_db_readonly

    def tracked_open(path):
        nonlocal second_connection
        connection = real_open(path)
        connections.append(connection)
        if len(connections) == 1:
            return FailingConnection(connection)
        second_connection = connection

        def trace(statement):
            normalized = " ".join(statement.split()).lower()
            if normalized.startswith("select id, source from sessions where id in ("):
                source_only_queries.append(statement)

        connection.set_trace_callback(trace)
        return connection

    monkeypatch.setattr(models, "open_state_db_readonly", tracked_open)
    overrides = models._read_state_db_sidebar_overrides(db_path, set(session_ids))

    assert len(connections) == 2
    assert first_closed == [True]
    assert second_connection is not None
    with pytest.raises(sqlite3.ProgrammingError):
        second_connection.execute("SELECT 1")
    assert len(source_only_queries) == 3
    assert [
        statement.split("IN (", 1)[1].split(")", 1)[0].count(",") + 1
        for statement in source_only_queries
    ] == [500, 500, 1]
    assert set(overrides) == set(session_ids)
    assert overrides[session_ids[0]] == _state_db_source_metadata("subagent")
    assert overrides[session_ids[-1]] == _state_db_source_metadata("subagent")


def test_sidebar_state_db_overlay_counts_subagent_child_5308():
    """#5308: a delegated subagent child whose stale sidecar reports
    message_count == 0 must receive its real state.db message count so the
    front-end sidebar visibility predicate does not drop the row (the subagent
    session vanishing regression). The overlay applies to source == 'subagent'
    just like 'webui', while the subagent source classification is preserved.
    """
    import api.models as models

    sid = "subagent_child_5308"
    sessions = [
        {
            "session_id": sid,
            "source_tag": "subagent",
            "raw_source": "subagent",
            "session_source": "other",
            "relationship_type": "child_session",
            "parent_session_id": "parent_abc",
            "message_count": 0,
            "actual_message_count": 0,
            "last_message_at": 0,
            "updated_at": 0,
        }
    ]

    models._apply_sidebar_state_db_override_metadata(
        sessions,
        {
            sid: {
                **_state_db_source_metadata("subagent"),
                "_state_db_message_count": 6,
                "_state_db_last_message_at": 2002.0,
            }
        },
    )

    # Real state.db count is now overlaid (was 0) -> row survives the sidebar
    # visibility predicate instead of vanishing.
    assert sessions[0]["message_count"] == 6
    assert sessions[0]["actual_message_count"] == 6
    assert sessions[0]["last_message_at"] == 2002.0
    # Subagent classification is authoritative and view-only — the child does
    # not get re-tagged as a WebUI or writable CLI session.
    assert sessions[0]["source_tag"] == "subagent"
    assert sessions[0]["is_cli_session"] is False
    assert sessions[0]["read_only"] is True


def test_sidebar_state_db_overlay_does_not_count_foreign_cli_source_5308():
    """Guard the #5308 overlay scope: a non-webui, non-subagent foreign source
    (e.g. a messaging/cron/tui CLI row) must NOT get the count overlay — only
    WebUI-owned rows and delegated subagent children do.
    """
    import api.models as models

    sid = "cron_row_5308"
    sessions = [
        {
            "session_id": sid,
            "source_tag": "cron",
            "message_count": 0,
            "actual_message_count": 0,
            "last_message_at": 0,
            "updated_at": 0,
        }
    ]

    models._apply_sidebar_state_db_override_metadata(
        sessions,
        {
            sid: {
                "_state_db_source": "cron",
                "_state_db_message_count": 9,
                "_state_db_last_message_at": 3003.0,
            }
        },
    )

    # cron is neither webui nor subagent -> count overlay must NOT apply.
    assert sessions[0]["message_count"] == 0
    assert sessions[0]["actual_message_count"] == 0


def test_tail_cancelled_partial_blocks_state_db_replay():
    from api.models import merge_session_messages_append_only

    sidecar = [
        {"role": "user", "content": "cancelled turn", "timestamp": 1000.0},
        {"role": "assistant", "content": "partial answer", "_partial": True, "timestamp": 1001.0},
        {"role": "assistant", "content": "Task cancelled: stopped", "_error": True, "timestamp": 1002.0},
    ]
    state = [
        {"role": "user", "content": "cancelled turn", "timestamp": 1000.0},
        {"role": "assistant", "content": "partial answer", "timestamp": 1001.0},
        {"role": "assistant", "content": "Task cancelled: stopped", "timestamp": 1002.0},
        {"role": "assistant", "content": "raw replay after cancel", "timestamp": 1003.0},
    ]

    merged = merge_session_messages_append_only(sidecar, state)

    assert [msg["content"] for msg in merged] == [
        "cancelled turn",
        "partial answer",
        "Task cancelled: stopped",
    ]


def test_historical_cancelled_partial_does_not_disable_later_state_db_merge():
    from api.models import merge_session_messages_append_only

    sidecar = [
        {"role": "user", "content": "cancelled turn", "timestamp": 1000.0},
        {"role": "assistant", "content": "partial answer", "_partial": True, "timestamp": 1001.0},
        {"role": "assistant", "content": "Task cancelled: stopped", "_error": True, "timestamp": 1002.0},
        {"role": "user", "content": "later user", "timestamp": 1003.0},
        {"role": "assistant", "content": "later answer", "timestamp": 1004.0},
    ]
    state = [
        {"role": "user", "content": "cancelled turn", "timestamp": 1000.0},
        {"role": "assistant", "content": "partial answer", "timestamp": 1001.0},
        {"role": "assistant", "content": "Task cancelled: stopped", "timestamp": 1002.0},
        {"role": "user", "content": "later user", "timestamp": 1003.0},
        {"role": "assistant", "content": "later answer", "timestamp": 1004.0},
        {"role": "user", "content": "state db only user", "timestamp": 1005.0},
        {"role": "assistant", "content": "state db only answer", "timestamp": 1006.0},
    ]

    merged = merge_session_messages_append_only(sidecar, state)

    assert [msg["content"] for msg in merged][-2:] == [
        "state db only user",
        "state db only answer",
    ]


def test_state_db_duplicate_backfills_turn_duration():
    from api.models import merge_session_messages_append_only

    sidecar = [
        {"role": "assistant", "content": "final answer", "timestamp": 1001.0},
    ]
    state = [
        {
            "role": "assistant",
            "content": "final answer",
            "timestamp": 1001.0,
            "_turnDuration": 42.5,
        },
    ]

    merged = merge_session_messages_append_only(sidecar, state)

    assert len(merged) == 1
    assert merged[0]["_turnDuration"] == 42.5


def test_api_sessions_overlays_webui_state_db_summary_after_desktop_append(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_desktop_sidebar_reconcile"
    sidecar_messages = [
        {"role": "user", "content": "old user", "timestamp": 1000.0},
        {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, list(sidecar_messages))
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": False})
    routes._clear_session_list_cache()

    first = _GetHandler("/api/sessions?sidebar_source=webui")
    routes.handle_get(first, urlparse(first.path))
    assert first.status == 200
    first_row = next(row for row in first.response_json["sessions"] if row["session_id"] == sid)
    assert first_row["message_count"] == 2

    # Simulate the official Hermes Desktop App continuing the same WebUI-origin
    # Hermes Agent session and settling its final rows into state.db. The second
    # request happens immediately, so it only updates if the WebUI sidebar cache
    # observes state.db changes even when the CLI/external-session tab is hidden.
    _append_state_db_rows(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "desktop user", "timestamp": 1002.0},
            {"role": "assistant", "content": "desktop assistant", "timestamp": 1003.0},
        ],
    )

    second = _GetHandler("/api/sessions?sidebar_source=webui")
    routes.handle_get(second, urlparse(second.path))
    assert second.status == 200
    row = next(row for row in second.response_json["sessions"] if row["session_id"] == sid)
    assert row["message_count"] == 4
    assert row["last_message_at"] == 1003.0
    assert row["updated_at"] == 1003.0


def test_api_sessions_reconciles_a_committed_append_under_transient_fingerprint_locks(monkeypatch, tmp_path):
    """Lock -> real producer -> committed append -> immediate handler/consumer.

    Two UNREADABLE content fingerprints compare equal, so the file-stat movement
    of an append that was really committed (a Desktop/CLI continuation) is what
    must reconcile the cached sidebar. ``tests/test_session_sidebar_cache.py``
    proves the real locked producer on its own; this test joins it to the
    handler and the cache consumer end to end.

    A real rollback-journal EXCLUSIVE lock is held around the real
    ``_sqlite_content_fingerprint`` read and released before the rebuild runs. Two
    rows are then committed, and the IMMEDIATE next
    ``/api/sessions?sidebar_source=webui`` request must show them.
    """
    import sqlite3

    import api.models as models
    import api.routes as routes

    sid = "webui_transient_lock_reconcile"
    sidecar_messages = [
        {"role": "user", "content": "cached user", "timestamp": 1000.0},
        {"role": "assistant", "content": "cached assistant", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    db_path = tmp_path / "state.db"
    _make_state_db(db_path, sid, list(sidecar_messages))
    monkeypatch.setattr(routes, "load_settings", lambda: {"show_cli_sessions": False})
    routes._clear_session_list_cache()

    real_fingerprint = models._sqlite_content_fingerprint
    state = {"lock_open": False, "locked_reads": 0}
    produced_under_lock = []
    builder_saw_open_lock = []

    def _fingerprint_under_writer_lock(path):
        """Run the real producer while a real writer lock is held.

        The wrapper is a scheduling device only: it returns the production value
        unchanged, so readability is judged on what production actually returned.
        """
        writer = sqlite3.connect(path, isolation_level=None)
        try:
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.execute("BEGIN EXCLUSIVE")
            state["lock_open"] = True
            state["locked_reads"] += 1
            try:
                value = real_fingerprint(path)
            finally:
                writer.execute("ROLLBACK")
                state["lock_open"] = False
        finally:
            writer.close()
        produced_under_lock.append(value)
        return value

    monkeypatch.setattr(models, "_sqlite_content_fingerprint", _fingerprint_under_writer_lock)

    real_builder = routes._build_session_list_cache_payload

    def _tracked_builder(*args, **kwargs):
        # A lock still open here would serialize the expensive rebuild behind the
        # external writer; the request path must never do that.
        builder_saw_open_lock.append(state["lock_open"])
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(routes, "_build_session_list_cache_payload", _tracked_builder)

    first = _GetHandler("/api/sessions?sidebar_source=webui")
    routes.handle_get(first, urlparse(first.path))
    assert first.status == 200
    first_row = next(row for row in first.response_json["sessions"] if row["session_id"] == sid)
    assert first_row["message_count"] == 2

    assert state["locked_reads"] >= 1, "the schedule must really hold a writer lock during the read"
    assert produced_under_lock, "the real fingerprint producer must have run under the lock"
    # Readability of the producer's own return value, checked outside the
    # consumer's catch boundaries: a locked read is UNREADABLE, never an equal
    # "unchanged" pair of Nones.
    assert all(
        models._content_fingerprint_readable(value) is False for value in produced_under_lock
    ), f"a locked fingerprint read must be unreadable, got {produced_under_lock!r}"

    before = db_path.stat()
    _append_state_db_rows(
        db_path,
        sid,
        [
            {"role": "user", "content": "desktop user", "timestamp": 1002.0},
            {"role": "assistant", "content": "desktop assistant", "timestamp": 1003.0},
        ],
    )
    after = db_path.stat()
    assert (after.st_mtime_ns, after.st_size) != (before.st_mtime_ns, before.st_size), (
        "the committed append must have changed the state.db file stat the stamp reads"
    )

    # Immediate next request: the same transient-lock schedule repeats on its
    # fingerprint read, so only the state.db stat movement (asserted above) can
    # reconcile it.
    second = _GetHandler("/api/sessions?sidebar_source=webui")
    routes.handle_get(second, urlparse(second.path))
    assert second.status == 200
    row = next(row for row in second.response_json["sessions"] if row["session_id"] == sid)

    conn = sqlite3.connect(db_path)
    try:
        direct_count, direct_tail = conn.execute(
            "SELECT COUNT(*), MAX(timestamp) FROM messages WHERE session_id = ?", (sid,)
        ).fetchone()
    finally:
        conn.close()

    assert row["message_count"] == direct_count == 4
    assert row["last_message_at"] == direct_tail == 1003.0
    assert row["updated_at"] == 1003.0
    assert len(builder_saw_open_lock) >= 2, "the append must have been rebuilt, not served from the cache"
    assert not any(builder_saw_open_lock), "rebuilds must run with the writer lock released"


def test_api_session_full_load_does_not_duplicate_state_db_prefix(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_desktop_full_reconcile"
    sidecar_messages = [
        {"role": "user", "content": "turn 1", "timestamp": 1000.0},
        {"role": "assistant", "content": "answer 1", "timestamp": 1001.0},
        {"role": "user", "content": "turn 2", "timestamp": 1002.0},
    ]
    desktop_tail = [
        {"role": "assistant", "content": "answer 2 from desktop", "timestamp": 1003.0},
        {"role": "user", "content": "desktop follow-up", "timestamp": 1004.0},
        {"role": "assistant", "content": "desktop final", "timestamp": 1005.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages + desktop_tail)

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == [
        "turn 1",
        "answer 1",
        "turn 2",
        "answer 2 from desktop",
        "desktop follow-up",
        "desktop final",
    ]
    assert handler.response_json["session"]["message_count"] == 6


def test_api_session_includes_state_db_messages_newer_than_webui_sidecar(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_001"
    sidecar_messages = [
        {"role": "user", "content": "old user", "timestamp": 1000.0},
        {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
            {"role": "user", "content": "external user", "timestamp": 1002.0},
            {"role": "assistant", "content": "external assistant", "timestamp": 1003.0},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    payload = handler.response_json
    messages = payload["session"]["messages"]
    assert [m["content"] for m in messages] == [
        "old user",
        "old assistant",
        "external user",
        "external assistant",
    ]
    assert payload["session"]["message_count"] == 4


def test_state_db_reader_can_filter_by_timestamp_floor(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_since_001"
    _install_test_session(monkeypatch, tmp_path, sid, [])
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old", "timestamp": 10.0},
            {"role": "assistant", "content": "kept", "timestamp": 20.0},
            {"role": "user", "content": "also kept", "timestamp": 30.0},
        ],
    )

    messages = models.get_state_db_session_messages(sid, since_timestamp=20.0)

    assert [m["content"] for m in messages] == ["kept", "also kept"]


def test_state_db_reader_since_timestamp_keeps_null_timestamp_rows(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_since_null_001"
    _install_test_session(monkeypatch, tmp_path, sid, [])
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old", "timestamp": 10.0},
            {"role": "assistant", "content": "null timestamp kept", "timestamp": None},
            {"role": "assistant", "content": "kept", "timestamp": 20.0},
        ],
    )

    messages = models.get_state_db_session_messages(sid, since_timestamp=20.0)

    assert [m["content"] for m in messages] == ["null timestamp kept", "kept"]


def test_limited_display_with_precomputed_sidecar_keeps_empty_state_db_guard(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_empty_state_guard"
    sidecar_messages = [
        {"role": "user", "content": "sidecar only", "timestamp": 10.0},
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)

    messages = routes._limited_webui_messages_for_display_with_sidecar(
        session,
        list(sidecar_messages),
        [],
    )

    assert messages == sidecar_messages


def test_msg_limit_session_load_reads_only_recent_state_db_tail(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        sidecar_messages
        + [
            {"role": "user", "content": "external user", "timestamp": 500.0},
            {"role": "assistant", "content": "external answer", "timestamp": 501.0},
        ],
    )

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        messages = real_reader(*args, **kwargs)
        captured["row_count"] = len(messages)
        return messages

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] == 200.0
    assert captured["row_count"] == 302
    messages = handler.response_json["session"]["messages"]
    assert messages == expected_window
    assert handler.response_json["session"]["_messages_offset"] == expected_offset
    assert messages[0]["content"] == "sidecar 472"
    assert messages[-2]["content"] == "external user"
    assert messages[-1]["content"] == "external answer"


def test_msg_limit_large_cumulative_compression_child_falls_back_when_ambiguous(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)

    child_messages = parent_messages + [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    session = models.Session(
        session_id="cumulative_child",
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        created_at=300.0,
        updated_at=900.0,
    )
    session.save(touch_updated_at=False)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    since_timestamp, selected_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        msg_limit=30,
    )

    assert since_timestamp is None
    assert captured["lineage_loads"] == 1
    assert selected_sidecar == child_messages
    assert base_offset == 0


@pytest.mark.parametrize(
    ("tool_payload_size", "expected_since_timestamp"),
    [
        (32, None),
        (510_000, 1.0),
    ],
)
def test_msg_limit_byte_threshold_preserves_base_offset_contract(
    monkeypatch,
    tmp_path,
    tool_payload_size,
    expected_since_timestamp,
):
    """Both byte-gate branches must keep the compression offset return shape."""
    import api.routes as routes

    sid = f"byte_sidecar_contract_{tool_payload_size}"
    sidecar_messages = [
        {"role": "user", "content": "start", "timestamp": 1.0},
        {"role": "tool", "content": "x" * tool_payload_size, "timestamp": 2.0},
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages)

    since_timestamp, selected_sidecar, base_offset = (
        routes._state_db_since_timestamp_for_limited_display(
            session,
            msg_limit=30,
        )
    )

    assert since_timestamp == expected_since_timestamp
    assert selected_sidecar == sidecar_messages
    assert base_offset == 0


def test_msg_limit_compression_child_fast_path_preserves_pagination_cursor(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_cursor"
    child_sid = "continuation_child_cursor"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    assert captured["lineage_loads"] == 0
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == len(parent_messages) + len(child_messages)
    assert first_payload["_messages_offset"] == len(parent_messages) + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    assert captured["lineage_loads"] == 1
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == len(parent_messages) + len(child_messages)
    assert second_payload["_messages_offset"] == len(parent_messages) + 440
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


def test_msg_limit_compression_child_with_tool_tail_keeps_fast_path(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes
    import api.streaming as streaming

    parent_sid = "parent_compression_snapshot_tool_tail"
    child_sid = "continuation_child_tool_tail"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx + 1)}
        for idx in range(120)
    ] + [
        {
            "role": "tool",
            "content": "newer tool result",
            "timestamp": 500.0,
            "tool_call_id": "tool-tail",
            "tool_name": "tail_tool",
        },
        {
            "role": "assistant",
            "content": "",
            "timestamp": 501.0,
            "_partial": True,
        },
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 600.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        created_at=300.0,
        updated_at=1200.0,
    )
    boundary = streaming._compression_disjoint_parent_boundary(child, parent_sid)
    assert boundary is not None
    assert boundary["last_message_at"] == 120.0
    child.compression_disjoint_parent_boundary = boundary
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(
        routes,
        "_webui_sidecar_lineage_messages_for_display",
        wrapped_lineage_loader,
    )
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured == {"lineage_loads": 0, "parent_full_loads": 0}
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages)
    assert payload["_messages_offset"] == len(parent_messages) + 470
    assert [message["content"] for message in payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]


def test_msg_limit_state_enrichment_does_not_mutate_cached_compression_child(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_enrichment"
    child_sid = "continuation_child_enrichment"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(1000)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 1000.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    state_messages = [dict(message) for message in child_messages]
    state_messages[-15]["api_content"] = json.dumps(
        [{"type": "input_text", "text": "provider payload"}]
    )
    _make_state_db(tmp_path / "state.db", child_sid, state_messages)

    original_child_messages = [dict(message) for message in child.messages]
    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))
    first_payload = first.response_json["session"]

    assert first.status == 200
    assert captured["lineage_loads"] > 0, (
        "state enrichment must fail closed to the full lineage path"
    )
    assert child.messages == original_child_messages
    assert all("api_content" not in message for message in child.messages)

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(second, urlparse(second.path))
    second_payload = second.response_json["session"]

    assert second.status == 200
    assert child.messages == original_child_messages
    assert first_payload["message_count"] == second_payload["message_count"] == 1500
    assert first_payload["_messages_offset"] == second_payload["_messages_offset"] == 1470
    assert first_payload["messages"] == second_payload["messages"]


def test_msg_limit_compression_child_fuzzy_state_replay_falls_back_to_full_lineage(
    monkeypatch,
    tmp_path,
):
    """A child-only fuzzy replay proof must not hide a row in full coordinates."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_fuzzy_state_replay"
    child_sid = "continuation_child_fuzzy_state_replay"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(1000)
    ]
    child_messages = [
        {
            "role": "assistant",
            "content": f"child {idx}",
            "timestamp": 1000.0 + idx,
        }
        for idx in range(500)
    ]
    state_messages = [
        {
            "role": "assistant",
            "content": "child 499 extended",
            "timestamp": 1500.0,
        }
    ]

    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 900.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(
            parent,
            child_messages,
        ),
        created_at=1000.0,
        updated_at=1600.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, state_messages)

    child_only = routes._limited_webui_messages_for_display_with_sidecar(
        child,
        child_messages,
        state_messages,
        allow_cache=False,
    )
    full_lineage = routes.merge_session_messages_append_only(
        [*parent_messages, *child_messages],
        state_messages,
        incoming_provenance="state_db",
    )
    assert child_only == child_messages
    assert full_lineage[-1]["content"] == "child 499 extended"

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(
        routes,
        "_webui_sidecar_lineage_messages_for_display",
        wrapped_lineage_loader,
    )
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] >= 1
    assert captured["parent_full_loads"] >= 1
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages) + 1
    assert payload["_messages_offset"] == payload["message_count"] - 30
    assert payload["messages"][-1]["content"] == "child 499 extended"


def test_cancelled_successor_enrichment_uses_isolated_owner_projection():
    import api.models as models
    import api.routes as routes

    saved_messages = [
        {
            "message_id": "cancel-owner",
            "role": "user",
            "content": "stop this",
            "timestamp": 10.0,
        },
        {
            "message_id": "recovered-partial",
            "role": "assistant",
            "content": "partial",
            "timestamp": 11.0,
            "_recovered_from_cancel_journal": True,
        },
        {
            "message_id": "cancel-carrier",
            "role": "assistant",
            "content": "Cancelled",
            "timestamp": 12.0,
            "_error": True,
        },
        {
            "message_id": "saved-user",
            "role": "user",
            "content": "continue",
            "timestamp": 20.0,
        },
        {
            "message_id": "saved-answer",
            "role": "assistant",
            "content": "continued",
            "timestamp": 21.0,
        },
    ]
    state_messages = [dict(message) for message in saved_messages]
    state_messages[-2]["api_content"] = json.dumps(
        [{"type": "input_text", "text": "provider user"}]
    )
    state_messages[-1]["api_content"] = json.dumps(
        [{"type": "output_text", "text": "provider answer"}]
    )
    session = models.Session(
        session_id="cancelled-successor-owner-isolation",
        messages=saved_messages,
    )
    original_messages = [dict(message) for message in session.messages]

    first = routes._limited_webui_messages_for_display_with_sidecar(
        session,
        session.messages,
        [dict(message) for message in state_messages],
        allow_cache=False,
    )
    second = routes._limited_webui_messages_for_display_with_sidecar(
        session,
        session.messages,
        [dict(message) for message in state_messages],
        allow_cache=False,
    )

    assert session.messages == original_messages
    assert first == second
    assert first[-2]["api_content"] == state_messages[-2]["api_content"]
    assert first[-1]["api_content"] == state_messages[-1]["api_content"]


def test_msg_limit_cumulative_child_warm_reads_reuse_owner_provenance(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_owner_cache"
    child_sid = "cumulative_child_owner_cache"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        *[dict(message) for message in parent_messages],
        *[
            {"role": "assistant", "content": f"child {idx}", "timestamp": 120.0 + idx}
            for idx in range(500)
        ],
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    monkeypatch.setattr(routes, "SESSION_DIR", tmp_path / "sessions")
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    with routes._lineage_display_cache_lock:
        routes._lineage_display_cache.clear()
    with routes._display_merge_cache_lock:
        routes._display_merge_cache.clear()

    parent_loads = 0
    real_load = routes.Session.load.__func__

    def counted_load(cls, session_id):
        nonlocal parent_loads
        if session_id == parent_sid:
            parent_loads += 1
        return real_load(cls, session_id)

    monkeypatch.setattr(routes.Session, "load", classmethod(counted_load))

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))
    first_payload = first.response_json["session"]
    loads_after_first = parent_loads

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(second, urlparse(second.path))
    second_payload = second.response_json["session"]

    assert first.status == second.status == 200
    assert loads_after_first == 1
    assert parent_loads == loads_after_first, (
        "warm bounded reads must reuse exact owner provenance"
    )
    assert first_payload["message_count"] == second_payload["message_count"] == 620
    assert first_payload["_messages_offset"] == second_payload["_messages_offset"] == 590
    assert first_payload["messages"] == second_payload["messages"]


def test_loaded_prefix_count_requires_the_complete_child_sequence():
    import api.routes as routes

    sidecar = [
        {"id": f"child-{idx}", "role": "assistant", "content": f"child {idx}"}
        for idx in range(5)
    ]
    merged = [
        *sidecar[:3],
        {"id": "decoy", "role": "assistant", "content": "not the child"},
        {"id": "parent", "role": "assistant", "content": "parent prefix"},
        *sidecar,
    ]

    assert routes._loaded_prefix_count_before_sidecar(merged, sidecar) == 5


def test_limited_compression_projection_rejects_hidden_coordinate_changes():
    import api.routes as routes

    child = [
        {"id": "child-1", "role": "assistant", "content": "visible", "timestamp": 1.0}
    ]
    hidden = {
        "id": "hidden-1",
        "role": "user",
        "content": "internal",
        "timestamp": 0.5,
        "_source": "delegation_wakeup",
    }

    assert routes._visible_message_identity_sequence([hidden, *child]) == (
        routes._visible_message_identity_sequence(child)
    )
    assert not routes._limited_compression_child_projection_unchanged(
        [hidden, *child],
        child,
        [],
    )


def test_msg_limit_compression_child_fast_path_filters_tool_calls_in_child_coordinates(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_tool_calls"
    child_sid = "continuation_child_tool_calls"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        tool_calls=[
            {"name": "older-child-tool", "assistant_msg_idx": 100},
            {"name": "visible-older-child-tool", "assistant_msg_idx": 445},
            {"name": "visible-child-tool", "assistant_msg_idx": 475},
            {
                "name": "global-older-window-decoy",
                "assistant_msg_idx": len(parent_messages) + 445,
            },
            {
                "name": "global-window-decoy",
                "assistant_msg_idx": len(parent_messages) + 475,
            },
        ],
        anchor_activity_scenes={
            "child-local-scene": {
                "version": "anchor_activity_scene_record_v1",
                "message_index": 475,
                "message_ref": "child-local-scene",
                "stream_id": "stream-child-local-scene",
                "scene": {
                    "version": "activity_scene_v1",
                    "mode": "compact_worklog",
                    "activity_rows": [{"row_id": "tool-visible", "role": "tool"}],
                    "final_answer": "child 475",
                },
                "updated_at": 900.0,
            }
        },
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(
        routes,
        "_webui_sidecar_lineage_messages_for_display",
        wrapped_lineage_loader,
    )
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] == 0
    assert captured["parent_full_loads"] == 0
    payload = handler.response_json["session"]
    assert payload["_messages_offset"] == len(parent_messages) + 470
    assert payload["tool_calls"] == [
        {"name": "visible-child-tool", "assistant_msg_idx": 5}
    ]
    assert payload["messages"][5]["_anchor_activity_scene"]["final_answer"] == "child 475"

    older = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={payload['_messages_offset']}"
    )
    routes.handle_get(older, urlparse(older.path))

    assert older.status == 200
    older_payload = older.response_json["session"]
    assert older_payload["_messages_offset"] == len(parent_messages) + 440
    assert older_payload["tool_calls"] == [
        {"name": "visible-older-child-tool", "assistant_msg_idx": 5}
    ]


@pytest.mark.parametrize(
    "todo_state",
    [
        pytest.param(None, id="null"),
        pytest.param({"todos": []}, id="small-object"),
    ],
)
def test_metadata_prefix_small_todo_keeps_unrelated_fields_on_ordinary_budget(
    tmp_path,
    todo_state,
):
    """A small todo value must not widen unrelated metadata reads."""
    import api.models as models

    path = tmp_path / "small-todo-oversized-unrelated.json"
    payload = {
        "session_id": "small-todo-oversized-unrelated",
        "todo_state": todo_state,
        "compression_anchor_summary": "x" * (models._METADATA_PREFIX_MAX_BYTES + 4096),
        "messages": [],
    }
    raw = json.dumps(payload, ensure_ascii=False)
    messages_offset = raw.index('"messages"')
    assert models._METADATA_PREFIX_MAX_BYTES < messages_offset
    assert messages_offset < models._TODO_STATE_METADATA_PREFIX_MAX_BYTES
    path.write_text(raw, encoding="utf-8")

    assert models._read_metadata_json_prefix(path) is None


def test_metadata_prefix_large_todo_at_ordinary_budget_edge_uses_bounded_reads(
    monkeypatch,
    tmp_path,
):
    """A valid large Todo at the last ordinary byte must not cause tiny reads."""
    import builtins
    import api.models as models

    todo_state = {
        "todos": [
            {
                "id": "large",
                "content": "x" * (256 * 1024),
                "status": "pending",
            },
        ],
    }
    todo_json = json.dumps(todo_state, separators=(",", ":"))
    before_padding = '{"padding":"'
    before_todo = '","todo_state":'
    target_todo_start = models._METADATA_PREFIX_MAX_BYTES - 1
    padding_size = target_todo_start - len(
        f"{before_padding}{before_todo}".encode("utf-8")
    )
    raw = (
        f"{before_padding}{'p' * padding_size}{before_todo}"
        f'{todo_json},"messages":[]}}'
    )
    todo_start = raw.index(todo_json)
    assert len(raw[:todo_start].encode("utf-8")) == target_todo_start

    path = tmp_path / "large-todo-at-budget-edge.json"
    path.write_text(raw, encoding="utf-8")
    metrics = {"bytes_read": 0, "read_count": 0}
    real_open = builtins.open

    class _MeteredFile:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            chunk = self._handle.read(size)
            metrics["read_count"] += 1
            metrics["bytes_read"] += len(chunk)
            return chunk

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    monkeypatch.setattr(
        models,
        "open",
        lambda *args, **kwargs: _MeteredFile(real_open(*args, **kwargs)),
        raising=False,
    )

    prefix = models._read_metadata_json_prefix(path)

    assert prefix is not None
    assert json.loads(prefix)["todo_state"] == todo_state
    assert metrics["bytes_read"] <= (
        models._METADATA_PREFIX_MAX_BYTES
        + len(todo_json.encode("utf-8"))
        + models._METADATA_PREFIX_FIRST_STAGE_BYTES
    )
    assert metrics["read_count"] <= 64


def test_metadata_prefix_invalid_todo_cannot_return_an_oversized_prefix(tmp_path):
    """Speculative Todo bytes cannot validate unrelated metadata after corruption."""
    import api.models as models

    todo_start = (
        models._METADATA_PREFIX_MAX_BYTES
        - models._METADATA_PREFIX_FIRST_STAGE_BYTES
    )
    before_padding = '{"padding":"'
    before_todo = '","todo_state":'
    padding_size = todo_start - len(f"{before_padding}{before_todo}".encode("utf-8"))
    malformed_todo = (
        '{"payload":"'
        + "x" * (models._METADATA_PREFIX_FIRST_STAGE_BYTES + 1024)
        + '"]'
    )
    raw = (
        f"{before_padding}{'p' * padding_size}{before_todo}"
        f'{malformed_todo},"messages":[]}}'
    )
    assert len(raw[: raw.index(malformed_todo)].encode("utf-8")) == todo_start
    assert len(raw[: raw.index('"messages"')].encode("utf-8")) > (
        models._METADATA_PREFIX_MAX_BYTES
    )

    path = tmp_path / "invalid-todo-oversized-prefix.json"
    path.write_text(raw, encoding="utf-8")

    assert models._read_metadata_json_prefix(path) is None


def test_metadata_prefix_custom_budget_above_todo_cap_is_not_reduced(tmp_path):
    """Todo detection must not lower a caller's larger ordinary byte budget."""
    import api.models as models

    custom_budget = 9 * 1024 * 1024
    todo_start = 4 * 1024 * 1024
    before_padding = '{"padding":"'
    before_todo = '","todo_state":'
    padding_size = todo_start - len(f"{before_padding}{before_todo}".encode("utf-8"))
    todo_state = {"payload": "x" * (4 * 1024 * 1024 + 256 * 1024)}
    todo_json = json.dumps(todo_state, separators=(",", ":"))
    raw = (
        f"{before_padding}{'p' * padding_size}{before_todo}"
        f'{todo_json},"messages":[]}}'
    )
    messages_start = len(raw[: raw.index('"messages"')].encode("utf-8"))
    assert models._TODO_STATE_METADATA_PREFIX_MAX_BYTES < messages_start
    assert messages_start < custom_budget

    path = tmp_path / "custom-budget-above-todo-cap.json"
    path.write_text(raw, encoding="utf-8")

    prefix = models._read_metadata_json_prefix(path, max_prefix_bytes=custom_budget)

    assert prefix is not None
    assert json.loads(prefix)["todo_state"] == todo_state


@pytest.mark.parametrize(
    ("alignment", "boundary_delta"),
    [
        pytest.param("end", -1, id="todo-ends-before-stage-boundary"),
        pytest.param("end", 1, id="todo-crosses-stage-boundary"),
        pytest.param("start", -1, id="todo-starts-before-ordinary-budget"),
    ],
)
def test_metadata_prefix_small_todo_never_spends_extended_budget_on_following_field(
    monkeypatch,
    tmp_path,
    alignment,
    boundary_delta,
):
    """A tiny Todo permits bounded lookahead only at the ordinary-budget edge."""
    import builtins
    import api.models as models

    message = {
        "role": "tool",
        "content": json.dumps({
            "todos": [
                {"id": "t", "content": "", "status": "pending"},
            ],
        }),
    }
    session = _install_test_session(
        monkeypatch,
        tmp_path,
        f"todo-prefix-physical-read-{alignment}-{boundary_delta}",
        [message],
    )
    session.pre_compression_snapshot = True
    session.context_engine_state = {
        "unrelated": "u" * (2 * models._METADATA_PREFIX_MAX_BYTES),
    }

    def todo_span():
        text = session.path.read_text(encoding="utf-8")
        todo_pos = models._find_top_level_json_key(text, "todo_state")
        assert todo_pos is not None
        span = models._top_level_json_object_value_span(text, todo_pos)
        assert span is not None and span[1] is not None
        start, end = span
        return (
            len(text[start:end].encode("utf-8")),
            len(text[:start].encode("utf-8")),
            len(text[:end].encode("utf-8")),
            text,
        )

    session.save(touch_updated_at=False)
    todo_bytes, _, _, _ = todo_span()
    target_todo_bytes = 186
    assert todo_bytes <= target_todo_bytes
    message["content"] = json.dumps({
        "todos": [
            {
                "id": "t",
                "content": "x" * (target_todo_bytes - todo_bytes),
                "status": "pending",
            },
        ],
    })
    session.messages = [message]
    session.save(touch_updated_at=False)
    todo_bytes, todo_start, todo_end, _ = todo_span()
    assert todo_bytes == target_todo_bytes

    stage_boundary = sum(
        models._METADATA_PREFIX_FIRST_STAGE_BYTES * (2**power)
        for power in range(4)
    )
    target_position = (
        stage_boundary + boundary_delta
        if alignment == "end"
        else models._METADATA_PREFIX_MAX_BYTES + boundary_delta
    )
    current_position = todo_end if alignment == "end" else todo_start
    assert current_position < target_position
    session.compression_anchor_summary = "a" * (target_position - current_position)
    session.save(touch_updated_at=False)
    todo_bytes, todo_start, todo_end, _ = todo_span()
    current_position = todo_end if alignment == "end" else todo_start
    adjustment = target_position - current_position
    if adjustment > 0:
        session.compression_anchor_summary += "a" * adjustment
    elif adjustment < 0:
        session.compression_anchor_summary = session.compression_anchor_summary[:adjustment]
    if adjustment:
        session.save(touch_updated_at=False)
    todo_bytes, todo_start, todo_end, text = todo_span()
    assert todo_bytes == target_todo_bytes
    assert (todo_end if alignment == "end" else todo_start) == target_position
    assert len(text[: text.index('"messages"')].encode("utf-8")) > (
        models._METADATA_PREFIX_MAX_BYTES + todo_bytes
    )

    metrics = {"bytes_read": 0, "open_count": 0, "read_count": 0}
    real_open = builtins.open

    class _MeteredFile:
        def __init__(self, handle):
            self._handle = handle

        def read(self, size=-1):
            chunk = self._handle.read(size)
            metrics["read_count"] += 1
            metrics["bytes_read"] += len(chunk)
            return chunk

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def metered_open(*args, **kwargs):
        metrics["open_count"] += 1
        return _MeteredFile(real_open(*args, **kwargs))

    monkeypatch.setattr(models, "open", metered_open, raising=False)

    assert models._read_metadata_json_prefix(session.path) is None
    assert metrics["open_count"] == 1
    lookahead = (
        min(todo_bytes, models._METADATA_PREFIX_FIRST_STAGE_BYTES)
        if alignment == "start"
        else 0
    )
    assert metrics["bytes_read"] <= (
        models._METADATA_PREFIX_MAX_BYTES + todo_bytes + lookahead
    )
    if alignment == "start":
        assert metrics["read_count"] <= 64


def test_msg_limit_compression_child_prefix_miss_falls_back_before_parent_full_load(
    monkeypatch,
    tmp_path,
):
    """A metadata-prefix miss must not full-parse inside the omission proof."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_prefix_miss"
    child_sid = "continuation_child_prefix_miss"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.save(touch_updated_at=False)
    boundary = _disjoint_parent_boundary(parent, child_messages)

    # Put a valid but oversized ordinary metadata field before todo_state and
    # messages. The bounded prefix reader must miss it without granting itself
    # the todo-specific 8 MiB ceiling; a full JSON parse would still succeed.
    parent_payload = json.loads(parent.path.read_text(encoding="utf-8"))
    assert "todo_state" in parent_payload
    reordered_parent = {
        key: parent_payload[key]
        for key in ("session_id", "title", "created_at", "updated_at")
    }
    reordered_parent["compression_anchor_summary"] = "x" * (
        models._METADATA_PREFIX_MAX_BYTES + 4096
    )
    for key, value in parent_payload.items():
        if key in reordered_parent or key in {"todo_state", "messages"}:
            continue
        reordered_parent[key] = value
    reordered_parent["todo_state"] = parent_payload["todo_state"]
    reordered_parent["messages"] = parent_payload["messages"]
    parent.path.write_text(
        json.dumps(reordered_parent, ensure_ascii=False),
        encoding="utf-8",
    )
    assert models._read_metadata_json_prefix(parent.path) is None

    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=boundary,
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    events = []

    def wrapped_lineage_loader(*args, **kwargs):
        events.append("lineage")
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            events.append("parent-full-load")
        return real_session_load(cls, sid)

    monkeypatch.setattr(
        routes,
        "_webui_sidecar_lineage_messages_for_display",
        wrapped_lineage_loader,
    )
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert events[0] == "lineage"
    assert "parent-full-load" in events
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages)
    assert payload["_messages_offset"] == len(parent_messages) + 470


def test_display_rebased_tool_calls_require_an_exact_integer_owner():
    import api.routes as routes

    assert routes._display_rebased_tool_calls(
        [
            {"name": "valid", "assistant_msg_idx": 2},
            {"name": "unmapped", "assistant_msg_idx": 3},
            {"name": "missing"},
            {"name": "string", "assistant_msg_idx": "2"},
            {"name": "boolean", "assistant_msg_idx": True},
            "not-a-card",
        ],
        {2: 9},
    ) == [{"name": "valid", "assistant_msg_idx": 9}]


def test_msg_limit_preloaded_lineage_cache_preserves_child_owner_projection(
    monkeypatch,
    tmp_path,
):
    """Owner maps must survive the ordinary bounded lineage-cache preload."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_preloaded_lineage_owner_map"
    child_sid = "child_preloaded_lineage_owner_map"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(4)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 10.0 + idx}
        for idx in range(40)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    monkeypatch.setattr(routes, "SESSION_DIR", tmp_path / "sessions", raising=False)
    parent.pre_compression_snapshot = True
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        tool_calls=[{"name": "visible-child-tool", "assistant_msg_idx": 35}],
        anchor_activity_scenes={
            "child-local-scene": {
                "version": "anchor_activity_scene_record_v1",
                "message_index": 35,
                "message_ref": "child-local-scene",
                "stream_id": "stream-child-local-scene",
                "scene": {
                    "version": "activity_scene_v1",
                    "mode": "compact_worklog",
                    "activity_rows": [{"row_id": "tool-visible", "role": "tool"}],
                    "final_answer": "child 35",
                },
                "updated_at": 50.0,
            }
        },
        parent_session_id=parent_sid,
        created_at=10.0,
        updated_at=50.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    path = f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=10"
    first = _GetHandler(path)
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    first_payload = first.response_json["session"]
    assert first_payload["_messages_offset"] == len(parent_messages) + 30
    assert first_payload["tool_calls"] == [
        {"name": "visible-child-tool", "assistant_msg_idx": 5}
    ]
    assert first_payload["messages"][5]["_anchor_activity_scene"]["final_answer"] == "child 35"

    cached = _GetHandler(path)
    routes.handle_get(cached, urlparse(cached.path))

    assert cached.status == 200
    assert cached.response_json["session"]["messages"] == first_payload["messages"]
    assert cached.response_json["session"]["tool_calls"] == first_payload["tool_calls"]


def test_msg_limit_projection_fallback_rebases_child_metadata_across_interleaved_state_row(
    monkeypatch,
    tmp_path,
):
    """A state-only row between child rows must not detach child-local cards/scenes."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_interleaved_metadata"
    child_sid = "continuation_child_interleaved_metadata"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    interleaved = {
        "role": "user",
        "content": "state.db interleaved child row",
        "timestamp": 774.5,
    }
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        tool_calls=[
            {"name": "visible-child-tool", "assistant_msg_idx": 475},
            {"name": "missing-owner"},
            {"name": "string-owner", "assistant_msg_idx": "475"},
        ],
        anchor_activity_scenes={
            "child-local-scene": {
                "version": "anchor_activity_scene_record_v1",
                "message_index": 475,
                "message_ref": "child-local-scene",
                "stream_id": "stream-child-local-scene",
                "scene": {
                    "version": "activity_scene_v1",
                    "mode": "compact_worklog",
                    "activity_rows": [{"row_id": "tool-visible", "role": "tool"}],
                    "final_answer": "child 475",
                },
                "updated_at": 900.0,
            }
        },
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    state_rows = [*child_messages[:475], interleaved, *child_messages[475:]]
    _make_state_db(tmp_path / "state.db", child_sid, state_rows)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] >= 1
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(state_rows)
    assert payload["_messages_offset"] == len(parent_messages) + len(state_rows) - 30
    assert [msg["content"] for msg in payload["messages"][:6]] == [
        "child 471",
        "child 472",
        "child 473",
        "child 474",
        "state.db interleaved child row",
        "child 475",
    ]
    assert payload["tool_calls"] == [
        {"name": "visible-child-tool", "assistant_msg_idx": 5}
    ]
    assert payload["messages"][5]["_anchor_activity_scene"]["final_answer"] == "child 475"

    cached = _GetHandler(handler.path)
    routes.handle_get(cached, urlparse(cached.path))

    assert cached.status == 200
    cached_payload = cached.response_json["session"]
    assert cached_payload["_messages_offset"] == payload["_messages_offset"]
    assert cached_payload["messages"] == payload["messages"]
    assert cached_payload["tool_calls"] == payload["tool_calls"]

    full = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=all"
    )
    routes.handle_get(full, urlparse(full.path))

    assert full.status == 200
    full_payload = full.response_json["session"]
    assert full_payload["_messages_offset"] == 0
    assert full_payload["message_count"] == len(parent_messages) + len(state_rows)
    child_475_display_index = len(parent_messages) + 475 + 1
    assert full_payload["messages"][child_475_display_index]["content"] == "child 475"
    assert full_payload["tool_calls"] == [
        {
            "name": "visible-child-tool",
            "assistant_msg_idx": child_475_display_index,
        }
    ]
    assert (
        full_payload["messages"][child_475_display_index]["_anchor_activity_scene"]["final_answer"]
        == "child 475"
    )


def test_parent_and_straddling_pages_do_not_leak_child_local_hydration_coordinates(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_hydration_coordinate_window"
    child_sid = "child_hydration_coordinate_window"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(4)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 10.0 + idx}
        for idx in range(4)
    ]
    colliding_parent_ref = routes._assistant_anchor_scene_message_ref(parent_messages[2])
    assert colliding_parent_ref
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 5.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        tool_calls=[
            {"name": "child-zero", "assistant_msg_idx": 0},
            {"name": "child-two", "assistant_msg_idx": 2},
        ],
        # This stale child-owned record deliberately forges the exact ref and
        # scene text of a parent row. A parent-only or straddling page must still
        # enforce the projected child owner index before hydrating by ref.
        anchor_activity_scenes={
            "stale-child-zero": {
                "version": "anchor_activity_scene_record_v1",
                "message_index": 0,
                "message_ref": colliding_parent_ref,
                "stream_id": "stale-child-stream",
                "scene": {
                    "version": "activity_scene_v1",
                    "mode": "compact_worklog",
                    "activity_rows": [],
                    "final_answer": "parent 2",
                },
                "updated_at": 20.0,
            }
        },
        parent_session_id=parent_sid,
        created_at=10.0,
        updated_at=20.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    parent_only = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        "&msg_limit=2&msg_before=4"
    )
    routes.handle_get(parent_only, urlparse(parent_only.path))

    assert parent_only.status == 200
    parent_payload = parent_only.response_json["session"]
    assert parent_payload["_messages_offset"] == 2
    assert [msg["content"] for msg in parent_payload["messages"]] == [
        "parent 2",
        "parent 3",
    ]
    assert parent_payload["tool_calls"] == []
    assert all("_anchor_activity_scene" not in msg for msg in parent_payload["messages"])

    straddling = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        "&msg_limit=4&msg_before=6"
    )
    routes.handle_get(straddling, urlparse(straddling.path))

    assert straddling.status == 200
    straddling_payload = straddling.response_json["session"]
    assert straddling_payload["_messages_offset"] == 2
    assert [msg["content"] for msg in straddling_payload["messages"]] == [
        "parent 2",
        "parent 3",
        "child 0",
        "child 1",
    ]
    assert straddling_payload["tool_calls"] == [
        {"name": "child-zero", "assistant_msg_idx": 2}
    ]
    assert all(
        "_anchor_activity_scene" not in msg
        for msg in straddling_payload["messages"]
    )


def test_msg_limit_partial_parent_suffix_replay_falls_back_with_contiguous_pagination(
    monkeypatch,
    tmp_path,
):
    """A stale disjoint marker must not authorize a child rewritten with a parent suffix."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_suffix_replay"
    child_sid = "continuation_child_suffix_replay"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(1000)
    ]
    new_child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 1000.0 + idx}
        for idx in range(400)
    ]
    child_messages = parent_messages[-100:] + new_child_messages
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 800.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=new_child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(
            parent,
            new_child_messages,
        ),
        created_at=900.0,
        updated_at=1500.0,
    )
    child.save(touch_updated_at=False)
    # Simulate a later recovery rewrite that replays part of the parent while
    # retaining the once-valid marker. The marker's child digest/count must make
    # this fail closed instead of restoring the 1,500-row metadata overcount.
    child.messages = child_messages
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    assert captured["parent_full_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == 1400
    assert first_payload["_messages_offset"] == 1370
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(370, 400)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == 1400
    assert second_payload["_messages_offset"] == 1340
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(340, 370)
    ]


@pytest.mark.parametrize(
    "mutation",
    [
        "content",
        "api_content",
        "tool_calls",
        "timestamp",
        "hidden_source",
        "lone_surrogate",
    ],
)
def test_msg_limit_same_id_child_rewrite_invalidates_disjoint_boundary(
    monkeypatch,
    tmp_path,
    mutation,
):
    """A stable message id must not hide semantic child mutations from the proof."""
    import api.models as models
    import api.routes as routes

    parent_sid = f"parent_compression_snapshot_same_id_{mutation}"
    child_sid = f"continuation_child_same_id_{mutation}"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    original_child_messages = [
        {
            "id": f"child-message-{idx}",
            "role": "assistant",
            "content": f"child {idx}",
            "timestamp": 300.0 + idx,
        }
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=original_child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(
            parent,
            original_child_messages,
        ),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)

    mutated_child_messages = [dict(msg) for msg in original_child_messages]
    if mutation == "content":
        mutated_child_messages[0]["content"] = "rewritten child content"
    elif mutation == "api_content":
        mutated_child_messages[0]["api_content"] = "rewritten provider sidecar"
    elif mutation == "tool_calls":
        mutated_child_messages[0]["tool_calls"] = [
            {
                "id": "call-rewritten",
                "type": "function",
                "function": {"name": "rewritten_tool", "arguments": "{}"},
            }
        ]
    elif mutation == "timestamp":
        mutated_child_messages[0]["timestamp"] = 300.25
    elif mutation == "hidden_source":
        mutated_child_messages[0]["_source"] = "delegation_wakeup"
    else:
        # Session.save() losslessly escapes lone provider surrogates. Digest
        # validation must likewise reject this stale marker without turning a
        # bounded GET into a UnicodeEncodeError.
        mutated_child_messages[0]["content"] = "rewritten \ud800 child content"
    child.messages = mutated_child_messages
    child.save(touch_updated_at=False)

    since_timestamp, selected_sidecar, base_offset = (
        routes._state_db_since_timestamp_for_limited_display(
            child,
            msg_limit=30,
        )
    )
    full_lineage = routes._webui_sidecar_lineage_messages_for_display(child)

    assert since_timestamp is None
    assert base_offset == 0
    assert selected_sidecar == full_lineage
    assert full_lineage == parent_messages + mutated_child_messages


def test_archived_parent_digest_supports_losslessly_escaped_lone_surrogates(
    monkeypatch,
    tmp_path,
):
    """The archived-parent proof must support every string Session.save persists."""
    import api.models as models

    parent_sid = "parent_compression_snapshot_lone_surrogate"
    parent_messages = [
        {
            "role": "assistant",
            "content": "provider fragment \ud800 retained",
            "timestamp": 1.0,
        }
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.save(touch_updated_at=False)

    metadata = models.Session.load_metadata_only(
        parent_sid,
        allow_full_load_fallback=False,
    )

    assert metadata is not None
    assert metadata._metadata_messages_digest == (
        models._compression_parent_messages_digest(parent_messages)
    )


def test_msg_limit_same_metadata_parent_rewrite_invalidates_disjoint_boundary(
    monkeypatch,
    tmp_path,
):
    """Parent content identity, not timestamps/counts alone, owns omission safety."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_same_metadata_rewrite"
    child_sid = "continuation_child_same_metadata_rewrite"
    parent_messages = [
        {"role": "assistant", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(1000)
    ]
    child_messages = [
        {
            "role": "assistant",
            "content": f"child {idx}",
            "timestamp": 1000.0 + idx,
        }
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 900.0
    parent.save(touch_updated_at=False)
    boundary = _disjoint_parent_boundary(parent, child_messages)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=boundary,
        created_at=1000.0,
        updated_at=1600.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    # Keep every timestamp/count/updated_at marker unchanged while replacing an
    # interior parent row with a visible identity that overlaps the child. The
    # canonical full lineage now has one fewer row than the once-valid marker.
    rewritten_parent_messages = [dict(message) for message in parent_messages]
    rewritten_parent_messages[400]["content"] = "child 0"
    parent.messages = rewritten_parent_messages
    parent.updated_at = boundary["parent_updated_at"]
    parent.save(touch_updated_at=False)
    expected_lineage = routes.merge_session_messages_append_only(
        rewritten_parent_messages,
        child_messages,
    )
    assert len(expected_lineage) == len(parent_messages) + len(child_messages) - 1

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(
        routes,
        "_webui_sidecar_lineage_messages_for_display",
        wrapped_lineage_loader,
    )
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] >= 1
    assert captured["parent_full_loads"] >= 1
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(expected_lineage)
    assert payload["_messages_offset"] == len(expected_lineage) - 30
    assert [message["content"] for message in payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        pytest.param("last_message_at", 9.5, id="stale-parent-last-message"),
        pytest.param("message_count", True, id="boolean-parent-count"),
        pytest.param("message_count", 1.25, id="fractional-parent-count"),
        pytest.param("visible_message_count", True, id="boolean-visible-count"),
        pytest.param("child_message_count", True, id="boolean-child-count"),
    ],
)
def test_disjoint_boundary_rejects_unproven_timestamp_and_non_integer_counts(
    monkeypatch,
    tmp_path,
    field,
    invalid_value,
):
    import api.models as models
    import api.routes as routes

    parent_sid = f"strict_boundary_parent_{field}_{str(invalid_value).replace('.', '_')}"
    child_sid = f"strict_boundary_child_{field}_{str(invalid_value).replace('.', '_')}"
    parent_messages = [
        {"role": "user", "content": "parent", "timestamp": 10.0},
    ]
    child_messages = [
        {"role": "assistant", "content": "child", "timestamp": 20.0},
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 15.0
    parent.save(touch_updated_at=False)
    boundary = _disjoint_parent_boundary(parent, child_messages)
    boundary[field] = invalid_value
    child = models.Session(
        session_id=child_sid,
        workspace=str(tmp_path),
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=boundary,
        created_at=20.0,
        updated_at=21.0,
    )

    assert routes._validated_omitted_compression_parent_metadata(
        child,
        child_messages,
    ) is None


def test_disjoint_boundary_requires_persisted_parent_last_message_metadata(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "legacy_boundary_parent_without_last_message"
    child_sid = "legacy_boundary_child_without_last_message"
    parent_messages = [
        {"role": "user", "content": "parent", "timestamp": 10.0},
    ]
    child_messages = [
        {"role": "assistant", "content": "child", "timestamp": 20.0},
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 15.0
    parent.save(touch_updated_at=False)
    parent_payload = json.loads(parent.path.read_text(encoding="utf-8"))
    parent_payload.pop("last_message_at", None)
    parent.path.write_text(
        json.dumps(parent_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    child = models.Session(
        session_id=child_sid,
        workspace=str(tmp_path),
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(
            parent,
            child_messages,
        ),
        created_at=20.0,
        updated_at=21.0,
    )

    assert routes._validated_omitted_compression_parent_metadata(
        child,
        child_messages,
    ) is None


def test_msg_limit_canonicalized_parent_falls_back_with_contiguous_pagination(
    monkeypatch,
    tmp_path,
):
    """A raw parent that canonicalizes shorter must never mint a fast-path offset."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_canonicalized"
    child_sid = "continuation_child_canonicalized"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(999)
    ]
    parent_messages.insert(470, dict(parent_messages[470]))
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 1000.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 800.0
    parent.save(touch_updated_at=False)

    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary={
            key: value
            for key, value in _disjoint_parent_boundary(parent, child_messages).items()
            if key != "canonical_parent_proof"
        },
        created_at=1000.0,
        updated_at=1600.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == 1499
    assert first_payload["_messages_offset"] == 1469
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == 1499
    assert second_payload["_messages_offset"] == 1439
    first_contents = {msg["content"] for msg in first_payload["messages"]}
    second_contents = {msg["content"] for msg in second_payload["messages"]}
    assert not first_contents.intersection(second_contents)
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


def test_msg_limit_truncated_parent_metadata_falls_back_to_full_lineage(
    monkeypatch,
    tmp_path,
):
    """A truncated metadata-only parent cannot supply canonical display coordinates."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_truncated"
    child_sid = "continuation_child_truncated_parent"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.truncation_watermark = 50.0
    parent.truncation_boundary = 50.0
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    payload = first.response_json["session"]
    assert payload["message_count"] == 551
    assert payload["_messages_offset"] == 521
    assert [msg["content"] for msg in payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]


@pytest.mark.parametrize(
    ("child_todo_state", "expected_todo_ids"),
    [
        (None, ["parent-todo"]),
        pytest.param(
            "large-parent",
            [f"parent-todo-{idx}" for idx in range(20)],
            id="large-parent-todo-over-64KiB",
        ),
        pytest.param(
            "max-parent",
            [f"parent-todo-{idx}" for idx in range(256)],
            id="largest-valid-parent-todo-prefix",
        ),
        pytest.param("null-parent", None, id="explicit-null-parent-todo"),
        ("task", ["child-todo"]),
        ("empty", []),
    ],
)
def test_msg_limit_compression_child_fast_path_preserves_parent_todo_state_without_lineage(
    monkeypatch,
    tmp_path,
    child_todo_state,
    expected_todo_ids,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_todo"
    child_sid = "continuation_child_todo"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    parent_todos = [
        {"id": "parent-todo", "content": "survive compression", "status": "pending"}
    ]
    if child_todo_state == "large-parent":
        parent_todos = [
            {"id": f"parent-todo-{idx}", "content": "x" * 4000, "status": "pending"}
            for idx in range(20)
        ]
    elif child_todo_state == "max-parent":
        # Worst-case JSON expansion accepted by the todo tool: every control
        # character becomes a six-byte ``\\u0000`` escape in the sidecar.
        parent_todos = [
            {
                "id": f"parent-todo-{idx}",
                "content": "\x00" * 4000,
                "status": "pending",
            }
            for idx in range(256)
        ]
    if child_todo_state != "null-parent":
        parent_messages[100] = {
            "role": "tool",
            "content": json.dumps({"todos": parent_todos}),
            "timestamp": 100.0,
        }
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    if child_todo_state not in (None, "large-parent", "max-parent", "null-parent"):
        child_todos = []
        if child_todo_state == "task":
            child_todos = [
                {"id": "child-todo", "content": "new continuation state", "status": "in_progress"}
            ]
        child_messages[100] = {
            "role": "tool",
            "content": json.dumps({"todos": child_todos}),
            "timestamp": 400.0,
        }

    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    if child_todo_state == "max-parent":
        raw_parent = parent.path.read_bytes()
        messages_offset = raw_parent.find(b'"messages"')
        assert 1024 * 1024 < messages_offset < models._TODO_STATE_METADATA_PREFIX_MAX_BYTES
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_session_load = models.Session.load.__func__
    captured = {"lineage_loads": 0, "parent_full_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_session_load(cls, sid):
        if sid == parent_sid:
            captured["parent_full_loads"] += 1
        return real_session_load(cls, sid)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)
    monkeypatch.setattr(models.Session, "load", classmethod(wrapped_session_load))

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] == 0
    assert captured["parent_full_loads"] == 0
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages)
    assert payload["_messages_offset"] == len(parent_messages) + 470
    if expected_todo_ids is None:
        assert payload.get("todo_state") is None
    else:
        assert [todo["id"] for todo in payload["todo_state"]["todos"]] == expected_todo_ids


def test_msg_limit_compression_child_legacy_parent_todo_falls_back_to_lineage(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "legacy_parent_compression_snapshot_todo"
    child_sid = "legacy_continuation_child_todo"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    parent_messages[100] = {
        "role": "tool",
        "content": json.dumps({
            "todos": [
                {"id": "legacy-parent-todo", "content": "preserve legacy state", "status": "pending"}
            ]
        }),
        "timestamp": 100.0,
    }
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]

    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    legacy_payload = json.loads(parent.path.read_text(encoding="utf-8"))
    legacy_payload.pop("todo_state", None)
    parent.path.write_text(json.dumps(legacy_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] >= 1
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages)
    assert payload["todo_state"]["todos"][0]["id"] == "legacy-parent-todo"


@pytest.mark.parametrize(
    "malformed_todo_state",
    [
        pytest.param({"summary": {"total": 1}}, id="missing-todos"),
        pytest.param({"todos": "not-a-list"}, id="non-list-todos"),
        pytest.param(["not-a-snapshot"], id="non-dict-snapshot"),
    ],
)
def test_msg_limit_compression_child_malformed_parent_todo_metadata_falls_back_to_lineage(
    monkeypatch,
    tmp_path,
    malformed_todo_state,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "malformed_parent_compression_snapshot_todo"
    child_sid = "malformed_continuation_child_todo"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    parent_messages[100] = {
        "role": "tool",
        "content": json.dumps({
            "todos": [
                {"id": "parent-todo", "content": "recover from transcript", "status": "pending"}
            ]
        }),
        "timestamp": 100.0,
    }
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]

    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    parent_payload = json.loads(parent.path.read_text(encoding="utf-8"))
    parent_payload["todo_state"] = malformed_todo_state
    parent.path.write_text(json.dumps(parent_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    handler = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["lineage_loads"] >= 1
    payload = handler.response_json["session"]
    assert payload["message_count"] == len(parent_messages) + len(child_messages)
    assert payload["todo_state"]["todos"][0]["id"] == "parent-todo"


def test_msg_limit_single_hop_fast_path_falls_back_for_state_db_only_prefix_row(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_state_prefix"
    child_sid = "continuation_child_state_prefix"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    state_only_prefix = {"role": "user", "content": "state.db only bridge", "timestamp": 250.0}
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, [state_only_prefix] + child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    expected_count = len(parent_messages) + 1 + len(child_messages)
    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == expected_count
    assert first_payload["_messages_offset"] == len(parent_messages) + 1 + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == expected_count
    assert second_payload["_messages_offset"] == len(parent_messages) + 1 + 440
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


def test_msg_limit_single_hop_fast_path_revalidates_late_state_db_prefix_row(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_late_state_prefix"
    child_sid = "continuation_child_late_state_prefix"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    state_only_prefix = {"role": "user", "content": "late state.db bridge", "timestamp": 250.0}
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    since_timestamp, selected_sidecar, base_offset = (
        routes._state_db_since_timestamp_for_limited_display(
            child,
            msg_limit=30,
        )
    )
    assert since_timestamp is None
    assert selected_sidecar == child_messages
    assert base_offset == len(parent_messages)
    assert captured["lineage_loads"] == 0

    real_snapshot_reader = routes.get_state_db_regeneration_tail_snapshot
    injected = {"done": False}

    def wrapped_snapshot_reader(sid, *args, **kwargs):
        if sid == child_sid and not injected["done"]:
            _append_state_db_rows(tmp_path / "state.db", child_sid, [state_only_prefix])
            injected["done"] = True
        return real_snapshot_reader(sid, *args, **kwargs)

    monkeypatch.setattr(
        routes,
        "get_state_db_regeneration_tail_snapshot",
        wrapped_snapshot_reader,
    )

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    expected_count = len(parent_messages) + 1 + len(child_messages)
    assert first.status == 200
    assert injected["done"] is True
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == expected_count
    assert first_payload["_messages_offset"] == len(parent_messages) + 1 + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == expected_count
    assert second_payload["_messages_offset"] == len(parent_messages) + 1 + 440
    first_contents = {msg["content"] for msg in first_payload["messages"]}
    second_contents = {msg["content"] for msg in second_payload["messages"]}
    assert not first_contents.intersection(second_contents)
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]



def test_msg_limit_single_hop_fast_path_falls_back_for_equal_timestamp_state_db_prefix(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_equal_state_prefix"
    child_sid = "continuation_child_equal_state_prefix"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "assistant", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    state_equal_prefix = {"role": "user", "content": "state.db equal bridge", "timestamp": 300.0}
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, [state_equal_prefix] + child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    expected_count = len(parent_messages) + 1 + len(child_messages)
    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == expected_count
    assert first_payload["_messages_offset"] == len(parent_messages) + 1 + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == expected_count
    assert second_payload["_messages_offset"] == len(parent_messages) + 1 + 440
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


@pytest.mark.parametrize(
    "insert_during_state_read",
    [
        pytest.param(False, id="present-before-validation"),
        pytest.param(True, id="inserted-after-validation"),
    ],
)
def test_msg_limit_single_hop_fast_path_falls_back_for_null_timestamp_parent_replay(
    monkeypatch,
    tmp_path,
    insert_during_state_read,
):
    """A NULL-timestamp parent replay cannot be proven safe against a child-only merge."""
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_null_state_replay"
    child_sid = "continuation_child_null_state_replay"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    null_parent_replay = {
        "role": "user",
        "content": "parent 50",
        "timestamp": None,
    }
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    parent.updated_at = 200.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(
        tmp_path / "state.db",
        child_sid,
        child_messages + ([] if insert_during_state_read else [null_parent_replay]),
    )

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    real_snapshot_reader = routes.get_state_db_regeneration_tail_snapshot
    captured = {"lineage_loads": 0}
    inserted = False

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    def wrapped_snapshot_reader(*args, **kwargs):
        nonlocal inserted
        if insert_during_state_read and not inserted:
            inserted = True
            _append_state_db_rows(
                tmp_path / "state.db",
                child_sid,
                [null_parent_replay],
            )
        return real_snapshot_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)
    monkeypatch.setattr(
        routes,
        "get_state_db_regeneration_tail_snapshot",
        wrapped_snapshot_reader,
    )

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == len(parent_messages) + len(child_messages)
    assert first_payload["_messages_offset"] == len(parent_messages) + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]
    assert captured["lineage_loads"] >= 1

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == len(parent_messages) + len(child_messages)
    assert second_payload["_messages_offset"] == len(parent_messages) + 440
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


def test_msg_limit_mutable_parent_timestamp_boundary_falls_back_to_lineage(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    parent_sid = "parent_compression_snapshot_touched"
    child_sid = "continuation_child_touched_parent"
    parent_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ]
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    parent = _install_test_session(monkeypatch, tmp_path, parent_sid, parent_messages)
    parent.pre_compression_snapshot = True
    # A metadata/edit touch after child creation must not make the continuation
    # child look cumulative just because first_ts < parent.updated_at.
    parent.updated_at = 1000.0
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary={
            "parent_session_id": parent_sid,
            "message_count": len(parent_messages),
            "parent_updated_at": 200.0,
            "child_message_count": len(child_messages),
            "child_messages_digest": models._compression_child_messages_digest(child_messages),
        },
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == len(parent_messages) + len(child_messages)
    assert first_payload["_messages_offset"] == len(parent_messages) + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]


def test_msg_limit_multi_hop_cumulative_parent_falls_back_to_full_lineage_pagination(
    monkeypatch,
    tmp_path,
):
    import api.models as models
    import api.routes as routes

    root_sid = "root_compression_snapshot_cursor"
    parent_sid = "cumulative_parent_snapshot_cursor"
    child_sid = "multi_hop_continuation_child_cursor"
    root_messages = [
        {"role": "user", "content": f"root {idx}", "timestamp": float(idx)}
        for idx in range(100)
    ]
    parent_extra = [
        {"role": "user", "content": f"parent {idx}", "timestamp": 100.0 + idx}
        for idx in range(100)
    ]
    parent_messages = root_messages + parent_extra
    child_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    root = _install_test_session(monkeypatch, tmp_path, root_sid, root_messages)
    root.pre_compression_snapshot = True
    root.updated_at = 100.0
    root.save(touch_updated_at=False)
    parent = models.Session(
        session_id=parent_sid,
        title="Parent snapshot",
        workspace=str(tmp_path),
        model="test-model",
        messages=parent_messages,
        parent_session_id=root_sid,
        created_at=100.0,
        updated_at=250.0,
    )
    parent.pre_compression_snapshot = True
    parent.save(touch_updated_at=False)
    child = models.Session(
        session_id=child_sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=child_messages,
        parent_session_id=parent_sid,
        compression_disjoint_parent_boundary=_disjoint_parent_boundary(parent, child_messages),
        created_at=300.0,
        updated_at=900.0,
    )
    child.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", child_sid, child_messages)

    real_lineage_loader = routes._webui_sidecar_lineage_messages_for_display
    captured = {"lineage_loads": 0}

    def wrapped_lineage_loader(*args, **kwargs):
        captured["lineage_loads"] += 1
        return real_lineage_loader(*args, **kwargs)

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", wrapped_lineage_loader)

    first = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(first, urlparse(first.path))

    expected_count = len(parent_messages) + len(child_messages)
    assert first.status == 200
    assert captured["lineage_loads"] >= 1
    first_payload = first.response_json["session"]
    assert first_payload["message_count"] == expected_count
    assert first_payload["_messages_offset"] == len(parent_messages) + 470
    assert [msg["content"] for msg in first_payload["messages"]] == [
        f"child {idx}" for idx in range(470, 500)
    ]

    second = _GetHandler(
        f"/api/session?session_id={child_sid}&messages=1&resolve_model=0"
        f"&msg_limit=30&msg_before={first_payload['_messages_offset']}"
    )
    routes.handle_get(second, urlparse(second.path))

    assert second.status == 200
    second_payload = second.response_json["session"]
    assert second_payload["message_count"] == expected_count
    assert second_payload["_messages_offset"] == len(parent_messages) + 440
    assert [msg["content"] for msg in second_payload["messages"]] == [
        f"child {idx}" for idx in range(440, 470)
    ]


def test_msg_limit_unavailable_parent_metadata_count_falls_back_to_lineage(monkeypatch):
    import api.routes as routes

    class MetadataOnlyParent:
        pre_compression_snapshot = True
        session_source = None
        parent_session_id = None
        _metadata_message_count = None
        _loaded_metadata_only = True
        updated_at = 200.0

        def compact(self):
            return {"message_count": 0}

    direct_sidecar_messages = [
        {"role": "user", "content": f"child {idx}", "timestamp": 300.0 + idx}
        for idx in range(500)
    ]
    lineage_messages = [
        {"role": "user", "content": f"parent {idx}", "timestamp": float(idx)}
        for idx in range(120)
    ] + direct_sidecar_messages
    session = type(
        "Session",
        (),
        {
            "session_id": "metadata_count_unavailable_child",
            "messages": direct_sidecar_messages,
            "parent_session_id": "metadata_count_unavailable_parent",
            "truncation_watermark": None,
            "truncation_boundary": None,
            "profile": None,
        },
    )()
    captured = {"lineage_loaded": False}

    monkeypatch.setattr(
        routes.Session,
        "load_metadata_only",
        staticmethod(lambda _sid, **_kwargs: MetadataOnlyParent()),
    )

    def lineage_loader(_session):
        captured["lineage_loaded"] = True
        return lineage_messages

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", lineage_loader)
    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_keys_before_timestamp",
        lambda *_args, **_kwargs: None,
    )

    since_timestamp, selected_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        msg_limit=30,
    )

    assert since_timestamp is None
    assert base_offset == 0
    assert captured["lineage_loaded"] is True
    assert selected_sidecar == lineage_messages


def test_msg_limit_hidden_heavy_compression_child_stitches_lineage_when_visible_tail_short(
    monkeypatch,
):
    import api.routes as routes

    hidden_tool_rows = [
        {"role": "tool", "content": f"hidden tool {idx}", "timestamp": float(idx)}
        for idx in range(310)
    ]
    direct_visible_rows = [
        {"role": "assistant", "content": f"child visible {idx}", "timestamp": 400.0 + idx}
        for idx in range(10)
    ]
    parent_visible_rows = [
        {"role": "user", "content": f"parent visible {idx}", "timestamp": 100.0 + idx}
        for idx in range(30)
    ]
    direct_sidecar_messages = hidden_tool_rows + direct_visible_rows
    lineage_messages = parent_visible_rows + direct_sidecar_messages
    session = type(
        "Session",
        (),
        {
            "session_id": "hidden_heavy_child",
            "messages": direct_sidecar_messages,
            "parent_session_id": "parent_compression_snapshot",
            "truncation_watermark": None,
            "truncation_boundary": None,
            "profile": None,
        },
    )()
    captured = {"lineage_loaded": False}

    def lineage_loader(_session):
        captured["lineage_loaded"] = True
        return lineage_messages

    monkeypatch.setattr(routes, "_webui_sidecar_lineage_messages_for_display", lineage_loader)
    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_keys_before_timestamp",
        lambda *_args, **_kwargs: None,
    )

    since_timestamp, selected_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        msg_limit=30,
    )

    assert since_timestamp is None
    assert base_offset == 0
    assert captured["lineage_loaded"] is True
    assert selected_sidecar == lineage_messages


def test_msg_limit_session_load_falls_back_with_null_state_db_timestamp(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_null"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        sidecar_messages
        + [
            {
                "role": "assistant",
                "content": "state null timestamp only",
                "timestamp": None,
            },
        ],
    )

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        messages = real_reader(*args, **kwargs)
        captured["row_count"] = len(messages)
        return messages

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    assert captured["row_count"] == 501
    session_payload = handler.response_json["session"]
    assert session_payload["messages"] == expected_window
    assert session_payload["message_count"] == len(full_all_messages)
    assert session_payload["_messages_offset"] == expected_offset


def test_limited_state_db_prefix_missing_db_skips_visible_key_normalization(monkeypatch, tmp_path):
    import api.models as models
    import api.routes as routes

    sid = "webui_reconcile_prefix_missing_db"
    sidecar_messages = _large_timestamped_sidecar_messages(10_000)
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    visible_key_calls = 0
    real_visible_key = routes._session_message_visible_key

    def counted_visible_key(message):
        nonlocal visible_key_calls
        visible_key_calls += 1
        return real_visible_key(message)

    monkeypatch.setattr(routes, "_session_message_visible_key", counted_visible_key)
    monkeypatch.setattr(models, "_session_message_visible_key", counted_visible_key)

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor is None
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0
    assert visible_key_calls == 0


def test_limited_state_db_prefix_count_mismatch_skips_visible_key_normalization(monkeypatch, tmp_path):
    import api.models as models
    import api.routes as routes

    sid = "webui_reconcile_prefix_count_mismatch"
    sidecar_messages = _large_timestamped_sidecar_messages()
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages[:10])
    visible_key_calls = 0
    real_visible_key = routes._session_message_visible_key

    def counted_visible_key(message):
        nonlocal visible_key_calls
        visible_key_calls += 1
        return real_visible_key(message)

    monkeypatch.setattr(routes, "_session_message_visible_key", counted_visible_key)
    monkeypatch.setattr(models, "_session_message_visible_key", counted_visible_key)

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor is None
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0
    assert visible_key_calls == 0


def test_limited_state_db_prefix_exact_match_runs_key_comparison(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_prefix_exact"
    sidecar_messages = _large_timestamped_sidecar_messages()
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages)
    summary_calls = []
    key_calls = []
    visible_key_calls = 0
    real_summary_reader = routes.get_state_db_session_message_prefix_summary
    real_key_reader = routes.get_state_db_session_message_keys_before_timestamp
    real_visible_key = routes._session_message_visible_key

    def prefix_summary(*args, **kwargs):
        summary_calls.append((args, kwargs))
        return real_summary_reader(*args, **kwargs)

    def counted_key_reader(*args, **kwargs):
        key_calls.append((args, kwargs))
        return real_key_reader(*args, **kwargs)

    def counted_visible_key(message):
        nonlocal visible_key_calls
        visible_key_calls += 1
        return real_visible_key(message)

    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_prefix_summary",
        prefix_summary,
        raising=False,
    )
    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_keys_before_timestamp",
        counted_key_reader,
    )
    monkeypatch.setattr(routes, "_session_message_visible_key", counted_visible_key)

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor == 200.0
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0
    assert len(summary_calls) == 1
    assert len(key_calls) == 1
    assert visible_key_calls == 200


def test_limited_state_db_prefix_equal_count_different_content_falls_back(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_prefix_content_mismatch"
    sidecar_messages = _large_timestamped_sidecar_messages()
    state_messages = [dict(message) for message in sidecar_messages]
    state_messages[100]["content"] = "edited state content"
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, state_messages)
    summary_calls = []
    key_calls = []
    real_summary_reader = routes.get_state_db_session_message_prefix_summary
    real_key_reader = routes.get_state_db_session_message_keys_before_timestamp

    def prefix_summary(*args, **kwargs):
        summary_calls.append((args, kwargs))
        return real_summary_reader(*args, **kwargs)

    def counted_key_reader(*args, **kwargs):
        key_calls.append((args, kwargs))
        return real_key_reader(*args, **kwargs)

    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_prefix_summary",
        prefix_summary,
        raising=False,
    )
    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_keys_before_timestamp",
        counted_key_reader,
    )

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor is None
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0
    assert len(summary_calls) == 1
    assert len(key_calls) == 1


def test_limited_state_db_prefix_equal_empty_assistant_different_tool_calls_falls_back(
    monkeypatch,
    tmp_path,
):
    import api.routes as routes

    sid = "webui_reconcile_prefix_tool_calls_mismatch"
    sidecar_messages = _large_timestamped_sidecar_messages()
    sidecar_messages[100] = {
        "role": "assistant",
        "content": "",
        "timestamp": 100.0,
        "tool_calls": [{"id": "sidecar-call", "function": {"name": "terminal"}}],
    }
    state_messages = [dict(message) for message in sidecar_messages]
    state_messages[100] = {
        "role": "assistant",
        "content": "",
        "timestamp": 100.0,
        "tool_calls": json.dumps([{"id": "state-call", "function": {"name": "terminal"}}]),
    }
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, state_messages)
    summary_calls = []
    key_calls = []
    real_summary_reader = routes.get_state_db_session_message_prefix_summary
    real_key_reader = routes.get_state_db_session_message_keys_before_timestamp

    def prefix_summary(*args, **kwargs):
        summary_calls.append((args, kwargs))
        return real_summary_reader(*args, **kwargs)

    def counted_key_reader(*args, **kwargs):
        key_calls.append((args, kwargs))
        return real_key_reader(*args, **kwargs)

    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_prefix_summary",
        prefix_summary,
        raising=False,
    )
    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_keys_before_timestamp",
        counted_key_reader,
    )

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor is None
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0
    assert len(summary_calls) == 1
    assert len(key_calls) == 1


def test_limited_state_db_prefix_missing_sidecar_timestamp_preserves_full_fallback(
    monkeypatch,
    tmp_path,
):
    import api.routes as routes

    sid = "webui_reconcile_prefix_missing_sidecar_timestamp"
    sidecar_messages = _large_timestamped_sidecar_messages()
    sidecar_messages[100]["timestamp"] = None
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)

    def unexpected_prefix_summary(*args, **kwargs):
        raise AssertionError("missing sidecar timestamps must fall back before state.db preflight")

    monkeypatch.setattr(
        routes,
        "get_state_db_session_message_prefix_summary",
        unexpected_prefix_summary,
        raising=False,
    )

    floor, returned_sidecar, base_offset = routes._state_db_since_timestamp_for_limited_display(
        session,
        30,
    )

    assert floor is None
    assert returned_sidecar == sidecar_messages
    assert base_offset == 0


def test_msg_limit_session_load_bails_when_older_state_db_row_changes_offsets(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_offset_bail"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        sidecar_messages
        + [
            {
                "role": "assistant",
                "content": "state older than floor only",
                "timestamp": 199.5,
            },
        ],
    )

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    session_payload = handler.response_json["session"]
    assert session_payload["messages"] == expected_window
    assert session_payload["message_count"] == len(full_all_messages)
    assert session_payload["_messages_offset"] == expected_offset


def test_msg_limit_session_load_bails_when_older_state_db_user_changes_offsets(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_user_offset_bail"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        sidecar_messages
        + [
            {
                "role": "user",
                "content": "state older user than floor only",
                "timestamp": 199.5,
            },
        ],
    )

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    session_payload = handler.response_json["session"]
    assert session_payload["messages"] == expected_window
    assert session_payload["message_count"] == len(full_all_messages)
    assert session_payload["_messages_offset"] == expected_offset


def test_msg_limit_session_load_bails_when_prefloor_key_counts_mask_offset_change(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_count_mask_bail"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    state_messages = [
        msg for msg in sidecar_messages if msg["content"] != "sidecar 100"
    ]
    state_messages.append(
        {
            "role": "user",
            "content": "state masked older user than floor only",
            "timestamp": 199.5,
        }
    )
    state_messages.sort(key=lambda msg: msg["timestamp"])
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, state_messages)

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    session_payload = handler.response_json["session"]
    assert session_payload["messages"] == expected_window
    assert session_payload["message_count"] == len(full_all_messages)
    assert session_payload["_messages_offset"] == expected_offset
    assert len(full_all_messages) == len(sidecar_messages) + 1


def test_msg_limit_session_load_bails_when_prefloor_tool_calls_mask_offset_change(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_tool_calls_bail"
    sidecar_tool_calls = [{"id": "call_sidecar", "function": {"name": "terminal", "arguments": "{}"}}]
    state_tool_calls = [{"id": "call_state", "function": {"name": "terminal", "arguments": "{}"}}]
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    sidecar_messages[100] = {
        "role": "assistant",
        "content": "",
        "timestamp": 100.0,
        "tool_calls": sidecar_tool_calls,
    }
    state_messages = [
        dict(msg, tool_calls=json.dumps(msg["tool_calls"]))
        if msg.get("tool_calls")
        else dict(msg)
        for msg in sidecar_messages
    ]
    state_messages[100] = {
        "role": "assistant",
        "content": "",
        "timestamp": 100.0,
        "tool_calls": json.dumps(state_tool_calls),
    }
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, state_messages)

    real_reader = routes.get_state_db_session_messages
    full_state_messages = real_reader(sid)
    full_all_messages = routes._limited_webui_messages_for_display(
        session,
        full_state_messages,
    )
    expected_window, expected_offset = routes._message_window_for_display(
        full_all_messages,
        msg_limit=30,
    )
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    session_payload = handler.response_json["session"]
    assert session_payload["messages"] == expected_window
    assert session_payload["message_count"] == len(full_all_messages)
    assert session_payload["_messages_offset"] == expected_offset
    assert len(full_all_messages) == len(sidecar_messages) + 1


def test_msg_limit_session_load_bails_when_truncation_boundary_is_set(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_limited_tail_boundary"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    session = _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    session.truncation_boundary = 250.0
    session.save(touch_updated_at=False)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages)

    real_reader = routes.get_state_db_session_messages
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None


def test_msg_before_session_load_keeps_full_state_db_reader(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_msg_before"
    sidecar_messages = [
        {"role": "user", "content": f"sidecar {idx}", "timestamp": float(idx)}
        for idx in range(500)
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(tmp_path / "state.db", sid, sidecar_messages)

    real_reader = routes.get_state_db_session_messages
    captured = {}

    def wrapped_reader(*args, **kwargs):
        captured["since_timestamp"] = kwargs.get("since_timestamp")
        return real_reader(*args, **kwargs)

    monkeypatch.setattr(routes, "get_state_db_session_messages", wrapped_reader)

    handler = _GetHandler(
        f"/api/session?session_id={sid}&messages=1&resolve_model=0&msg_before=400&msg_limit=30"
    )
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    assert captured["since_timestamp"] is None
    messages = handler.response_json["session"]["messages"]
    assert messages[0]["content"] == "sidecar 370"
    assert messages[-1]["content"] == "sidecar 399"


def test_metadata_poll_uses_sidecar_message_count_for_external_updates(monkeypatch, tmp_path):
    """Active-session external refresh relies on metadata-only counts.

    When no session index exists, metadata-only loads may fall back to
    _metadata_message_count=None. The refresh poll must still report the real
    sidecar message count; otherwise an external session JSON update can be
    invisible until a full reload.
    """
    import api.routes as routes

    sid = "webui_reconcile_metadata_sidecar"
    sidecar_messages = [
        {"role": "user", "content": "before external update", "timestamp": 1000.0},
        {"role": "assistant", "content": "externally appended", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["message_count"] == 2
    assert session["last_message_at"] == 1001.0


def test_deferred_session_model_resolution_uses_profile_provider(monkeypatch, tmp_path):
    """Deferred GET /api/session resolution must repair against profile config."""
    import api.profiles as profiles
    import api.routes as routes

    sid = "webui_profile_resolve_model_001"
    session = _install_test_session(monkeypatch, tmp_path, sid, [])
    session.model = "openai/gpt-5.4-mini"
    session.model_provider = None
    session.profile = "anthropic"
    session.save(touch_updated_at=False)

    profile_home = tmp_path / "profiles" / "anthropic"
    profile_home.mkdir(parents=True)
    (profile_home / "config.yaml").write_text(
        "model:\n"
        "  provider: anthropic\n"
        "  default: claude-sonnet-4.6\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        profiles,
        "get_hermes_home_for_profile",
        lambda name: profile_home,
        raising=False,
    )
    monkeypatch.setattr(
        routes,
        "get_available_models",
        lambda: {
            "active_provider": "openai-codex",
            "default_model": "gpt-5.5",
            "groups": [],
        },
    )
    monkeypatch.setattr(
        routes,
        "_resolve_context_length_for_session_model",
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "anthropic")

    session_path = tmp_path / "sessions" / f"{sid}.json"
    before = session_path.read_text(encoding="utf-8")

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=1")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    payload = handler.response_json["session"]
    assert payload["model"] == "claude-sonnet-4.6"
    assert payload["model_provider"] == "anthropic"
    assert session_path.read_text(encoding="utf-8") == before


def test_metadata_poll_prefers_sidecar_count_when_index_is_stale(monkeypatch, tmp_path):
    """A stale sidebar index must not hide externally appended sidecar turns."""
    import api.config as config
    import api.routes as routes

    sid = "webui_reconcile_metadata_stale_index"
    sidecar_messages = [
        {"role": "user", "content": "before stale index", "timestamp": 1000.0},
        {"role": "assistant", "content": "new sidecar turn", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    config.SESSION_INDEX_FILE.write_text(
        json.dumps([{"session_id": sid, "message_count": 1}]),
        encoding="utf-8",
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["message_count"] == 2
    assert session["last_message_at"] == 1001.0


def test_state_db_reconciliation_preserves_sidecar_only_messages(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_sidecar_only"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "sidecar-only draft", "timestamp": 999.0},
            {"role": "user", "content": "old user", "timestamp": 1000.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "external assistant", "timestamp": 1001.0},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == [
        "sidecar-only draft",
        "old user",
        "external assistant",
    ]


def test_state_db_reconciliation_does_not_collapse_repeated_content_with_different_timestamps(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_repeated"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [{"role": "assistant", "content": "same", "timestamp": 1000.0}],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "assistant", "content": "same", "timestamp": 1000.0},
            {"role": "assistant", "content": "same", "timestamp": 1001.0},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == ["same", "same"]
    assert [m["timestamp"] for m in messages] == [1000.0, 1001.0]


def test_state_db_reconciliation_preserves_sidecar_order_when_timestamps_collide(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_same_timestamp_order"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "z user happened first", "timestamp": 1000},
            {"role": "assistant", "content": "a assistant happened second", "timestamp": 1000},
            {"role": "tool", "content": "m tool happened third", "timestamp": 1000, "tool_call_id": "call_1"},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "z user happened first", "timestamp": 1000.0},
            {"role": "assistant", "content": "a assistant happened second", "timestamp": 1000.0},
            {"role": "tool", "content": "m tool happened third", "timestamp": 1000.0, "tool_call_id": "call_1"},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == [
        "z user happened first",
        "a assistant happened second",
        "m tool happened third",
    ]
    assert handler.response_json["session"]["message_count"] == 3


def test_state_db_reconciliation_dedupes_numeric_equivalent_timestamps(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_numeric_timestamp"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [{"role": "assistant", "content": "same timestamp", "timestamp": 1000}],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [{"role": "assistant", "content": "same timestamp", "timestamp": 1000.0}],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == ["same timestamp"]
    assert handler.response_json["session"]["message_count"] == 1


def test_state_db_reconciliation_dedupes_same_second_state_rows(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_fractional_state_timestamp"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "hi", "timestamp": 1779300509},
            {"role": "assistant", "content": "Hi there", "timestamp": 1779300509},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "hi", "timestamp": 1779300509.52663},
            {"role": "assistant", "content": "Hi there", "timestamp": 1779300509.52718},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    session = handler.response_json["session"]
    assert [m["role"] for m in session["messages"]] == ["user", "assistant"]
    assert [m["content"] for m in session["messages"]] == ["hi", "Hi there"]
    assert session["message_count"] == 2


def test_state_db_reconciliation_preserves_same_second_state_repeats(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_fractional_state_repeats"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [{"role": "user", "content": "start", "timestamp": 1779300508}],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "assistant", "content": "Still working", "timestamp": 1779300509.12663},
            {"role": "assistant", "content": "Still working", "timestamp": 1779300509.82718},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    session = handler.response_json["session"]
    assert [m["content"] for m in session["messages"]] == [
        "start",
        "Still working",
        "Still working",
    ]
    assert session["message_count"] == 3


def test_state_db_reconciliation_preserves_repeated_sidecar_rows(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_repeated_sidecar"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "assistant", "content": "", "timestamp": 1000},
            {"role": "assistant", "content": "", "timestamp": 1000},
            {"role": "assistant", "content": "done", "timestamp": 1001},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [{"role": "assistant", "content": "", "timestamp": 1000.0}],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert [m["content"] for m in messages] == ["", "", "done"]
    assert handler.response_json["session"]["message_count"] == 3


def test_cancelled_partial_sidecar_owns_display_over_state_db_replay(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_cancel_partial_display_owner"
    partial_text = (
        "I am reading the RFC and current implementation.\n\n"
        "Baseline confirmed: the assistant turn must preserve visible process rows."
    )
    replay_fragment = "Baseline confirmed: the assistant turn must preserve visible process rows."
    sidecar_messages = [
        {"role": "user", "content": "review the current anchor slice", "timestamp": 1000.0},
        {
            "role": "assistant",
            "content": partial_text,
            "timestamp": 1001.0,
            "_partial": True,
            "_partial_tool_calls": [
                {"tid": "call_1", "name": "terminal", "done": True, "snippet": "pytest output"}
            ],
        },
        {
            "role": "assistant",
            "content": "**Task cancelled:** Task cancelled.",
            "timestamp": 1002.0,
            "_error": True,
            "provider_details_label": "Cancellation details",
        },
    ]
    _install_test_session(monkeypatch, tmp_path, sid, sidecar_messages)
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "review the current anchor slice", "timestamp": 1000.0},
            {
                "role": "assistant",
                "content": partial_text,
                "timestamp": 1001.1,
                "tool_calls": json.dumps([{"id": "call_1", "function": {"name": "terminal"}}]),
            },
            {"role": "tool", "content": "pytest output", "timestamp": 1001.2, "tool_call_id": "call_1"},
            {
                "role": "assistant",
                "content": replay_fragment,
                "timestamp": 1001.3,
                "tool_calls": json.dumps([{"id": "call_2", "function": {"name": "terminal"}}]),
            },
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    messages = session["messages"]
    assert [m["content"] for m in messages] == [m["content"] for m in sidecar_messages]
    assert session["message_count"] == 3
    assert sum(1 for m in messages if replay_fragment in (m.get("content") or "")) == 1


def test_metadata_fast_path_reports_reconciled_state_db_count(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_metadata"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
            {"role": "user", "content": "external metadata user", "timestamp": 1002.0},
            {"role": "assistant", "content": "external metadata assistant", "timestamp": 1003.0},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["messages"] == []
    assert session["message_count"] == 4
    assert session["last_message_at"] == 1003.0


def test_metadata_fast_path_excludes_state_db_rows_filtered_by_reconciliation(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_metadata_filtered"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
            # This stale state.db-only row is older than the newest sidecar
            # timestamp and lacks an explicit message id, so the full
            # append-only merge filters it out. The metadata path must report
            # the same count/last timestamp or sidebar refresh polling loops.
            {"role": "tool", "content": "stale state row", "timestamp": 1000.5},
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["messages"] == []
    assert session["message_count"] == 2
    assert session["last_message_at"] == 1001.0


def test_api_session_reload_drops_stale_cached_user_tail_after_saved_assistant(monkeypatch, tmp_path):
    import api.models as models
    import api.routes as routes

    sid = "webui_reconcile_cached_user_tail"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "please audit phase c", "timestamp": 1000.0},
            {"role": "assistant", "content": "final audit complete", "timestamp": 1001.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "please audit phase c", "timestamp": 1000.0},
            {"role": "assistant", "content": "final audit complete", "timestamp": 1001.0},
        ],
    )

    cached = models.Session.load(sid)
    cached.messages.append(
        {
            "role": "user",
            "content": "please audit phase c",
            "timestamp": 1002.0,
        }
    )
    cached.pending_user_message = None
    cached.active_stream_id = None
    models.SESSIONS[sid] = cached

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "final audit complete"
    assert handler.response_json["session"]["message_count"] == 2


def test_get_session_reloads_equal_count_cached_user_tail_after_saved_assistant(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_equal_count_user_tail"
    disk = _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "review anchor scene", "timestamp": 1000.0},
            {"role": "assistant", "content": "review complete", "timestamp": 1001.0},
        ],
    )
    disk.anchor_activity_scenes = {
        "assistant-final": {
            "version": "anchor_activity_scene_record_v1",
            "message_index": 1,
            "message_ref": "assistant-final",
            "stream_id": "stream-equal-count",
            "scene": {
                "version": "activity_scene_v1",
                "mode": "compact_worklog",
                "activity_rows": [{"row_id": "tool-1", "role": "tool"}],
                "final_answer": "review complete",
            },
            "updated_at": 1002.0,
        }
    }
    disk.save(touch_updated_at=False)

    cached = models.Session(
        session_id=sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=[
            {"role": "user", "content": "review anchor scene", "timestamp": 1000.0},
            {"role": "user", "content": "You've reached the maximum number of tool-calling iterations.", "timestamp": 1001.0},
        ],
        created_at=1000.0,
        updated_at=1001.0,
    )
    models.SESSIONS[sid] = cached

    loaded = models.get_session(sid)

    assert loaded.messages[-1]["role"] == "assistant"
    assert loaded.messages[-1]["content"] == "review complete"
    assert "assistant-final" in loaded.anchor_activity_scenes
    assert models.SESSIONS[sid] is loaded


def test_get_session_keeps_equal_count_newer_cached_user_tail(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_equal_count_newer_user_tail"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "old prompt", "timestamp": 1000.0},
            {"role": "assistant", "content": "old answer", "timestamp": 1001.0},
        ],
    )

    cached = models.Session(
        session_id=sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=[
            {"role": "user", "content": "old prompt", "timestamp": 1000.0},
            {"role": "user", "content": "new prompt before stream id", "timestamp": 1002.0},
        ],
        created_at=1000.0,
        updated_at=1002.0,
    )
    models.SESSIONS[sid] = cached

    loaded = models.get_session(sid)

    assert loaded is cached
    assert loaded.messages[-1]["role"] == "user"
    assert loaded.messages[-1]["content"] == "new prompt before stream id"
    assert models.SESSIONS[sid] is cached


def test_get_session_reloads_when_disk_adds_anchor_scene_without_new_messages(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_anchor_scene_delta"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "question", "timestamp": 1000.0},
            {"role": "assistant", "content": "final answer", "timestamp": 1001.0},
        ],
    )
    cached = models.Session.load(sid)
    assert cached is not None
    models.SESSIONS[sid] = cached

    disk = models.Session.load(sid)
    disk.anchor_activity_scenes = {
        "assistant-final": {
            "version": "anchor_activity_scene_record_v1",
            "message_index": 1,
            "message_ref": "assistant-final",
            "stream_id": "stream-scene-delta",
            "scene": {
                "version": "activity_scene_v1",
                "mode": "compact_worklog",
                "activity_rows": [{"row_id": "tool-1", "role": "tool"}],
                "final_answer": "final answer",
            },
            "updated_at": 1002.0,
        }
    }
    disk.save(touch_updated_at=False)

    loaded = models.get_session(sid)

    assert loaded.messages[-1]["role"] == "assistant"
    assert "assistant-final" in loaded.anchor_activity_scenes
    assert models.SESSIONS[sid] is loaded


def test_get_session_reloads_when_cached_session_lags_disk(monkeypatch, tmp_path):
    import api.models as models

    sid = "webui_reconcile_cache_lags_disk"
    old_messages = [
        {"role": "user", "content": "old user", "timestamp": 1000.0},
        {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
    ]
    _install_test_session(monkeypatch, tmp_path, sid, old_messages)

    cached = models.Session.load(sid)
    assert cached is not None
    cached.active_stream_id = "stream-cache-lags-disk"
    cached.pending_user_message = "next prompt"
    models.SESSIONS[sid] = cached

    newer = models.Session(
        session_id=sid,
        title="Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=old_messages + [
            {"role": "user", "content": "new user", "timestamp": 1002.0},
            {"role": "assistant", "content": "new final answer", "timestamp": 1003.0},
        ],
        created_at=1000.0,
        updated_at=1003.0,
        active_stream_id="stream-cache-lags-disk",
        pending_user_message="next prompt",
    )
    newer.save(touch_updated_at=False)

    loaded = models.get_session(sid)

    assert [m["content"] for m in loaded.messages] == [
        "old user",
        "old assistant",
        "new user",
        "new final answer",
    ]
    assert models.SESSIONS[sid] is loaded


def test_metadata_fast_path_uses_summary_without_full_merge_for_restamped_replays(monkeypatch, tmp_path):
    """Metadata-only /api/session must not full-read and merge transcripts.

    It still must not let a restamped replay row make sidebar polling think the
    transcript is newer than the loaded sidecar conversation.
    """
    import api.routes as routes

    sid = "webui_reconcile_metadata_replay"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1002.0},
        ],
    )
    monkeypatch.setattr(
        routes,
        "get_state_db_session_messages",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("metadata-only loads must not full-read state.db messages")
        ),
    )
    monkeypatch.setattr(
        routes,
        "merge_session_messages_append_only",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("metadata-only loads must not merge full transcripts")
        ),
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["messages"] == []
    assert session["message_count"] == 2
    assert session["last_message_at"] == 1001.0


def test_metadata_fast_path_uses_state_db_summary_for_external_growth(monkeypatch, tmp_path):
    """Metadata-only polling can detect real external growth without a full merge."""
    import api.routes as routes

    sid = "webui_reconcile_metadata_summary_growth"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
        ],
    )
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
            {"role": "user", "content": "external user", "timestamp": 1002.0},
            {"role": "assistant", "content": "external assistant", "timestamp": 1003.0},
        ],
    )
    monkeypatch.setattr(
        routes,
        "get_state_db_session_messages",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("metadata-only loads must not full-read state.db messages")
        ),
    )
    monkeypatch.setattr(
        routes,
        "merge_session_messages_append_only",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("metadata-only loads must not merge full transcripts")
        ),
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=0&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))

    assert handler.status == 200
    session = handler.response_json["session"]
    assert session["messages"] == []
    assert session["message_count"] == 4
    assert session["last_message_at"] == 1003.0


def test_state_db_reconciliation_preserves_tool_metadata(monkeypatch, tmp_path):
    import api.routes as routes

    sid = "webui_reconcile_tool_metadata"
    _install_test_session(
        monkeypatch,
        tmp_path,
        sid,
        [{"role": "user", "content": "old user", "timestamp": 1000.0}],
    )
    tool_calls = json.dumps([{"id": "call_1", "function": {"name": "terminal"}}])
    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {
                "role": "assistant",
                "content": "used a tool",
                "timestamp": 1001.0,
                "tool_calls": tool_calls,
                "tool_name": "terminal",
            },
        ],
    )

    handler = _GetHandler(f"/api/session?session_id={sid}&messages=1&resolve_model=0")
    routes.handle_get(handler, urlparse(handler.path))
    assert handler.status == 200
    messages = handler.response_json["session"]["messages"]
    assert messages[-1]["content"] == "used a tool"
    assert messages[-1]["tool_name"] == "terminal"
    assert messages[-1]["tool_calls"] == [{"id": "call_1", "function": {"name": "terminal"}}]
