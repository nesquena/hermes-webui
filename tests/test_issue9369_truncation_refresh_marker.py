"""Regression coverage for #9369 — undo/edit on a claimed CLI/TUI conversation
is reversed by the next chat-start refresh.

Root cause: ``_get_or_materialize_session(refresh_cli_messages=True)`` replaces
the WebUI copy with the full state.db transcript whenever the copy is a prefix
of it. A truncated copy is still a prefix, so the removed rows return.

Fix: record the durable state.db row id the truncated copy had reached
(``truncation_state_db_row_frontier``) and, on refresh, admit exactly the
origin rows the copy has not seen yet, judged by row identity.  Row identity —
not a row COUNT — is the authority, because the origin transcript keeps
growing: a count keeps pointing at rows a previous refresh already appended,
and a truncated copy is no longer a contiguous prefix of the origin
transcript, so the prefix check cannot decide what is new.

These tests drive the real truncate helper, the real session save/reload and
the real refresh — not an internal helper in isolation.
"""
from __future__ import annotations

import contextlib
import sqlite3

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


def _contents(messages):
    return [m.get("content") for m in messages]


def _install_origin_rows(monkeypatch, rows):
    """Serve *rows* as the origin (state.db) transcript for the refresh."""
    def _reader(_sid, *, profile=None, include_row_identity=False):
        return [dict(row) for row in rows]

    monkeypatch.setattr(routes, "get_cli_session_messages", _reader)
    monkeypatch.setattr(models, "get_cli_session_messages", _reader)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")


def _install_origin_reader(monkeypatch, rows):
    """Serve *rows* as the origin transcript to the truncate helper too.

    The truncate helper reads the origin transcript to record the row
    frontier, so the reader has to answer the same transcript the refresh
    will see.
    """
    def _reader(_sid, *, profile=None, include_row_identity=False):
        return [dict(row) for row in rows]

    monkeypatch.setattr(
        "api.models.get_cli_session_messages",
        _reader,
    )
    monkeypatch.setattr(routes, "get_cli_session_messages", _reader)


def _reload_from_disk():
    """Drop the in-memory cache so the next refresh reloads the saved copy."""
    SESSIONS.clear()


def _truncate(session, keep):
    """Run the REAL truncate helper on *session*."""
    from api.session_ops import truncate_session_at_keep

    truncate_session_at_keep(session, keep)


def test_truncation_records_state_db_row_count(tmp_path, monkeypatch):
    """#9369: truncate_session_at_keep stamps the state.db row count at
    truncation time.
    """
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, "trunc-marker")
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]

    # Mock the identity-bearing state.db read so truncate sees 4 rows.
    origin_rows = [dict(row) for row in session.messages]
    monkeypatch.setattr(
        "api.session_ops._state_db_rows_for_session",
        lambda _sid, *, profile=None: [dict(row) for row in origin_rows],
    )

    _truncate(session, 2)

    assert session.truncation_state_db_row_count == 4
    assert len(session.messages) == 2


def test_empty_origin_does_not_invoke_count_fallback(tmp_path, monkeypatch):
    """An empty origin is proven data, not a failed read requiring a fallback."""
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, "trunc-empty-origin")
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    monkeypatch.setattr(
        "api.session_ops._state_db_rows_for_session",
        lambda _sid, *, profile=None: [],
    )

    def _unexpected_fallback(*_args, **_kwargs):
        raise AssertionError("empty origin must not trigger a second transcript read")

    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        _unexpected_fallback,
    )

    _truncate(session, 1)

    assert session.truncation_state_db_row_count == 0


def test_non_cli_truncate_does_not_record_cli_markers(tmp_path, monkeypatch):
    """WebUI-owned cuts must not read state.db or save CLI refresh markers."""
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, "webui-truncate-9369")
    session.is_cli_session = False
    session.source_tag = None
    session.raw_source = None
    session.session_source = "webui"
    session.messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply first"},
        {"role": "user", "content": "second"},
    ]

    def _unexpected_origin_read(*_args, **_kwargs):
        raise AssertionError("non-CLI truncation must not read the CLI origin")

    monkeypatch.setattr(
        "api.session_ops._state_db_rows_for_session",
        _unexpected_origin_read,
    )
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        _unexpected_origin_read,
    )

    _truncate(session, 1)

    assert _contents(session.messages) == ["first"]
    assert session.truncation_state_db_row_count is None
    assert session.truncation_state_db_row_frontier is None


def test_truncation_records_state_db_row_frontier(tmp_path, monkeypatch):
    """#9369: truncate_session_at_keep records the durable state.db row id the
    retained copy had reached — the frontier that decides which origin rows
    are still new.
    """
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, "trunc-frontier")
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        lambda _sid, *, profile=None: 4,
    )
    _install_origin_reader(monkeypatch, list(session.messages))

    _truncate(session, 2)

    # The frontier names the position the ORIGIN transcript had reached when
    # the copy was truncated — rows 1-4 — so the rows the user removed (3-4)
    # are exactly the ones the refresh must not re-admit.
    assert session.truncation_state_db_row_frontier == 4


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
    session.truncation_state_db_row_frontier = 4
    session.save()
    _reload_from_disk()  # ensure _get_or_materialize_session reloads from disk

    state_db_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, state_db_rows)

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
    _install_origin_rows(monkeypatch, state_db_rows)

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
    session.truncation_state_db_row_frontier = 4
    session.save()
    _reload_from_disk()  # ensure _get_or_materialize_session reloads from disk

    state_db_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _install_origin_rows(monkeypatch, state_db_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert len(result.messages) == 2
    assert result.messages[0]["content"] == "first"
    assert result.messages[1]["content"] == "reply first"


# ---------------------------------------------------------------------------
# Maintainer review (2026-12-01): repeated marked refreshes must admit each
# genuinely new origin row exactly once.
# ---------------------------------------------------------------------------


def _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, keep):
    """Seed a claimed copy, truncate it with the real helper and persist it."""
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [dict(row) for row in origin_rows]
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        lambda _sid, *, profile=None: len(origin_rows),
    )
    _install_origin_reader(monkeypatch, origin_rows)
    _truncate(session, keep)
    session.save()
    _reload_from_disk()
    return session


