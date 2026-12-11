"""Round-14 review finding on #7167 (nesquena-hermes 2026-12-03).

A historical assistant row with the same text as the current stream's journal
output must not stand in for the current turn's answer.  The core-sync repair
used to search from index 0 and authorize every ``_from_core_transcript`` row;
the context projection then suppressed equal assistant text without checking
its owning user turn.

These tests drive the real journal writer, core-sync repair, ``Session.save``/
cold ``Session.load`` and next-turn context projection.  The same-answer
historical variants must keep the old row AND materialize the current answer
after the current user boundary.  Distinct-answer controls and the genuine
already-present current-core answer must keep their existing behaviour.
"""

from __future__ import annotations

import json

import pytest

import api.models as models
import api.profiles as profiles
from api.models import Session, _apply_core_sync_or_error_marker
from api.run_journal import append_run_event
from api.streaming import _context_messages_for_new_turn, _session_context_messages

PROMPT = "repeat"
HISTORICAL_ANSWER = "same answer"
CURRENT_ANSWER = "same answer"
DISTINCT_ANSWER = "new answer"
OLD_USER_TS = 100.0
OLD_ASSISTANT_TS = 101.0
STARTED_AT = 900.5
STREAM_ID = "stream-r14-new"
ATTACHMENT = [{"name": "shot.png", "path": "upload.png"}]
CURRENT_TOKEN = f"{STREAM_ID}:{STARTED_AT:.17g}"


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    home.mkdir()
    (home / "sessions").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_WEBUI_STATE_DIR", str(home))
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", home)
    monkeypatch.setattr(models, "SESSION_DIR", home / "sessions")
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", home / "sessions" / "_index.json")
    return home


def _write_core_transcript(
    hermes_home,
    sid: str,
    *,
    historical_identity: str,
    current_answer: str = HISTORICAL_ANSWER,
    current_user_timestamp: float | None = None,
):
    old_user: dict[str, object] = {"role": "user", "content": PROMPT}
    old_assistant: dict[str, object] = {"role": "assistant", "content": HISTORICAL_ANSWER}
    if historical_identity == "dated":
        old_user["timestamp"] = OLD_USER_TS
        old_assistant["timestamp"] = OLD_ASSISTANT_TS
    elif historical_identity == "mixed":
        # The reviewer's probe shape: the historical user lost its timestamp
        # while the assistant row kept 101. Owner lookup must still refuse the
        # tokenless user as the current boundary.
        old_assistant["timestamp"] = OLD_ASSISTANT_TS
    elif historical_identity != "identity-less":
        raise AssertionError(f"unknown historical identity: {historical_identity}")

    messages = [old_user, old_assistant]
    if current_user_timestamp is not None:
        messages = [
            {"role": "user", "content": PROMPT, "timestamp": current_user_timestamp},
            {"role": "assistant", "content": current_answer},
        ]

    path = hermes_home / "sessions" / f"session_{sid}.json"
    path.write_text(json.dumps({"messages": messages}), encoding="utf-8")
    return path


def _assert_core_history_identity(core_path, historical_identity: str) -> None:
    """Assert the negative-case core transcript really carries the advertised history.

    The previous helper defaulted ``current_user_timestamp`` to ``OLD_USER_TS``
    and replaced the assembled history for BOTH parameter values, so the
    identity-less case silently became a timestamped user and never exercised
    the missing-identity path. Assert the on-disk rows before recovery so the
    negative cases cannot drift again.
    """
    rows = json.loads(core_path.read_text(encoding="utf-8"))["messages"]
    users = [row for row in rows if row.get("role") == "user"]
    assistants = [row for row in rows if row.get("role") == "assistant"]
    assert len(users) == 1, f"negative case must keep exactly one historical user, got {rows!r}"
    assert len(assistants) == 1, f"negative case must keep exactly one historical answer, got {rows!r}"
    assert users[0].get("content") == PROMPT
    assert assistants[0].get("content") == HISTORICAL_ANSWER
    if historical_identity == "dated":
        assert users[0].get("timestamp") == OLD_USER_TS, users[0]
        assert assistants[0].get("timestamp") == OLD_ASSISTANT_TS, assistants[0]
    elif historical_identity == "mixed":
        assert users[0].get("timestamp") is None, users[0]
        assert assistants[0].get("timestamp") == OLD_ASSISTANT_TS, assistants[0]
    elif historical_identity == "identity-less":
        assert users[0].get("timestamp") is None, users[0]
        assert assistants[0].get("timestamp") is None, assistants[0]
    else:
        raise AssertionError(f"unknown historical identity: {historical_identity}")


def _make_pending_session(sid: str) -> Session:
    session = Session(
        session_id=sid,
        title="r14 historical answer ownership",
        messages=[],
        context_messages=[],
        pending_user_message=PROMPT,
        pending_started_at=STARTED_AT,
        pending_attachments=ATTACHMENT,
        pending_user_source="cli",
        active_stream_id=STREAM_ID,
    )
    session.save()
    return session


def _write_current_stream_journal(sid: str, answer: str) -> None:
    append_run_event(sid, STREAM_ID, "token", {"text": answer})
    append_run_event(sid, STREAM_ID, "done", {})


def _repair_save_and_cold_load(session: Session, core_path) -> Session:
    assert _apply_core_sync_or_error_marker(
        session,
        core_path,
        stream_id_for_recheck=STREAM_ID,
        require_stream_dead=False,
    ) is True
    session.save()
    models.SESSIONS.pop(session.session_id, None)
    loaded = Session.load(session.session_id)
    assert loaded is not None
    return loaded


