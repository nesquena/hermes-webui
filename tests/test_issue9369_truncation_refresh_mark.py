"""#9369: a claimed CLI/TUI truncation must survive the chat-start refresh.

The refresh in ``_get_or_materialize_session(refresh_cli_messages=True)``
replaced a claimed copy with the full state.db transcript whenever the copy
was a prefix.  A copy shrunk by undo/edit/retry/truncate is still a prefix, so
the removed rows came back.  Skipping the refresh wholesale would instead drop
genuinely newer origin rows.  These tests pin both halves: the removed rows
stay removed AND the origin rows added after the truncation reach the copy.
"""

from __future__ import annotations

import sqlite3
from collections import OrderedDict

import pytest

pytestmark = pytest.mark.requires_agent_modules

ORIGINAL_ROWS = 28
KEEP = 26
NEW_ORIGIN_ROWS = 20
LATER_ORIGIN_ROWS = 10


def _row(i: int) -> dict:
    return {
        "role": "user" if i % 2 == 0 else "assistant",
        "content": f"row-{i:02d}",
        "timestamp": float(i + 1),
    }


def _state_db_cursor(path):
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            title TEXT,
            model TEXT,
            cwd TEXT,
            started_at REAL,
            ended_at REAL,
            end_reason TEXT,
            parent_session_id TEXT,
            message_count INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            timestamp REAL
        )
        """
    )
    return conn


def _make_state_db(path, sid: str, *, row_count: int) -> None:
    conn = _state_db_cursor(path)
    conn.execute(
        """
        INSERT INTO sessions (
            id, source, title, model, cwd, started_at, ended_at,
            end_reason, parent_session_id, message_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sid, "tui", "TUI session", "test-model", "/tmp", 1.0, None, None, None, row_count),
    )
    for i in range(row_count):
        row = _row(i)
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (sid, row["role"], row["content"], row["timestamp"]),
        )
    conn.commit()
    conn.close()


def _append_state_db_rows(path, sid: str, *, start: int, count: int) -> None:
    conn = sqlite3.connect(path)
    for i in range(start, start + count):
        row = _row(i)
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (sid, row["role"], row["content"], row["timestamp"]),
        )
    conn.commit()
    conn.close()


def _install_env(monkeypatch, tmp_path):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    state_db = tmp_path / "state.db"

    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: state_db, raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", index_file, raising=False)
    return models, routes, state_db


def _saved_sidecar(models, tmp_path, sid: str, row_count: int):
    messages = [_row(i) for i in range(row_count)]
    session = models.Session(
        session_id=sid,
        title="Claimed TUI session",
        workspace=str(tmp_path),
        model="test-model",
        messages=list(messages),
        context_messages=list(messages),
        is_cli_session=True,
        source_tag="tui",
        raw_source="tui",
        session_source="tui",
        source_label="TUI",
        read_only=False,
    )
    session.save(touch_updated_at=False)
    models.SESSIONS[sid] = session
    return session


def _contents(messages):
    return [m.get("content") for m in messages]


def test_truncated_claimed_cli_copy_keeps_removed_rows_out(monkeypatch, tmp_path):
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    sid = "issue9369_no_new_origin_rows"
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.save(touch_updated_at=False)

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert len(refreshed.messages) == KEEP
    assert _contents(refreshed.messages) == [f"row-{i:02d}" for i in range(KEEP)]
    assert "row-26" not in _contents(refreshed.messages)
    assert "row-27" not in _contents(refreshed.messages)