def test_repeated_marked_refresh_admits_each_new_origin_row_exactly_once(
    tmp_path, monkeypatch,
):
    """#9369 review: after a truncation the copy is NOT a contiguous prefix of
    the origin transcript any more.  Two successive origin additions must both
    arrive — once each — across a save/reload boundary.
    """
    sid = "claimed-repeat-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    # First origin addition (rows 5-6).
    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(first.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(first.messages)

    # Save and reload the refreshed copy, then let the origin add rows 7-8.
    first.save()
    _reload_from_disk()

    origin_rows = origin_rows + [
        _state_db_row(7, "user", "fourth (new)", 7.0),
        _state_db_row(8, "assistant", "reply fourth (new)", 8.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(second.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
        "fourth (new)",
        "reply fourth (new)",
    ], _contents(second.messages)
    # The truncated rows stay gone across both refreshes.
    assert not any("truncated" in (m.get("content") or "") for m in second.messages)
    # Each new origin row arrived exactly once.
    assert _contents(second.messages).count("third (new)") == 1
    assert _contents(second.messages).count("fourth (new)") == 1


def test_repeated_marked_refresh_is_idempotent_without_new_origin_rows(
    tmp_path, monkeypatch,
):
    """#9369 review: a marked refresh with no newer origin rows is a no-op —
    it must not duplicate rows and must not resurrect truncated rows.
    """
    sid = "claimed-repeat-noop-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    first.save()
    _reload_from_disk()

    # No newer origin rows this time.
    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(second.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(second.messages)


def test_marked_refresh_preserves_divergent_webui_owned_turn(
    tmp_path, monkeypatch,
):
    """#9369 review: the marked refresh must not overwrite a genuinely
    divergent WebUI-owned turn — the protection that
    ``_session_messages_have_prefix`` provides for untruncated copies.
    """
    sid = "claimed-divergent-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    session = _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)
    # A WebUI-owned turn that diverges from the origin transcript.
    session.messages = list(session.messages) + [
        {
            "role": "assistant",
            "content": "webui owned divergence",
            "timestamp": 99.0,
        }
    ]
    session.save()
    _reload_from_disk()

    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    contents = _contents(result.messages)
    assert "webui owned divergence" in contents, contents
    # The divergent WebUI-owned turn is preserved, not overwritten.
    assert contents.index("webui owned divergence") < contents.index("third (new)"), contents


def test_truncate_then_refresh_keeps_new_origin_rows_across_reload(
    tmp_path, monkeypatch,
):
    """#9369: end-to-end through the real truncate helper, the real session
    save/reload and the real refresh — the origin rows added after the
    truncation reach the copy and stay there after a reload.
    """
    sid = "claimed-e2e-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(refreshed.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(refreshed.messages)

    # The refreshed copy persists the new rows and the marker.
    refreshed.save()
    _reload_from_disk()

    reloaded = routes._get_or_materialize_session(sid)
    assert _contents(reloaded.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(reloaded.messages)


def test_truncation_frontier_survives_save_and_reload(tmp_path, monkeypatch):
    """#9369: the row frontier is persisted with the session, so the refresh
    that runs in a later process still knows where the copy stopped.
    """
    sid = "claimed-persist-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    reloaded = routes._get_or_materialize_session(sid)
    assert getattr(reloaded, "truncation_state_db_row_frontier", None) == 4


def test_legacy_count_only_marker_still_blocks_resurrection(
    tmp_path, monkeypatch,
):
    """#9369: a sidecar written before the frontier field existed carries only
    the legacy row COUNT marker.  It must still keep the removed rows out
    instead of falling back to the prefix check that resurrects them.
    """
    sid = "claimed-legacy-count-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    # The legacy marker only: the count of origin rows the copy had reached.
    session.truncation_state_db_row_count = 4
    assert getattr(session, "truncation_state_db_row_frontier", None) is None
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(result.messages)


def test_untruncated_divergent_copy_is_not_refreshed(tmp_path, monkeypatch):
    """#9369: the divergence protection for an UNTRUNCATED claimed copy is
    unchanged — a copy that is no longer a prefix of the origin transcript is
    left alone, so a genuinely divergent WebUI-owned turn is never replaced.
    """
    sid = "claimed-divergent-untruncated-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        {"role": "assistant", "content": "webui owned divergence", "timestamp": 9.0},
    ]
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "first",
        "webui owned divergence",
    ], _contents(result.messages)


def test_unmarked_refresh_still_rejects_divergent_webui_turn(
    tmp_path, monkeypatch,
):
    """#9369: without a truncation marker the existing prefix guard remains in
    force — an unmarked copy that diverges from the origin transcript is left
    alone.
    """
    sid = "claimed-unmarked-divergent-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        {"role": "user", "content": "WEBUI OWNED TURN", "timestamp": 4.5},
    ]
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "first",
        "reply first",
        "WEBUI OWNED TURN",
    ], _contents(result.messages)


def test_marked_refresh_survives_an_origin_transcript_that_shrinks(
    tmp_path, monkeypatch,
):
    """#9369: the frontier is an absolute row id, so it stays correct when the
    origin transcript SHRINKS (compression, or a re-stitched continuation).

    A position-based marker would move backwards with the transcript and
    re-admit the rows the user removed; the row id does not.
    """
    sid = "claimed-shrink-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    # First origin addition (rows 5-6).
    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(first.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(first.messages)
    first.save()
    _reload_from_disk()

    # The origin transcript shrinks back to its first four rows.
    origin_rows = origin_rows[:4]
    _install_origin_rows(monkeypatch, origin_rows)

    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    # The removed rows stay gone, and the rows already admitted stay.
    assert _contents(second.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(second.messages)
    assert not any(
        "truncated" in (m.get("content") or "") for m in second.messages
    )


# ---------------------------------------------------------------------------
# Negative controls: bare text resemblance is never proof of row identity.
# A genuinely new origin row must survive even when its text resembles a row
# the copy already holds, and a removed row must not come back even when the
# copy's remaining rows resemble it.
# ---------------------------------------------------------------------------


def test_new_origin_row_resembling_a_held_row_is_still_admitted(
    tmp_path, monkeypatch,
):
    """#9369: a new origin row whose text resembles a row the copy holds must
    still be admitted — text resemblance is not row identity.
    """
    sid = "claimed-resembling-new-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "please deploy the release", 1.0),
    ]
    session.truncation_state_db_row_frontier = 1
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "please deploy the release", 1.0),
        _state_db_row(2, "assistant", "please deploy the release now", 2.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "please deploy the release",
        "please deploy the release now",
    ], _contents(result.messages)


def test_user_prose_resembling_an_older_row_does_not_absorb_the_new_row(
    tmp_path, monkeypatch,
):
    """#9369 negative control: user prose that merely resembles an older row
    must not absorb the genuinely newer origin row.
    """
    sid = "claimed-resembling-prose-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "status of the token budget", 1.0),
    ]
    session.truncation_state_db_row_frontier = 1
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "status of the token budget", 1.0),
        _state_db_row(
            2, "user",
            "status of the token budget and the release branch", 2.0,
        ),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "status of the token budget",
        "status of the token budget and the release branch",
    ], _contents(result.messages)


