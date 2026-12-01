"""Regression coverage for #9369 — undo/edit on a claimed CLI/TUI conversation
is reversed by the next chat-start refresh.

Root cause: ``_get_or_materialize_session(refresh_cli_messages=True)`` replaces
the WebUI copy with the full state.db transcript whenever the copy is a prefix
of it. A truncated copy is still a prefix, so the removed rows return.

Fix: record the state.db row count at truncation time
(``truncation_state_db_row_count``), and on refresh append only state.db rows
after that position.
"""
from __future__ import annotations

import api.models as models
import api.routes as routes
from api.models import SESSIONS, Session


class _FakeHandler:
    def __init__(self, body: bytes = b"{}"):
        self.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": "application/json",
        }
        self.rfile = __import__("io").BytesIO(body)
        self.wfile = __import__("io").BytesIO()

    def send_response(self, *_a):
        pass

    def send_header(self, *_a):
        pass

    def end_headers(self):
        pass


def _capture_post(monkeypatch, body):
    captured: dict = {}
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "read_body", lambda handler: body)

    def _j(handler, payload, status=200, extra_headers=None, **_kw):
        captured["payload"] = payload
        captured["status"] = status
        return True

    def _bad(handler, msg, status=400, **_kw):
        captured["payload"] = {"error": msg}
        captured["status"] = status
        return True

    monkeypatch.setattr(routes, "j", _j)
    monkeypatch.setattr(routes, "bad", _bad)
    return captured


def _seed_claimed_session(tmp_path, monkeypatch, sid, *, profile="default"):
    """Seed a session that looks like a claimed CLI/TUI conversation.

    The sidecar has ``is_cli_session=True`` and carries source markers, but the
    messages are a truncated prefix of the state.db transcript.
    """
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", session_dir / "_index.json")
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
    """Build a state.db-projected row with a durable row id."""
    return {
        "role": role,
        "content": content,
        "timestamp": timestamp,
        "_state_db_row_id": row_id,
    }


def test_truncation_records_state_db_row_count(tmp_path, monkeypatch):
    """#9369: truncate_session_at_keep stamps the state.db row count at
    truncation time.
    """
    from api.session_ops import truncate_session_at_keep

    session, _ = _seed_claimed_session(tmp_path, monkeypatch, "trunc-marker")
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]

    # Mock the state.db read so truncate sees 4 rows.
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        lambda _sid, *, profile=None: 4,
    )

    truncate_session_at_keep(session, 2)

    assert session.truncation_state_db_row_count == 4
    assert len(session.messages) == 2


def test_refresh_respects_truncation_marker_and_appends_only_newer_rows(
    tmp_path, monkeypatch,
):
    """#9369: chat-start refresh appends only rows newer than the truncation
    marker; truncated rows stay gone, genuinely new origin rows arrive.
    """
    sid = "claimed-undo-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    # The WebUI copy was truncated to 2 rows, then the origin added 2 more.
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    session.truncation_state_db_row_count = 4
    session.save()
    SESSIONS.clear()  # ensure _get_or_materialize_session reloads from disk

    state_db_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]

    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(state_db_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert len(result.messages) == 4
    assert result.messages[0]["content"] == "first"
    assert result.messages[1]["content"] == "reply first"
    assert result.messages[2]["content"] == "third (new)"
    assert result.messages[3]["content"] == "reply third (new)"
    # The truncated rows are NOT resurrected.
    assert not any("truncated" in m["content"] for m in result.messages)


def test_refresh_without_truncation_marker_replaces_with_full_transcript(
    tmp_path, monkeypatch,
):
    """#9369 control: when no truncation marker is present, the refresh keeps
    its existing behaviour and replaces the copy with the full state.db
    transcript.
    """
    sid = "claimed-no-trunc-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    # No truncation marker — this is a fresh claim, not a truncated one.
    session.save()

    state_db_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]

    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(state_db_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert len(result.messages) == 4
    assert result.messages[2]["content"] == "second"
    assert result.messages[3]["content"] == "reply second"


def test_refresh_with_marker_but_no_newer_rows_keeps_truncated_copy(
    tmp_path, monkeypatch,
):
    """#9369: when the origin has not added any rows after the truncation, the
    refresh keeps the truncated copy unchanged.
    """
    sid = "claimed-no-new-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    session.truncation_state_db_row_count = 4
    session.save()
    SESSIONS.clear()  # ensure _get_or_materialize_session reloads from disk

    state_db_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]

    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(state_db_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert len(result.messages) == 2
    assert result.messages[0]["content"] == "first"
    assert result.messages[1]["content"] == "reply first"


def test_repeated_marked_refresh_admits_successive_origin_additions_across_reload(
    tmp_path, monkeypatch,
):
    """Two origin additions must each arrive once, with a save/reload and a
    no-new-rows refresh between them."""
    sid = "claimed-repeat-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    session.truncation_state_db_row_count = 4
    session.save()
    SESSIONS.clear()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(origin_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert [m["content"] for m in first.messages] == [
        "first", "reply first", "third (new)", "reply third (new)",
    ]
    assert first.truncation_state_db_row_count == 6
    first.save()
    SESSIONS.clear()

    # Same origin snapshot: idempotent, no duplicate pair.
    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert [m["content"] for m in second.messages] == [
        "first", "reply first", "third (new)", "reply third (new)",
    ]
    assert second.truncation_state_db_row_count == 6
    second.save()
    SESSIONS.clear()

    origin_rows.extend([
        _state_db_row(7, "user", "fourth (new)", 7.0),
        _state_db_row(8, "assistant", "reply fourth (new)", 8.0),
    ])
    third = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert [m["content"] for m in third.messages] == [
        "first", "reply first", "third (new)", "reply third (new)",
        "fourth (new)", "reply fourth (new)",
    ]
    assert third.truncation_state_db_row_count == 8


def test_marked_refresh_appends_without_overwriting_divergent_webui_turn(
    tmp_path, monkeypatch,
):
    """A marked refresh may append new origin rows, but must not replace a
    genuinely divergent WebUI-owned turn."""
    sid = "claimed-divergent-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        {"role": "user", "content": "WEBUI OWNED TURN", "timestamp": 4.5},
    ]
    session.truncation_state_db_row_count = 4
    session.save()
    SESSIONS.clear()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(origin_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    contents = [m["content"] for m in result.messages]
    assert "WEBUI OWNED TURN" in contents
    assert "third (new)" in contents
    assert "reply third (new)" in contents
    assert "second (truncated)" not in contents
    assert result.truncation_state_db_row_count == 6


def test_unmarked_refresh_still_rejects_divergent_webui_turn(tmp_path, monkeypatch):
    """Without a truncation marker the existing prefix guard remains in force."""
    sid = "claimed-unmarked-divergent-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        {"role": "user", "content": "WEBUI OWNED TURN", "timestamp": 4.5},
    ]
    session.save()
    SESSIONS.clear()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]
    monkeypatch.setattr(
        routes, "get_cli_session_messages", lambda _sid, *, profile=None: list(origin_rows),
    )
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert [m["content"] for m in result.messages] == [
        "first", "reply first", "WEBUI OWNED TURN",
    ]
