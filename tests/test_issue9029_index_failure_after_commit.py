"""Regression coverage for the #9273 commit boundary between sidecar and index.

``Session._save_locked()`` replaces the session sidecar (the commit point) and
then writes the derived sidebar index ``_index.json`` under the same
publication lock. ``retry_last`` / ``undo_last`` / the truncate route shrink the
cached object and persist it through ``api.session_ops.save_intentional_shrink``
with the same contract: the shrink is published only once its save landed, and
a save that did not land is rolled back in memory.

When the sidecar replace succeeded but the derived index write failed (for
example the disk is full when ``_index.json`` is replaced, on both the targeted
fast path and the full rebuild), ``save()`` raises after the shorter transcript
is already the authoritative file on disk. The helper used to treat that like a
pre-commit failure: it restored the longer transcript in memory and the
operation reported an error, while the sidecar held the shorter copy. The warm
cache then served the removed turns and the next reader wrote them back to disk.

The sidecar replace is the commit point (#8253 review): a failure in the derived
index after it must not roll memory back to a transcript the file no longer
holds. Memory, the warm cache, the cold load and the next reader must all agree
with the committed transcript. A pre-commit failure keeps the existing rollback.
"""

from __future__ import annotations

import json
import logging
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

import api.models as models
from api.models import SESSIONS, Session
from api.session_ops import retry_last, undo_last

Q1 = "q1"
A1 = "a1"
Q2 = "q2"
A2 = "a2"
FULL = [Q1, A1, Q2, A2]
SHRUNK = [Q1, A1]


def _msg(role: str, content: str, ts: float, mid: str) -> dict:
    return {"id": mid, "role": role, "content": content, "timestamp": ts}


def _history() -> list[dict]:
    """q1, a1, q2, a2 — a disposable four-message session."""
    return [
        _msg("user", Q1, 1.0, "u1"),
        _msg("assistant", A1, 2.0, "a1"),
        _msg("user", Q2, 3.0, "u2"),
        _msg("assistant", A2, 4.0, "a2"),
    ]


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_sync_sidecar_from_state_db_if_newer", lambda _s: False)
    monkeypatch.setattr(models, "_repair_stale_pending", lambda _s: False)
    monkeypatch.setattr(models, "_session_has_pending_journal_retry", lambda _s: False)
    SESSIONS.clear()
    yield session_dir
    SESSIONS.clear()


def _seed_and_cache(session_dir: Path, sid: str) -> Session:
    seed = Session(
        session_id=sid,
        title="issue 9029 index failure",
        workspace=str(session_dir.parent),
        messages=_history(),
        context_messages=_history(),
    )
    seed.save()
    SESSIONS.clear()
    cached = models.get_session(sid)  # cold load; 4 messages
    assert len(cached.messages) == 4
    return cached


def _contents(session_dir: Path, sid: str) -> list[str]:
    payload = json.loads((session_dir / f"{sid}.json").read_text(encoding="utf-8"))
    return [row.get("content") for row in payload["messages"]]


def _fail_index_replaces(monkeypatch):
    """Make every replacement of the derived index fail like a full disk.

    The targeted fast path and the full rebuild both publish ``_index.json``
    through ``_safe_replace``; the session sidecar itself is a different path
    name, so its replace still succeeds and remains the commit point.
    """
    real_replace = models._safe_replace
    state = {"attempts": 0, "real": real_replace}

    def replace(src, dst, *args, **kwargs):
        if Path(dst).name == "_index.json":
            state["attempts"] += 1
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(models, "_safe_replace", replace)
    return state