def test_removed_row_resembling_a_newer_row_is_not_resurrected(
    tmp_path, monkeypatch,
):
    """#9369 negative control on the removal side: a removed origin row must
    not come back, even when the copy's remaining rows resemble it.

    The copy held origin rows 1-4 and the user truncated it to rows 1-2, so
    rows 3-4 are the removed ones.  The origin added row 5 before the
    truncation and rows 6-7 after it: row 5 was beyond the frontier the copy
    had reached and must arrive, rows 3-4 must not.
    """
    sid = "claimed-resembling-removed-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "removed turn", 3.0),
        _state_db_row(4, "assistant", "reply removed", 4.0),
        _state_db_row(5, "user", "brand new turn", 5.0),
    ]
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    # The copy held rows 1-4; the origin had already added row 5.
    session.messages = [dict(row) for row in origin_rows[:4]]
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        lambda _sid, *, profile=None: len(origin_rows),
    )
    _install_origin_reader(monkeypatch, origin_rows)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    # The origin adds two more rows after the truncation.
    origin_rows = origin_rows + [
        _state_db_row(6, "assistant", "reply brand new", 6.0),
        _state_db_row(7, "user", "newest turn", 7.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    contents = _contents(result.messages)
    assert contents == [
        "first",
        "reply first",
        "brand new turn",
        "reply brand new",
        "newest turn",
    ], contents
    assert "removed turn" not in contents
    assert "reply removed" not in contents


# ---------------------------------------------------------------------------
# Maintainer review (2026-12-27): a SECOND truncation on the same claimed copy
# must not move the frontier backwards.  The copy has already been shortened,
# so its own max row id is lower than the frontier the first cut recorded;
# replacing the marker with that lower value lets the first cut's removed
# rows resurrect on the next refresh.
# ---------------------------------------------------------------------------


def test_second_truncation_to_zero_keeps_prior_frontier(
    tmp_path, monkeypatch,
):
    """#9369 second cut: clearing the already-truncated copy must preserve the
    frontier the first cut recorded, not re-derive it from the now-empty copy.
    Refreshing with no origin addition must leave the copy empty.
    """
    sid = "claimed-twocut-zero-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    # Second cut on the SAME claimed copy: clear it to zero rows.  The origin
    # has added nothing between the two cuts.
    _reload_from_disk()
    second_cut = routes._get_or_materialize_session(sid)
    assert second_cut.truncation_state_db_row_frontier == 4
    _truncate(second_cut, 0)
    second_cut.save()
    _reload_from_disk()

    reloaded = routes._get_or_materialize_session(sid)
    assert reloaded.truncation_state_db_row_frontier == 4

    _install_origin_rows(monkeypatch, origin_rows)
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert result.messages == [], _contents(result.messages)


def test_second_truncation_to_one_keeps_prior_frontier(
    tmp_path, monkeypatch,
):
    """#9369 second cut: truncating the shortened copy again to one row keeps
    the higher first-cut frontier, so the next refresh does not resurrect the
    rows removed by the FIRST cut (rows 2-4).
    """
    sid = "claimed-twocut-one-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    _reload_from_disk()
    second_cut = routes._get_or_materialize_session(sid)
    _truncate(second_cut, 1)
    second_cut.save()
    _reload_from_disk()

    assert (
        routes._get_or_materialize_session(
            sid
        ).truncation_state_db_row_frontier
        == 4
    )

    _install_origin_rows(monkeypatch, origin_rows)
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == ["first"], _contents(result.messages)


def test_second_truncation_still_admits_genuinely_new_origin_rows(
    tmp_path, monkeypatch,
):
    """#9369 second cut control: preserving the frontier must not swallow the
    origin rows the origin adds AFTER the second cut.
    """
    sid = "claimed-twocut-new-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    _reload_from_disk()
    second_cut = routes._get_or_materialize_session(sid)
    _truncate(second_cut, 1)
    second_cut.save()
    _reload_from_disk()

    # The origin adds new rows after the second cut.
    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "first",
        "third (new)",
        "reply third (new)",
    ], _contents(result.messages)
    assert not any(
        "truncated" in (m.get("content") or "") for m in result.messages
    )


# ---------------------------------------------------------------------------
# Greptile review (2026-12-27): the default CLI projection historically
# stamped only native-image/api_content rows.  A frontier derived from the
# maximum stamped id could therefore name an EARLIER row than the copy had
# actually consumed, and a legacy count translated on refresh was never saved.
# ---------------------------------------------------------------------------


def test_truncation_with_partial_row_identity_matches_origin_frontier(
    tmp_path, monkeypatch,
):
    """P1: only row 1 has an id on the default-reader copy.

    Truncation must match the copy against the identity-bearing origin rather
    than recording row 1 as the frontier.  Rows 2-4 were already consumed even
    though the default projection did not stamp them, so the derived frontier
    is row id 4 and the next refresh admits only rows 5-6.
    """
    sid = "claimed-partial-id-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second (truncated)", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second (truncated)", "timestamp": 4.0},
    ]
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _install_origin_reader(monkeypatch, origin_rows)
    monkeypatch.setattr(
        "api.session_ops._state_db_row_count_for_session",
        lambda _sid, *, profile=None: 4,
    )

    _truncate(session, 2)
    assert session.truncation_state_db_row_frontier == 4
    assert session.truncation_state_db_row_count == 4
    session.save()
    _reload_from_disk()

    origin_rows.extend([
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ])
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(result.messages)
    assert result.truncation_state_db_row_frontier == 4


