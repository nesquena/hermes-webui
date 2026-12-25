"""Regression coverage for #9370 — after Stop or an error on a claimed CLI/TUI
conversation, the Agent's persisted answer is left out of the next turn's
model history.

Root cause: ``reconciled_state_db_messages_for_session`` selects the display
transcript over the context when the display is longer and a prefix of it.
After a Stop, the display carries the stopped turn (prompt + partial), so it
is longer than the context. The display was NOT refreshed from state.db — it
grew locally — so the state.db answer for that turn is never merged in.

Fix: only a display that was genuinely refreshed from state.db (marked with
the refreshed transcript signature) may replace the context. Pending-state
saves and repeated reconciliation reads preserve that authority; local
transcript mutations invalidate it.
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
    models._mark_display_refreshed_from_state_db(session)

    state_db_rows = list(refreshed_messages)

    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=state_db_rows,
    )

    contents = [m.get("content") for m in reconciled]
    assert "NEW_STOPPED_DB_CONTEXT" in contents
    assert len(reconciled) == 4


def test_refresh_marker_survives_pending_save_across_reconciliation_reads(
    tmp_path, monkeypatch,
):
    """A genuine refresh keeps its authority through pending-state saves and
    both context reads in the worker start pipeline."""
    sid = "claimed-pending-save-9370"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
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
    models._mark_display_refreshed_from_state_db(session)

    session.pending_user_message = "next WebUI turn"
    session.pending_started_at = 20.0
    session.save(touch_updated_at=False)
    assert models._display_refreshed_from_state_db_is_current(session)

    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=list(refreshed_messages),
    )

    assert [m.get("content") for m in reconciled] == [
        m.get("content") for m in refreshed_messages
    ]
    assert models._display_refreshed_from_state_db_is_current(session)

    reconciled_again = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=list(refreshed_messages),
    )
    assert [m.get("content") for m in reconciled_again] == [
        m.get("content") for m in refreshed_messages
    ]
    assert models._display_refreshed_from_state_db_is_current(session)


def test_local_transcript_change_invalidates_refresh_marker(tmp_path, monkeypatch):
    """A local Stop/error partial makes the earlier refresh authority stale."""
    sid = "claimed-local-mutation-9370"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    refreshed_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
    ]
    session.messages = list(refreshed_messages)
    session.context_messages = list(refreshed_messages)
    models._mark_display_refreshed_from_state_db(session)

    session.messages.append({
        "role": "assistant",
        "content": "LOCAL_STOP_PARTIAL",
        "timestamp": 14.0,
        "_partial": True,
    })
    assert not models._display_refreshed_from_state_db_is_current(session)

    state_db_rows = refreshed_messages + [
        _state_db_row(3, "assistant", "NEW_STOPPED_DB_CONTEXT", 13.0),
    ]
    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=state_db_rows,
    )

    assert "NEW_STOPPED_DB_CONTEXT" in [m.get("content") for m in reconciled]


# --- End-to-end coverage of the user-visible consequence -------------------
#
# The tests above exercise the refresh-authority helpers directly. Those
# helpers are an implementation detail, so a change to their shape can leave
# every one of them green while the actual defect is back: the Agent's
# persisted answer dropped out of the next turn's model history.
#
# The tests below deliberately drive only the public reconcile entry point and
# never touch the helpers, so they fail whenever the persisted answer is lost
# again — whatever the marker mechanism looks like.

_PERSISTED_ANSWER = "PERSISTED_ANSWER_FROM_STATE_DB"


def _seed_stop_or_error_display(tmp_path, monkeypatch, sid, *, trailing_row):
    """Seed a claimed session whose display grew locally past its context.

    ``trailing_row`` is the row that made the display longer than the
    context — a Stop partial, a bare echo, or an error line.
    """
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        trailing_row,
    ]
    session.context_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
    ]
    state_db_rows = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        _state_db_row(4, "assistant", _PERSISTED_ANSWER, 13.0),
    ]
    return session, state_db_rows


def _reconciled_contents(session, state_db_rows):
    reconciled = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=list(state_db_rows),
    )
    return [m.get("content") for m in reconciled]


def test_persisted_answer_survives_stop_partial_into_next_history(tmp_path, monkeypatch):
    """#9370: a Stop that left a partial in the display must not cost the next
    turn the answer the Agent already persisted."""
    session, state_db_rows = _seed_stop_or_error_display(
        tmp_path,
        monkeypatch,
        "claimed-stop-partial-e2e",
        trailing_row={
            "role": "assistant",
            "content": "STOP_PARTIAL",
            "timestamp": 14.0,
            "_partial": True,
        },
    )

    contents = _reconciled_contents(session, state_db_rows)

    assert _PERSISTED_ANSWER in contents, (
        "the Agent's persisted answer must reach the next model history "
        "after a Stop that grew the display"
    )


def test_persisted_answer_survives_stop_without_partial_into_next_history(tmp_path, monkeypatch):
    """#9370: a Stop that left no partial must not cost the next turn the
    answer the Agent already persisted."""
    session, state_db_rows = _seed_stop_or_error_display(
        tmp_path,
        monkeypatch,
        "claimed-stop-no-partial-e2e",
        trailing_row={
            "role": "assistant",
            "content": "STOP_WITHOUT_PARTIAL",
            "timestamp": 14.0,
        },
    )

    contents = _reconciled_contents(session, state_db_rows)

    assert _PERSISTED_ANSWER in contents, (
        "the Agent's persisted answer must reach the next model history "
        "after a Stop that left no partial"
    )


def test_persisted_answer_survives_error_into_next_history(tmp_path, monkeypatch):
    """#9370: an error turn must not cost the next turn the answer the Agent
    already persisted."""
    session, state_db_rows = _seed_stop_or_error_display(
        tmp_path,
        monkeypatch,
        "claimed-error-e2e",
        trailing_row={
            "role": "assistant",
            "content": "ERROR_TEXT",
            "timestamp": 14.0,
        },
    )

    contents = _reconciled_contents(session, state_db_rows)

    assert _PERSISTED_ANSWER in contents, (
        "the Agent's persisted answer must reach the next model history "
        "after an error turn"
    )


def test_genuine_refresh_still_replaces_the_stale_context(tmp_path, monkeypatch):
    """#9370 control: a display that really was refreshed from state.db stays
    authoritative, so the CLI transcript is not needlessly re-merged."""
    sid = "claimed-genuine-refresh-e2e"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    refreshed_messages = [
        _state_db_row(1, "user", "SAME_QUESTION", 1.0),
        _state_db_row(2, "assistant", "SAME_ANSWER", 2.0),
        _state_db_row(3, "user", "CURRENT_QUESTION", 10.0),
        _state_db_row(4, "assistant", _PERSISTED_ANSWER, 13.0),
    ]
    session.messages = list(refreshed_messages)
    session.context_messages = refreshed_messages[:2]
    models._mark_display_refreshed_from_state_db(session)

    contents = _reconciled_contents(session, refreshed_messages)

    assert contents == [m.get("content") for m in refreshed_messages]