def _positions(rows, *, role: str, content: str) -> list[int]:
    return [
        idx
        for idx, row in enumerate(rows)
        if isinstance(row, dict)
        and row.get("role") == role
        and row.get("content") == content
    ]


def _current_user_position(rows) -> int:
    matches = [
        idx
        for idx, row in enumerate(rows)
        if isinstance(row, dict)
        and row.get("role") == "user"
        and row.get("_active_turn_token") == CURRENT_TOKEN
    ]
    assert len(matches) == 1, (
        "the current user boundary must appear exactly once, got "
        f"{[(i, r.get('timestamp'), r.get('content')) for i, r in enumerate(rows) if isinstance(r, dict) and r.get('role') == 'user']!r}"
    )
    return matches[0]


def _assert_current_answer_after_owner(rows, answer: str) -> int:
    owner_idx = _current_user_position(rows)
    answer_positions = _positions(rows, role="assistant", content=answer)
    current_positions = [idx for idx in answer_positions if idx > owner_idx]
    assert len(current_positions) == 1, (
        f"the current turn must own one {answer!r} answer after its user boundary; "
        f"owner={owner_idx}, answers={answer_positions}, rows="
        f"{[(i, r.get('role'), r.get('content'), r.get('timestamp')) for i, r in enumerate(rows) if isinstance(r, dict)]!r}"
    )
    return current_positions[0]


def _assert_persisted_current_answer(
    loaded: Session, answer: str, *, expected_user_count: int = 2
) -> None:
    _assert_current_answer_after_owner(loaded.messages, answer)
    display_users = [
        row for row in loaded.messages if isinstance(row, dict) and row.get("role") == "user"
    ]
    assert len(display_users) == expected_user_count, (
        "the expected historical/current user boundaries must survive, got "
        f"{len(display_users)}"
    )

    context = _session_context_messages(loaded)
    _assert_current_answer_after_owner(context, answer)

    next_input = _context_messages_for_new_turn(loaded, "ask again please")
    _assert_current_answer_after_owner(next_input, answer)

    assert loaded.pending_user_message is None
    assert loaded.pending_started_at is None
    assert loaded.active_stream_id is None


@pytest.mark.parametrize("historical_identity", ["dated", "identity-less", "mixed"])
def test_historical_same_answer_does_not_consume_current_turn(
    hermes_home, historical_identity
):
    sid = f"r14_same_answer_{historical_identity}"
    core_path = _write_core_transcript(
        hermes_home, sid, historical_identity=historical_identity
    )
    _assert_core_history_identity(core_path, historical_identity)
    _write_current_stream_journal(sid, CURRENT_ANSWER)
    session = _make_pending_session(sid)

    loaded = _repair_save_and_cold_load(session, core_path)

    # Both the historical answer and the current answer remain.  The current
    # one is a real recovery row after the 900.5 user boundary, not the 101.0
    # historical row reused in place.
    display_answer_positions = _positions(
        loaded.messages, role="assistant", content=CURRENT_ANSWER
    )
    assert len(display_answer_positions) == 2, (
        "same-answer recovery must keep history and add the current turn's answer, "
        f"got {display_answer_positions}"
    )
    current_idx = _assert_current_answer_after_owner(loaded.messages, CURRENT_ANSWER)
    current_row = loaded.messages[current_idx]
    assert current_row.get("_recovered_from_run_journal") is True
    assert current_row.get("_recovered_stream_id") == STREAM_ID
    _assert_persisted_current_answer(loaded, CURRENT_ANSWER)

    # A second repair on the cold-loaded sidecar is a no-op.
    before = [dict(row) for row in loaded.messages]
    assert _apply_core_sync_or_error_marker(
        loaded,
        core_path,
        stream_id_for_recheck=STREAM_ID,
        require_stream_dead=False,
    ) is False
    assert [dict(row) for row in loaded.messages] == before


@pytest.mark.parametrize("historical_identity", ["dated", "identity-less", "mixed"])
def test_distinct_current_answer_control_still_recovers(
    hermes_home, historical_identity
):
    sid = f"r14_distinct_answer_{historical_identity}"
    core_path = _write_core_transcript(
        hermes_home, sid, historical_identity=historical_identity
    )
    _assert_core_history_identity(core_path, historical_identity)
    _write_current_stream_journal(sid, DISTINCT_ANSWER)
    session = _make_pending_session(sid)

    loaded = _repair_save_and_cold_load(session, core_path)

    assert len(_positions(loaded.messages, role="assistant", content=HISTORICAL_ANSWER)) == 1
    assert len(_positions(loaded.messages, role="assistant", content=DISTINCT_ANSWER)) == 1
    _assert_persisted_current_answer(loaded, DISTINCT_ANSWER)


def test_already_present_current_core_answer_is_reused_without_duplicate(hermes_home):
    sid = "r14_current_core_positive"
    core_path = _write_core_transcript(
        hermes_home,
        sid,
        historical_identity="dated",
        current_answer=CURRENT_ANSWER,
        current_user_timestamp=STARTED_AT,
    )
    _write_current_stream_journal(sid, CURRENT_ANSWER)
    session = _make_pending_session(sid)

    loaded = _repair_save_and_cold_load(session, core_path)

    users = [row for row in loaded.messages if isinstance(row, dict) and row.get("role") == "user"]
    answers = _positions(loaded.messages, role="assistant", content=CURRENT_ANSWER)
    assert len(users) == 1, "the proven current core user row must be reused"
    assert len(answers) == 1, "the proven current core answer must not be duplicated"
    _assert_current_answer_after_owner(loaded.messages, CURRENT_ANSWER)
    _assert_persisted_current_answer(loaded, CURRENT_ANSWER, expected_user_count=1)