def test_legacy_count_translation_persists_frontier_across_refreshes(
    tmp_path, monkeypatch,
):
    """P2: a count-only sidecar must save the frontier it translates.

    Otherwise the refresh advances the count to 6 but leaves the frontier
    unset.  When the origin is re-stitched as [1, 2, 5, 6, 7, 8], translating
    position 6 again yields row id 8 and swallows the genuinely new rows 7-8.
    """
    sid = "claimed-legacy-persist-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
    ]
    session.truncation_state_db_row_count = 4
    session.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(first.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ], _contents(first.messages)
    assert first.truncation_state_db_row_count == 6
    assert first.truncation_state_db_row_frontier == 4
    first.save()
    _reload_from_disk()

    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
        _state_db_row(7, "user", "fourth (new)", 7.0),
        _state_db_row(8, "assistant", "reply fourth (new)", 8.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    second = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(second.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
        "fourth (new)",
        "reply fourth (new)",
    ], _contents(second.messages)


def test_marked_refresh_with_no_identity_match_fails_closed(
    tmp_path, monkeypatch,
):
    """P4: an unknown boundary must not become ``len(copy)``.

    With a persisted frontier but no row-id/content match between the copy and
    origin, identity-less origin rows cannot be proven new.  The refresh keeps
    the copy unchanged instead of admitting removed rows by position.
    """
    sid = "claimed-no-match-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = [
        {"role": "user", "content": "webui owned", "timestamp": 99.0},
    ]
    session.truncation_state_db_row_frontier = 4
    session.truncation_state_db_row_count = None
    session.save()
    _reload_from_disk()

    origin_rows = [
        {"role": "user", "content": "removed one", "timestamp": 1.0},
        {"role": "assistant", "content": "removed two", "timestamp": 2.0},
        {"role": "user", "content": "unverified new", "timestamp": 3.0},
    ]
    _install_origin_rows(monkeypatch, origin_rows)

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)

    assert _contents(result.messages) == ["webui owned"], _contents(result.messages)
    assert routes._admitted_origin_row_count(result.messages, origin_rows) is None


def test_second_cut_after_refresh_with_webui_tail_advances_frontier(
    tmp_path, monkeypatch,
):
    """Greptile follow-up: a WebUI-owned tail must not hide absorbed rows.

    The first cut records frontier 4; refresh admits rows 5-6; WebUI then
    appends an identity-less turn.  Cutting back to rows 1-2 must advance the
    frontier to 6, otherwise the next refresh restores rows 5-6.
    """
    sid = "claimed-webui-tail-second-cut-9369"
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second (truncated)", 3.0),
        _state_db_row(4, "assistant", "reply second (truncated)", 4.0),
    ]
    _claim_and_truncate(tmp_path, monkeypatch, sid, origin_rows, 2)

    origin_rows = origin_rows + [
        _state_db_row(5, "user", "third (new)", 5.0),
        _state_db_row(6, "assistant", "reply third (new)", 6.0),
    ]
    _install_origin_rows(monkeypatch, origin_rows)
    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(refreshed.messages) == [
        "first",
        "reply first",
        "third (new)",
        "reply third (new)",
    ]
    assert refreshed.truncation_state_db_row_frontier == 4
    assert refreshed.truncation_state_db_row_count == 6

    refreshed.messages = list(refreshed.messages) + [
        {"role": "user", "content": "webui owned tail", "timestamp": 99.0},
    ]
    refreshed.save()
    _reload_from_disk()

    second_cut = routes._get_or_materialize_session(sid)
    _truncate(second_cut, 2)
    assert second_cut.truncation_state_db_row_frontier == 6
    second_cut.save()
    _reload_from_disk()

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == ["first", "reply first"], _contents(result.messages)


