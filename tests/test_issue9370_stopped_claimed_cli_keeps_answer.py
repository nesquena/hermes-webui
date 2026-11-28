"""#9370: Agent's persisted answer is kept in a stopped claimed CLI conversation.

Regression tests for `reconciled_state_db_messages_for_session`'s claimed-CLI
branch: after a Stop or an error on a conversation a WebUI claimed from the CLI
or TUI, the Agent's answer that is already persisted in state.db must still be
admitted into the next turn's model history.

Three interrupted-turn shapes must all behave the same:

* A: a user Stop that had already streamed partial assistant text (the display
  carries the live partial row plus the terminal cancel carrier);
* B: a user Stop with no partial text (the display carries only the terminal
  cancel carrier);
* C: a turn that ended in an error with no partial output (the display carries
  an `_error` carrier and no partial row).

All three share the pre-fix failure: the claimed-CLI branch
(`api.models.reconciled_state_db_messages_for_session`) treats a display that
is longer than `context_messages` and has the context as a prefix as the model
context. After the eager checkpoint of the current prompt and a Stop, that
condition holds, but the display also carries the stopped turn's prompt,
partial text and/or terminal carrier, so the stop merge treats the turn as
owned by the display and the Agent's persisted answer is dropped.

The fix keys the branch on whether the display was actually refreshed from
state.db (the chat-start refresh stamps `_cli_refreshed_messages_tail_key` with
the exact tail merge key it adopted) instead of the bare length/prefix
relation. A display whose tail is NOT that refreshed tail (a stopped/failed
turn appended to it) no longer stands in for the model context, so the normal
merge admits the persisted answer from state.db.
"""

from __future__ import annotations

import pytest


pytestmark = pytest.mark.requires_agent_modules


SAME_Q = {"role": "user", "content": "SAME_QUESTION", "timestamp": 1.0}
SAME_A = {"role": "assistant", "content": "SAME_ANSWER", "timestamp": 2.0}
CURRENT_Q = {"role": "user", "content": "CURRENT_QUESTION", "timestamp": 10.0}
ANSWER = {"role": "assistant", "content": "NEW_STOPPED_DB_CONTEXT", "timestamp": 13.0}
PARTIAL = {
    "role": "assistant",
    "content": "STOP_PARTIAL_UNIQUE",
    "timestamp": 14.0,
    "_partial": True,
}
CANCEL_CARRIER = {
    "role": "assistant",
    "content": "Task cancelled.",
    "timestamp": 14.0,
    "_error": True,
    "provider_details": "Task cancelled.",
}
ERROR_CARRIER = {
    "role": "assistant",
    "content": "provider error",
    "timestamp": 14.0,
    "_error": True,
    "provider_details": "bad",
}

# state.db rows (Agent store): prior exchange + current prompt + persisted answer.
STATE_ROWS = [SAME_Q, SAME_A, CURRENT_Q, ANSWER]

# The context the model-facing prompt uses: the prior exchange plus the eagerly
# checkpointed current prompt. The display is longer than this because the
# stopped/failed turn appended its partial/error rows and the terminal carrier.
CONTEXT = [SAME_Q, SAME_A, CURRENT_Q]


def _session(display, marker=True):
    from api import models

    session = models.Session(
        session_id="issue9370_probe",
        title="Claimed CLI stopped",
        workspace="/tmp",
        model="test-model",
        messages=[dict(m) for m in display],
        context_messages=[dict(m) for m in CONTEXT],
        is_cli_session=True,
        source_tag="cli",
        raw_source="cli",
        session_source="cli",
        source_label="CLI",
        read_only=False,
    )
    if marker:
        # The chat-start refresh stamped the tail of the transcript it adopted
        # BEFORE the stopped turn appended its rows. That tail is the prior
        # exchange's assistant row; the stopped turn's carrier is newer.
        session._cli_refreshed_messages_tail_key = models._session_message_merge_key(SAME_A)
    return session


def _history_contents(result):
    return [m.get("content") for m in result]


def test_stop_with_partial_keeps_persisted_answer(monkeypatch):
    from api import models

    session = _session([SAME_Q, SAME_A, CURRENT_Q, PARTIAL, CANCEL_CARRIER])
    result = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=[dict(m) for m in STATE_ROWS],
    )
    assert _history_contents(result) == [
        "SAME_QUESTION",
        "SAME_ANSWER",
        "CURRENT_QUESTION",
        "NEW_STOPPED_DB_CONTEXT",
    ]


def test_stop_without_partial_keeps_persisted_answer(monkeypatch):
    from api import models

    session = _session([SAME_Q, SAME_A, CURRENT_Q, CANCEL_CARRIER])
    result = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=[dict(m) for m in STATE_ROWS],
    )
    assert _history_contents(result) == [
        "SAME_QUESTION",
        "SAME_ANSWER",
        "CURRENT_QUESTION",
        "NEW_STOPPED_DB_CONTEXT",
    ]


def test_error_without_partial_keeps_persisted_answer(monkeypatch):
    from api import models

    session = _session([SAME_Q, SAME_A, CURRENT_Q, ERROR_CARRIER])
    result = models.reconciled_state_db_messages_for_session(
        session,
        prefer_context=True,
        state_messages=[dict(m) for m in STATE_ROWS],
    )
    assert _history_contents(result) == [
        "SAME_QUESTION",
        "SAME_ANSWER",
        "CURRENT_QUESTION",
        "NEW_STOPPED_DB_CONTEXT",
    ]


def test_chat_start_refresh_stamps_the_tail_it_adopted(monkeypatch, tmp_path):
    """The refresh marker is the authority the reconcile branch keys on.

    A claimed CLI copy picks up the stitched transcript the chat-start refresh
    adopted; that refresh must stamp the exact tail merge key it replaced the
    display with, or the reconcile branch can never trust the display.
    """
    from api import models

    from tests.test_issue5270_cli_webui_continuity import (
        CLI_PROMPT,
        CLI_REPLY,
        _install_cli_continuity_env,
        _make_cli_continuation_state_db,
    )

    _config, models_mod, routes, _streaming, state_db = _install_cli_continuity_env(
        monkeypatch, tmp_path
    )
    sid = "issue9370_cli_refresh_marker"
    _make_cli_continuation_state_db(
        state_db,
        parent_sid="issue9370_cli_parent_marker",
        child_sid=sid,
        workspace=str(tmp_path),
    )
    stale = models_mod.Session(
        session_id=sid,
        title="Claimed CLI child",
        workspace=str(tmp_path),
        model="test-model",
        messages=[{"role": "user", "content": CLI_PROMPT, "timestamp": 1.0}],
        context_messages=[{"role": "user", "content": CLI_PROMPT, "timestamp": 1.0}],
        is_cli_session=True,
        source_tag="cli",
        raw_source="cli",
        session_source="cli",
        source_label="CLI",
        read_only=False,
    )
    stale.save(touch_updated_at=False)
    models_mod.SESSIONS[sid] = stale

    session = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert [m.get("content") for m in session.messages] == [CLI_PROMPT, CLI_REPLY]
    assert getattr(session, "_cli_refreshed_messages_tail_key", None) == models._session_message_merge_key(
        session.messages[-1]
    )