def test_truncated_claimed_cli_copy_gets_post_truncation_origin_rows(monkeypatch, tmp_path):
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    sid = "issue9369_new_origin_rows"
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.save(touch_updated_at=False)

    _append_state_db_rows(state_db, sid, start=ORIGINAL_ROWS, count=NEW_ORIGIN_ROWS)

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    expected = (
        [f"row-{i:02d}" for i in range(KEEP)]
        + [f"row-{i:02d}" for i in range(ORIGINAL_ROWS, ORIGINAL_ROWS + NEW_ORIGIN_ROWS)]
    )
    assert len(refreshed.messages) == KEEP + NEW_ORIGIN_ROWS
    assert _contents(refreshed.messages) == expected
    assert "row-26" not in _contents(refreshed.messages)
    assert "row-27" not in _contents(refreshed.messages)

    # What the next model turn actually receives: the streaming path rebuilds
    # it through reconciled_state_db_messages_for_session(prefer_context=True).
    from api.models import (
        get_state_db_session_messages,
        reconciled_state_db_messages_for_session,
    )

    model_context = reconciled_state_db_messages_for_session(
        refreshed,
        prefer_context=True,
        state_messages=get_state_db_session_messages(sid),
    )
    model_contents = _contents(model_context)
    assert "row-26" not in model_contents
    assert "row-27" not in model_contents
    assert "row-46" in model_contents
    assert "row-47" in model_contents


def test_repeated_refresh_is_idempotent_and_keeps_absorbing_new_rows(monkeypatch, tmp_path):
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    sid = "issue9369_repeated_refresh"
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.save(touch_updated_at=False)

    _append_state_db_rows(state_db, sid, start=ORIGINAL_ROWS, count=NEW_ORIGIN_ROWS)
    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert len(first.messages) == KEEP + NEW_ORIGIN_ROWS

    # A second refresh with no origin change must not duplicate the tail.
    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert len(second.messages) == KEEP + NEW_ORIGIN_ROWS
    assert _contents(second.messages) == _contents(first.messages)

    later_start = ORIGINAL_ROWS + NEW_ORIGIN_ROWS
    _append_state_db_rows(state_db, sid, start=later_start, count=LATER_ORIGIN_ROWS)
    third = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    expected = (
        [f"row-{i:02d}" for i in range(KEEP)]
        + [
            f"row-{i:02d}"
            for i in range(ORIGINAL_ROWS, ORIGINAL_ROWS + NEW_ORIGIN_ROWS + LATER_ORIGIN_ROWS)
        ]
    )
    assert len(third.messages) == KEEP + NEW_ORIGIN_ROWS + LATER_ORIGIN_ROWS
    assert _contents(third.messages) == expected
    assert "row-26" not in _contents(third.messages)
    assert "row-27" not in _contents(third.messages)


def test_truncation_mark_survives_sidecar_reload(monkeypatch, tmp_path):
    """The mark must be durable: a cold reload still must not resurrect rows."""
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    sid = "issue9369_mark_reload"
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.save(touch_updated_at=False)
    assert session.truncation_refresh_mark

    # Drop every in-memory copy: the next read must come from the sidecar,
    # i.e. the mark has to ride METADATA_FIELDS through Session(**data).
    models.SESSIONS.clear()
    reloaded = models.get_session(sid)
    assert reloaded.truncation_refresh_mark == session.truncation_refresh_mark

    _append_state_db_rows(state_db, sid, start=ORIGINAL_ROWS, count=NEW_ORIGIN_ROWS)
    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    expected = (
        [f"row-{i:02d}" for i in range(KEEP)]
        + [f"row-{i:02d}" for i in range(ORIGINAL_ROWS, ORIGINAL_ROWS + NEW_ORIGIN_ROWS)]
    )
    assert _contents(refreshed.messages) == expected
    assert "row-26" not in _contents(refreshed.messages)
    assert "row-27" not in _contents(refreshed.messages)


def test_webui_turn_after_truncation_is_not_clobbered(monkeypatch, tmp_path):
    """A post-truncation WebUI turn diverges the copy: refresh must leave it."""
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    sid = "issue9369_webui_turn"
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.messages = list(session.messages) + [
        {"role": "user", "content": "webui-turn", "timestamp": 100.0},
        {"role": "assistant", "content": "webui-reply", "timestamp": 101.0},
    ]
    session.save(touch_updated_at=False)

    _append_state_db_rows(state_db, sid, start=ORIGINAL_ROWS, count=NEW_ORIGIN_ROWS)
    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    contents = _contents(refreshed.messages)
    assert contents[-2:] == ["webui-turn", "webui-reply"]
    assert "row-26" not in contents
    assert "row-27" not in contents