def test_public_share_snapshot_respects_truncation_frontier(tmp_path, monkeypatch):
    """A cleared claimed copy must not snapshot removed origin rows."""
    sid = "claimed-share-truncated-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    origin_rows = [
        _state_db_row(1, "user", "removed first", 1.0),
        _state_db_row(2, "assistant", "removed reply", 2.0),
        _state_db_row(3, "user", "new", 3.0),
        _state_db_row(4, "assistant", "new reply", 4.0),
    ]
    reads = []

    def _reader(_sid, *, profile=None, include_row_identity=False):
        reads.append(include_row_identity)
        return [dict(row) for row in origin_rows]

    monkeypatch.setattr(routes, "get_cli_session_messages", _reader)
    monkeypatch.setattr(models, "get_cli_session_messages", _reader)
    session.messages = []
    session.truncation_state_db_row_frontier = 2
    session.truncation_state_db_row_count = 2

    snapshot = routes._share_snapshot_messages_for_session(session)

    assert _contents(snapshot) == ["new", "new reply"]
    assert reads == [True]
    assert session.messages == []
    assert session.truncation_state_db_row_frontier == 2
    assert session.truncation_state_db_row_count == 2


def test_retry_records_cli_frontier_and_refresh_keeps_removed_rows_out(
    tmp_path, monkeypatch,
):
    """Retry is a transcript shrink too; it must persist the CLI frontier."""
    from api.session_ops import retry_last

    sid = "claimed-retry-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]
    session.messages = [dict(row) for row in origin_rows]
    session.save()
    _install_origin_reader(monkeypatch, origin_rows)
    monkeypatch.setattr(
        "api.session_ops._get_session_agent_lock",
        lambda _sid: contextlib.nullcontext(),
    )

    result = retry_last(sid)
    assert result["last_user_text"] == "second"
    _reload_from_disk()

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(refreshed.messages) == ["first", "reply first"]
    assert refreshed.truncation_state_db_row_frontier == 4
    assert refreshed.truncation_state_db_row_count == 4


def test_undo_records_cli_frontier_and_refresh_keeps_removed_rows_out(
    tmp_path, monkeypatch,
):
    """Undo must leave the same durable boundary as truncate/retry."""
    from api.session_ops import undo_last

    sid = "claimed-undo-9369"
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    origin_rows = [
        _state_db_row(1, "user", "first", 1.0),
        _state_db_row(2, "assistant", "reply first", 2.0),
        _state_db_row(3, "user", "second", 3.0),
        _state_db_row(4, "assistant", "reply second", 4.0),
    ]
    session.messages = [dict(row) for row in origin_rows]
    session.save()
    _install_origin_reader(monkeypatch, origin_rows)
    monkeypatch.setattr(
        "api.session_ops._get_session_agent_lock",
        lambda _sid: contextlib.nullcontext(),
    )

    result = undo_last(sid)
    assert result["removed_count"] == 2
    _reload_from_disk()

    refreshed = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(refreshed.messages) == ["first", "reply first"]
    assert refreshed.truncation_state_db_row_frontier == 4
    assert refreshed.truncation_state_db_row_count == 4


def test_routes_identity_reader_delegates_to_shared_fallback(monkeypatch):
    """Route refresh must extend the shared reader, not duplicate its fallback."""
    import api.session_ops as session_ops

    calls = []

    def _shared(sid, *, profile=None, reader=None):
        calls.append((sid, profile, reader))
        return []

    monkeypatch.setattr(
        session_ops,
        "_read_cli_session_messages_with_row_identity",
        _shared,
    )
    monkeypatch.setattr(routes, "get_cli_session_messages", lambda *_a, **_kw: [])

    assert routes._read_cli_session_messages_with_row_identity("sid", profile="p") == []
    assert calls == [("sid", "p", routes.get_cli_session_messages)]


def test_shared_identity_reader_keeps_fallback_and_error_semantics(monkeypatch):
    """The shared reader owns TypeError fallback; callers keep error policy."""
    import api.session_ops as session_ops

    calls = []

    def _legacy_reader(_sid, *, profile=None, include_row_identity=False):
        calls.append(include_row_identity)
        if include_row_identity:
            raise TypeError("unsupported keyword")
        return [{"role": "user", "content": "plain"}]

    assert session_ops._read_cli_session_messages_with_row_identity(
        "sid", reader=_legacy_reader,
    ) == [{"role": "user", "content": "plain"}]
    assert calls == [True, False]

    def _failing_reader(*_args, **_kwargs):
        raise RuntimeError("read failed")

    try:
        session_ops._read_cli_session_messages_with_row_identity(
            "sid", reader=_failing_reader,
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("shared reader must propagate non-TypeError failures")

    monkeypatch.setattr(models, "get_cli_session_messages", _failing_reader)
    assert session_ops._state_db_rows_for_session("sid") is None


# ---------------------------------------------------------------------------
# Gate certification (2026-12-31): the boundary recording and the WebUI-owned
# row claim must hold through the PRODUCTION state.db reader, not only through
# a substituted reader.  These fixtures build a real sqlite state.db and drive
# the real get_cli_session_messages projection.
# ---------------------------------------------------------------------------


def _create_real_state_db(tmp_path, monkeypatch, sid, rows):
    """Create a real state.db and point the production reader at it."""
    db_path = tmp_path / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY, source TEXT, title TEXT, model TEXT, cwd TEXT,
            started_at REAL, ended_at REAL, end_reason TEXT,
            parent_session_id TEXT, message_count INTEGER
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT, role TEXT, content TEXT, timestamp REAL,
            tool_call_id TEXT, tool_calls TEXT, tool_name TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO sessions (id, source, title, model, cwd, started_at, message_count)"
        " VALUES (?,?,?,?,?,?,?)",
        (sid, "tui", "claimed", "test-model", str(tmp_path), 1.0, len(rows)),
    )
    for row in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
            (sid, row["role"], row["content"], row["timestamp"]),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr(models, "_get_profile_home", lambda profile: tmp_path)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: db_path)
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    return db_path


