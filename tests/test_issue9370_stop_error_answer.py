"""Regression coverage for #9370 — after Stop or an error on a claimed CLI/TUI
conversation, the Agent's persisted answer is left out of the next turn's
model history.

Root cause: ``reconciled_state_db_messages_for_session`` selects the display
transcript over the context when the display is longer and a prefix of it.
After a Stop, the display carries the stopped turn (prompt + partial), so it
is longer than the context. The display was NOT refreshed from state.db — it
grew locally — so the state.db answer for that turn is never merged in.

Fix: only a display that was genuinely refreshed from state.db (marked by
``_display_refreshed_from_state_db``) may replace the context. A display that
grew because of a local stop/error does not take the branch.
"""
from __future__ import annotations

import api.models as models
from api.models import SESSIONS, Session


def _seed_claimed_session(tmp_path, monkeypatch, sid, *, profile="default"):
    """Seed a session that looks like a claimed CLI/TUI conversation."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    SESSIONS.clear()

    session = Session(
        session_id=sid,
        title="claimed",
        workspace=str(tmp_path),
        messages=[],
        profile=profile,
    )
    session.is_cli_session = True
    session.source_tag = "hermes-tui"
    session.raw_source = "hermes-tui"
    session.session_source = "tui"
    return session, session_dir


def _state_db_row(row_id, role, content, timestamp):
    return {
        "role": role,
        "content": content,
        "timestamp": timestamp,
        "_state_db_row_id": row_id,
    }


def test_reconciled_does_not_select_display_after_stop_without_refresh(
    tmp_path, monkeypatch,
):
    """#9370: after a Stop, the display carries the stopped turn's partial and
    is longer than the context. Without a genuine state.db refresh, the display
    must NOT replace the context — the state.db answer must still be merged.
    """
    sid = "claimed-stop-9370"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)

    # Prior exchange + current prompt eagerly checkpointed + Stop partial.
    session.messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        {"role": "assistant", "content": "STOP_PARTIAL_UNIQUE", "timestamp": 14.0, "_partial": True},
    ]
    session.context_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
    ]
    # No _display_refreshed_from_state_db marker — the display grew locally.

    state_db_rows = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        _state_db_row(4, "assistant", "NEW_STOPPED_DB_CONTEXT", 13.0),
    ]

    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=state_db_rows,
    )

    contents = [m.get("content") for m in reconciled]
    assert "NEW_STOPPED_DB_CONTEXT" in contents, (
        "the state.db answer must be merged even when the display is longer"
    )


def test_reconciled_selects_display_after_genuine_refresh(
    tmp_path, monkeypatch,
):
    """#9370 control: after a genuine state.db refresh (chat-start), the
    display may replace the context — the refreshed transcript is authoritative.
    """
    sid = "claimed-refresh-9370"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)

    # Prior exchange + current prompt + answer, all from state.db.
    refreshed_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        _state_db_row(4, "assistant", "NEW_STOPPED_DB_CONTEXT", 13.0),
    ]
    session.messages = list(refreshed_messages)
    session.context_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
    ]
    # Mark the display as genuinely refreshed from state.db.
    session._display_refreshed_from_state_db = True

    state_db_rows = list(refreshed_messages)

    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=state_db_rows,
    )

    contents = [m.get("content") for m in reconciled]
    assert "NEW_STOPPED_DB_CONTEXT" in contents
    assert len(reconciled) == 4


def test_save_clears_display_refreshed_marker(tmp_path, monkeypatch):
    """#9370: a save invalidates the display-refreshed marker, so a later
    stop/error cannot ride on a stale refresh stamp.
    """
    sid = "claimed-save-clear-9370"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
    ]
    session._display_refreshed_from_state_db = True
    session.save()

    assert session._display_refreshed_from_state_db is False

    SESSIONS.clear()
    reloaded = Session.load(sid)
    assert getattr(reloaded, "_display_refreshed_from_state_db", False) is False