def _grow_then_second_cut(monkeypatch, tmp_path, *, sid, second_keep):
    """First cut → absorb the grown origin tail → second cut → two newer rows.

    Reproduces the schedules in the #9419 re-gate: the copy after the first
    refresh has a deliberate gap (rows 26/27 were truncated away, rows 28..47
    arrived), so a second cut must not derive its origin frontier from that
    gapped transcript's common prefix.
    """
    models, routes, state_db = _install_env(monkeypatch, tmp_path)
    _make_state_db(state_db, sid, row_count=ORIGINAL_ROWS)
    session = _saved_sidecar(models, tmp_path, sid, ORIGINAL_ROWS)

    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, KEEP)
    session.save(touch_updated_at=False)

    _append_state_db_rows(state_db, sid, start=ORIGINAL_ROWS, count=NEW_ORIGIN_ROWS)
    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(first.messages) == (
        [f"row-{i:02d}" for i in range(KEEP)]
        + [f"row-{i:02d}" for i in range(ORIGINAL_ROWS, ORIGINAL_ROWS + NEW_ORIGIN_ROWS)]
    )

    # Second cut INSIDE the absorbed post-mark tail.
    truncate_session_at_keep(first, second_keep)
    first.save(touch_updated_at=False)

    # Save + cold reload: the frontier must ride the sidecar, not memory.
    models.SESSIONS.clear()
    cold = models.get_session(sid)
    assert cold.truncation_refresh_mark

    _append_state_db_rows(state_db, sid, start=48, count=2)
    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    return routes, sid, refreshed


def _assert_next_turn_model_history(refreshed, sid, expected_contents):
    from api.models import (
        get_state_db_session_messages,
        reconciled_state_db_messages_for_session,
    )

    model_context = reconciled_state_db_messages_for_session(
        refreshed,
        prefer_context=True,
        state_messages=get_state_db_session_messages(sid),
    )
    assert _contents(model_context) == expected_contents


def test_second_truncation_to_24_keeps_removed_rows_out_and_delivers_new_ones(
    monkeypatch, tmp_path,
):
    """keep=24: expected 00..23 + 48,49 — not the resurrected 26..49."""
    routes, sid, refreshed = _grow_then_second_cut(
        monkeypatch, tmp_path, sid="issue9369_second_cut_24", second_keep=24
    )

    expected = [f"row-{i:02d}" for i in range(24)] + ["row-48", "row-49"]
    assert _contents(refreshed.messages) == expected
    assert "row-24" not in _contents(refreshed.messages)
    assert "row-25" not in _contents(refreshed.messages)
    assert "row-26" not in _contents(refreshed.messages)
    assert "row-27" not in _contents(refreshed.messages)
    _assert_next_turn_model_history(refreshed, sid, expected)


def test_second_truncation_to_30_keeps_tail_and_delivers_new_rows(
    monkeypatch, tmp_path,
):
    """keep=30: expected 00..25,28..31,48,49 — newer rows must still arrive."""
    routes, sid, refreshed = _grow_then_second_cut(
        monkeypatch, tmp_path, sid="issue9369_second_cut_30", second_keep=30
    )

    expected = (
        [f"row-{i:02d}" for i in range(KEEP)]
        + [f"row-{i:02d}" for i in range(28, 32)]
        + ["row-48", "row-49"]
    )
    assert _contents(refreshed.messages) == expected
    assert "row-26" not in _contents(refreshed.messages)
    assert "row-27" not in _contents(refreshed.messages)
    assert "row-48" in _contents(refreshed.messages)
    assert "row-49" in _contents(refreshed.messages)
    _assert_next_turn_model_history(refreshed, sid, expected)