def _append_real_state_db_rows(db_path, sid, rows):
    conn = sqlite3.connect(str(db_path))
    for row in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
            (sid, row["role"], row["content"], row["timestamp"]),
        )
    conn.commit()
    conn.close()


def _claim_through_production_reader(tmp_path, monkeypatch, sid):
    """Seed a claimed sidecar whose rows came from the real reader."""
    from api.session_ops import _read_cli_session_messages_with_row_identity

    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    session.messages = _read_cli_session_messages_with_row_identity(
        sid, profile="default",
    )
    return session


def _append_webui_turn(sid, content, timestamp):
    session = models.get_session(sid)
    session.messages = list(session.messages) + [
        {"role": "user", "content": content, "timestamp": timestamp},
    ]
    session.save()
    _reload_from_disk()


def test_production_reader_records_frontier_and_admits_new_rows(
    tmp_path, monkeypatch,
):
    """Gate: the frontier must be recorded from the real state.db reader."""
    sid = "prod-frontier-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    assert [m.get("_state_db_row_id") for m in session.messages] == [1, 2, 3, 4]

    _truncate(session, 2)
    assert session.truncation_state_db_row_frontier == 4
    assert session.truncation_state_db_row_count == 4
    assert _contents(session.messages) == ["first", "reply first"]
    session.save()
    _reload_from_disk()

    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "third", "timestamp": 5.0},
        {"role": "assistant", "content": "reply third", "timestamp": 6.0},
    ])
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == [
        "first", "reply first", "third", "reply third",
    ], _contents(result.messages)


def test_production_reader_webui_turn_after_truncate_not_duplicated(
    tmp_path, monkeypatch,
):
    """Gate: a WebUI-owned turn the origin also holds must not duplicate.

    The sidecar row WebUI wrote carries no durable row id; the origin row the
    agent stores for the same turn does.  A refresh must recognize them as the
    same logical turn instead of appending a second copy.
    """
    sid = "prod-webui-turn-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    _append_webui_turn(sid, "hello", 5.0)
    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": f"[Workspace::v1: {tmp_path}]\nhello", "timestamp": 5.0},
    ])

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == [
        "first", "reply first", "hello",
    ], _contents(result.messages)


def test_production_reader_webui_turn_timestamp_drift_not_duplicated(
    tmp_path, monkeypatch,
):
    """Gate: copy/agent clocks differ; the same turn still must not duplicate."""
    sid = "prod-webui-turn-ts-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    _append_webui_turn(sid, "hello", 5.9)
    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "hello", "timestamp": 5.0},
    ])

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == [
        "first", "reply first", "hello",
    ], _contents(result.messages)


def test_production_reader_repeated_truncation_advances_frontier(
    tmp_path, monkeypatch,
):
    """Gate: a second cut after a refresh must not resurrect removed rows."""
    sid = "prod-repeated-cut-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "third", "timestamp": 5.0},
        {"role": "assistant", "content": "reply third", "timestamp": 6.0},
    ])
    first = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(first.messages) == [
        "first", "reply first", "third", "reply third",
    ], _contents(first.messages)
    first.save()
    _reload_from_disk()

    second_cut = models.get_session(sid)
    _truncate(second_cut, 2)
    assert second_cut.truncation_state_db_row_frontier == 6
    second_cut.save()
    _reload_from_disk()

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == ["first", "reply first"], _contents(result.messages)


def test_production_reader_legacy_count_marker_blocks_resurrection(
    tmp_path, monkeypatch,
):
    """Gate: a legacy count-only sidecar still blocks resurrection."""
    sid = "prod-legacy-count-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session, _ = _seed_claimed_session(tmp_path, monkeypatch, sid)
    from api.session_ops import _read_cli_session_messages_with_row_identity

    session.messages = _read_cli_session_messages_with_row_identity(
        sid, profile="default",
    )[:2]
    session.truncation_state_db_row_count = 4
    assert getattr(session, "truncation_state_db_row_frontier", None) is None
    session.save()
    _reload_from_disk()

    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "third", "timestamp": 5.0},
        {"role": "assistant", "content": "reply third", "timestamp": 6.0},
    ])
    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == [
        "first", "reply first", "third", "reply third",
    ], _contents(result.messages)