@pytest.mark.parametrize("operation", [retry_last, undo_last], ids=["retry", "undo"])
def test_index_failure_after_sidecar_commit_keeps_memory_and_disk_aligned(
    tmp_path, monkeypatch, caplog, operation
):
    session_dir = tmp_path / "sessions"
    sid = f"issue9029-index-after-commit-{operation.__name__}"
    cached = _seed_and_cache(session_dir, sid)
    failure = _fail_index_replaces(monkeypatch)

    with caplog.at_level(logging.WARNING):
        result = operation(sid)

    assert failure["attempts"] >= 1, "the index write never reached the failing replace"
    assert result["removed_count"] == 2

    # The authoritative sidecar holds the committed shrink...
    assert _contents(session_dir, sid) == SHRUNK
    # ...and the cached object agrees with it: no in-memory rollback after the
    # sidecar replace (the commit point) committed the shorter transcript.
    assert [row["content"] for row in cached.messages] == SHRUNK
    assert getattr(cached, "_intentional_shrink_pending_count", None) is None
    assert models._cached_session_lags_disk(cached) is False

    # A cold load reads the same committed transcript.
    cold = Session.load(sid)
    assert [row["content"] for row in cold.messages] == SHRUNK

    # The next full read is a cache hit that still sees the shrink.
    served = models.get_session(sid)
    assert [row["content"] for row in served.messages] == SHRUNK

    # Persisting the object the next reader got (as chat/start does) must not
    # put the removed turns back on disk. The index outage is lifted for this
    # later save: Session.save() itself still raises an index failure for other
    # callers (pinned by tests/test_issue7193_eager_start_rollback.py), and the
    # shrink's committed transcript must survive the next ordinary save.
    monkeypatch.setattr(models, "_safe_replace", failure["real"])
    served.save()
    assert _contents(session_dir, sid) == SHRUNK
    assert any("index" in record.getMessage().lower() for record in caplog.records)


def test_sidecar_replace_failure_before_commit_still_rolls_back(tmp_path, monkeypatch):
    """Control: a failure before the commit keeps the existing rollback."""
    session_dir = tmp_path / "sessions"
    sid = "issue9029-pre-commit-control"
    cached = _seed_and_cache(session_dir, sid)
    real_replace = models._replace_session_sidecar
    state = {"attempts": 0}

    def replace(tmp, path, session_id):
        if session_id == sid and state["attempts"] == 0:
            state["attempts"] += 1
            raise OSError(28, "No space left on device")
        return real_replace(tmp, path, session_id)

    monkeypatch.setattr(models, "_replace_session_sidecar", replace)

    with pytest.raises(OSError):
        retry_last(sid)

    assert state["attempts"] == 1
    assert _contents(session_dir, sid) == FULL
    assert [row["content"] for row in cached.messages] == FULL
    assert getattr(cached, "_intentional_shrink_pending_count", None) is None


def _post_route(monkeypatch, path: str, payload: dict) -> dict:
    """Drive the real POST handler for ``path`` and capture its response."""
    import api.routes as routes

    body_bytes = json.dumps(payload).encode()
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr("api.config._evict_session_agent", lambda _sid: None)
    captured: dict = {}

    def fake_j(handler, response_payload, status=200, extra_headers=None):
        captured["payload"] = response_payload
        captured["status"] = status

    monkeypatch.setattr(routes, "j", fake_j)
    handler = SimpleNamespace(
        headers={"Content-Length": str(len(body_bytes))}, rfile=BytesIO(body_bytes)
    )
    try:
        routes.handle_post(handler, SimpleNamespace(path=path))
    except BaseException as exc:  # surfaced to the assertions below
        captured["error"] = exc
    return captured


def test_truncate_route_index_failure_after_commit_reports_the_committed_shrink(
    tmp_path, monkeypatch
):
    session_dir = tmp_path / "sessions"
    sid = "issue9029-truncate-index-after-commit"
    cached = _seed_and_cache(session_dir, sid)
    failure = _fail_index_replaces(monkeypatch)

    captured = _post_route(
        monkeypatch, "/api/session/truncate", {"session_id": sid, "keep_count": 2}
    )

    assert "error" not in captured, captured.get("error")
    assert failure["attempts"] >= 1
    assert captured["payload"].get("ok") is True
    assert [row["content"] for row in cached.messages] == SHRUNK
    assert captured["payload"]["session"]["message_count"] == 2
    assert _contents(session_dir, sid) == SHRUNK
    cold = Session.load(sid)
    assert [row["content"] for row in cold.messages] == SHRUNK