def test_production_reader_enriches_held_rows_with_origin_tool_metadata(
    tmp_path, monkeypatch,
):
    """Gate: a held copy row whose origin later gains tool metadata is enriched.

    The marked refresh path never reached the unmarked
    ``_is_cli_tool_metadata_enrichment`` branch, so a refreshed tool card could
    stay empty.  The held row keeps its position and identity; only the missing
    tool metadata is backfilled from the origin row with the same durable id.
    """
    sid = "prod-enrich-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE messages SET tool_calls = ? WHERE session_id = ? AND id = 2",
        ('[{"id": "call_1", "function": {"name": "search"}}]', sid),
    )
    conn.commit()
    conn.close()

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    contents = _contents(result.messages)
    assert contents == ["first", "reply first"], contents
    assistant_rows = [m for m in result.messages if m["role"] == "assistant"]
    assert assistant_rows[0].get("tool_calls") == [
        {"id": "call_1", "function": {"name": "search"}},
    ]
    assert assistant_rows[0].get("_state_db_row_id") == 2


def test_production_reader_enrichment_does_not_touch_unrelated_rows(
    tmp_path, monkeypatch,
):
    """Gate: metadata backfill must not overwrite copy-owned visible content."""
    sid = "prod-enrich-mismatch-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    # Same durable row id but the copy's visible content is authoritative.
    copy_session = models.get_session(sid)
    copy_session.messages = list(copy_session.messages)
    copy_session.messages[1] = {
        **copy_session.messages[1], "content": "copy-owned wording",
    }
    copy_session.save()
    _reload_from_disk()

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE messages SET tool_calls = ? WHERE session_id = ? AND id = 2",
        ('[{"id": "call_1", "function": {"name": "search"}}]', sid),
    )
    conn.commit()
    conn.close()

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assistant_rows = [m for m in result.messages if m["role"] == "assistant"]
    assert assistant_rows[0].get("content") == "copy-owned wording"
    assert assistant_rows[0].get("tool_calls") is None


def test_production_reader_unmirrored_webui_repeat_does_not_swallow_tui_prompt(
    tmp_path, monkeypatch,
):
    """Greptile P2: a separate TUI 'continue' with widely separated timestamp
    must not be claimed by an earlier id-less WebUI 'continue'.

    The copy's WebUI-owned prompt has no durable row id and no origin mirror
    yet (e.g. interrupted before state.db write). A later TUI prompt with the
    same text has a new durable row id and its own reply. Content-only ordered
    matching without a timestamp proximity guard claims the TUI prompt's row
    id as already held, dropping the prompt while appending its reply.
    """
    sid = "prod-repeat-continue-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    _append_webui_turn(sid, "continue", 100.0)
    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "continue", "timestamp": 500.0},
        {"role": "assistant", "content": "tui reply", "timestamp": 501.0},
    ])

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    contents = _contents(result.messages)
    assert contents == [
        "first", "reply first", "continue", "continue", "tui reply",
    ], contents
    assert [m.get("_state_db_row_id") for m in result.messages] == [
        1, 2, None, 5, 6,
    ]


def test_production_reader_close_webui_repeat_still_claims_origin_mirror(
    tmp_path, monkeypatch,
):
    """Control: a WebUI turn and its origin mirror written seconds apart still
    match by content identity within the timestamp window (no duplicate).
    """
    sid = "prod-close-repeat-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "first", "timestamp": 1.0},
        {"role": "assistant", "content": "reply first", "timestamp": 2.0},
        {"role": "user", "content": "second", "timestamp": 3.0},
        {"role": "assistant", "content": "reply second", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 2)
    session.save()
    _reload_from_disk()

    _append_webui_turn(sid, "continue", 100.0)
    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "continue", "timestamp": 130.0},
        {"role": "assistant", "content": "webui reply", "timestamp": 131.0},
    ])

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == [
        "first", "reply first", "continue", "webui reply",
    ], _contents(result.messages)


def test_matcher_missing_timestamp_or_durable_id_rules():
    """Unit pins for the content-claim timestamp guard: one-sided missing or
    invalid timestamps fail closed for id-less rows, while durable row-id
    matches stay authoritative (both-missing NULL case pinned separately).
    """
    from api.models import _match_copy_rows_to_origin_rows

    # Missing copy timestamp -> no content claim on the id-less origin row.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue"}],
        [{"role": "user", "content": "continue", "timestamp": 100.0, "_state_db_row_id": 5}],
    ) == []
    # Missing origin timestamp -> no content claim either.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0}],
        [{"role": "user", "content": "continue", "_state_db_row_id": 5}],
    ) == []
    # Window boundary: 120s delta matches, 121s does not.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0}],
        [{"role": "user", "content": "continue", "timestamp": 220.0, "_state_db_row_id": 5}],
    ) == [(0, '5')]
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0}],
        [{"role": "user", "content": "continue", "timestamp": 221.0, "_state_db_row_id": 5}],
    ) == []
    # Durable row id wins even across a large timestamp delta.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "first", "timestamp": 1.0, "_state_db_row_id": 2}],
        [{"role": "user", "content": "first", "timestamp": 999.0, "_state_db_row_id": 2}],
    ) == [(0, '2')]


def test_production_reader_null_timestamp_removed_tail_row_not_resurrected(
    tmp_path, monkeypatch,
):
    """Greptile P2: an origin row with timestamp=NULL that the historical copy
    projection held without a durable row id must still be counted when the
    truncation frontier is recorded.

    Otherwise the frontier stops at the preceding row, and once the tail row is
    cut away the marked refresh sees its durable id above the frontier and
    resurrects the deleted row as "new".
    """
    sid = "prod-null-ts-removed-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "keep me", "timestamp": 100.0},
        {"role": "assistant", "content": "null ts tail reply", "timestamp": None},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    # Simulate an older claimed sidecar whose plain projection omitted durable ids.
    session.messages = [
        {k: v for k, v in row.items() if k != "_state_db_row_id"}
        for row in session.messages
    ]
    session.save()
    _reload_from_disk()

    session = models.get_session(sid)
    _truncate(session, 1)
    session.save()
    _reload_from_disk()

    _append_real_state_db_rows(db_path, sid, [
        {"role": "user", "content": "brand new after cut", "timestamp": 200.0},
    ])

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == ["keep me", "brand new after cut"], (
        _contents(result.messages)
    )


def test_matcher_null_timestamp_matches_only_when_both_sides_missing():
    """A timestamp-less row may content-match another timestamp-less row, but
    never a timestamped origin row (which could be a separate later TUI turn).
    """
    from api.models import _match_copy_rows_to_origin_rows

    # Both timestamps missing -> exact content identity may match.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "legacy"}],
        [{"role": "user", "content": "legacy", "_state_db_row_id": 5}],
    ) == [(0, '5')]
    # Copy missing timestamp, origin has one (e.g. later TUI repeat) -> no match.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue"}],
        [{"role": "user", "content": "continue", "timestamp": 500.0, "_state_db_row_id": 5}],
    ) == []
    # Copy has timestamp, origin missing -> no match.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "legacy", "timestamp": 100.0}],
        [{"role": "user", "content": "legacy", "_state_db_row_id": 5}],
    ) == []


def test_matcher_invalid_row_id_aliases_fail_closed():
    """Greptile P2: contradictory or malformed state.db id aliases are invalid
    provenance, not missing provenance — neither side may fall back to content
    matching to claim an origin row id.
    """
    from api.models import _match_copy_rows_to_origin_rows

    origin = [
        {"role": "user", "content": "continue", "timestamp": 100.0, "_state_db_row_id": 7},
    ]
    # Contradictory aliases on the copy row.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0,
          "_state_db_row_id": 7, "_row_id": 8}],
        origin,
    ) == []
    # Malformed alias on the copy row.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0,
          "_state_db_row_id": "not-a-number"}],
        origin,
    ) == []
    # Invalid alias on the origin row cannot be matched onto either.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0}],
        [{"role": "user", "content": "continue", "timestamp": 100.0,
          "_state_db_row_id": 7, "_db_row_id": 9}],
    ) == []
    # Valid durable ids still match normally.
    assert _match_copy_rows_to_origin_rows(
        [{"role": "user", "content": "continue", "timestamp": 100.0,
          "_state_db_row_id": 7, "_row_id": "7"}],
        origin,
    ) == [(0, '7')]


def test_production_reader_enrichment_backfills_missing_tool_call_id_and_name(
    tmp_path, monkeypatch,
):
    """Greptile P2 (5109995537): a held tool row missing tool_call_id / tool_name
    must still match its origin row (same durable id + visible content) so the
    later-arriving tool metadata can backfill those very fields (#1772).
    """
    sid = "prod-enrich-tool-ids-9369"
    db_path = _create_real_state_db(tmp_path, monkeypatch, sid, [
        {"role": "user", "content": "run search", "timestamp": 1.0},
        {"role": "assistant", "content": "calling", "timestamp": 2.0},
        {"role": "tool", "content": "result body", "timestamp": 3.0},
        {"role": "user", "content": "after cut", "timestamp": 4.0},
    ])
    session = _claim_through_production_reader(tmp_path, monkeypatch, sid)
    _truncate(session, 3)
    session.save()
    _reload_from_disk()

    # Origin later gains the tool metadata on row 3.
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "UPDATE messages SET tool_call_id = ?, tool_name = ? WHERE session_id = ? AND id = 3",
        ("call_abc", "web_search", sid),
    )
    conn.commit()
    conn.close()

    result = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result.messages) == ["run search", "calling", "result body"]
    tool_rows = [m for m in result.messages if m["role"] == "tool"]
    assert len(tool_rows) == 1
    assert tool_rows[0].get("tool_call_id") == "call_abc"
    assert tool_rows[0].get("tool_name") == "web_search"
    assert tool_rows[0].get("_state_db_row_id") == 3

    # Second refresh is idempotent: no duplicate row, values stable.
    _reload_from_disk()
    result2 = routes._get_or_materialize_session(sid, refresh_cli_messages=True)
    assert _contents(result2.messages) == ["run search", "calling", "result body"]


def test_enrichment_keeps_copy_owned_tool_fields_and_requires_same_content():
    """Controls: enrichment never overwrites a field the copy already holds,
    and never enriches a row whose visible content differs from the origin.
    """
    kept = [
        {
            "role": "tool", "content": "result body", "timestamp": 3.0,
            "_state_db_row_id": 3, "tool_name": "copy_tool",
        },
        {
            "role": "tool", "content": "different body", "timestamp": 4.0,
            "_state_db_row_id": 4,
        },
    ]
    origin = [
        {
            "role": "tool", "content": "result body", "timestamp": 3.0,
            "_state_db_row_id": 3, "tool_call_id": "call_abc", "tool_name": "origin_tool",
        },
        {
            "role": "tool", "content": "origin body", "timestamp": 4.0,
            "_state_db_row_id": 4, "tool_call_id": "call_def", "tool_name": "other_tool",
        },
    ]
    enriched = routes._enrich_held_copy_rows_with_origin_tool_metadata(kept, origin)
    # Missing tool_call_id backfilled; existing tool_name kept.
    assert enriched[0]["tool_call_id"] == "call_abc"
    assert enriched[0]["tool_name"] == "copy_tool"
    # Divergent visible content -> no enrichment at all.
    assert "tool_call_id" not in enriched[1]
    assert "tool_name" not in enriched[1]
    # Original copy dicts are not mutated in place.
    assert "tool_call_id" not in kept[0]
