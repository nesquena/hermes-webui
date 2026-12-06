"""Pending-shrink marker lifecycle across a regeneration start (#9029).

Maintainer request on #9273 (lead-implementation decision, 2026-12-02): the
existing transaction-restore test covers the rollback of the transcript, but it
never states what happens to the in-memory pending-shrink marker on either
branch. Retained-row regeneration truncates through ``apply_regeneration_plan``
(stamps the marker) and publishes with an ordinary ``Session.save()``; a start
that fails before acceptance restores the whole session snapshot. The marker is
never persisted, so only these two branches decide its outcome:

* success -> the sidecar holds the truncated transcript, so the marker is
  cleared by the save that wrote that generation;
* failure -> the snapshot restore hands back the pre-shrink marker state, so no
  marker survives to make the freshness check prefer a shorter cache over the
  intact sidecar.
"""

from __future__ import annotations

import copy
import json
import queue
import threading

import pytest

import api.models as models
from api.models import Session
from api.session_ops import plan_regeneration

WAIT = 10.0

ROWS = [
    {"role": "user", "content": "prompt", "id": "u1", "timestamp": 1.0},
    {"role": "assistant", "content": "failed answer", "id": "a1", "timestamp": 2.0},
]


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    models.SESSIONS.clear()
    yield session_dir
    models.SESSIONS.clear()


def _session() -> Session:
    return Session(
        session_id="regen9029",
        title="regeneration marker",
        messages=copy.deepcopy(ROWS),
        context_messages=copy.deepcopy(ROWS),
        workspace="C:/workspace",
    )


def _start_locked(session, turn):
    from api import routes

    return routes._start_regeneration_stream_locked(
        session,
        turn=turn,
        workspace="C:/workspace",
        model="model",
        model_provider="provider",
        normalized_model=False,
        diag=None,
        goal_related=False,
        source="webui",
        moa_config=None,
        backend_is_gateway=False,
    )


def _stub_launch(monkeypatch):
    from api import routes
    import api.turn_journal as turn_journal

    monkeypatch.setattr(routes, "register_stream_owner", lambda *_args: None)
    monkeypatch.setattr(routes, "unregister_stream_owner", lambda *_args: None)
    monkeypatch.setattr(routes, "register_session_writeback_owner", lambda *_args: None)
    monkeypatch.setattr(routes, "clear_session_writeback_owner_if_owned", lambda *_args: None)
    monkeypatch.setattr(routes, "create_stream_channel", lambda: queue.Queue())
    monkeypatch.setattr(routes, "set_last_workspace", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        turn_journal,
        "append_turn_journal_event",
        lambda *_args, **_kwargs: {"turn_id": "turn-9029"},
    )

    class FakeThread:
        def __init__(self, *args, **kwargs):
            self.args = args

        def start(self):
            return None

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(routes.threading, "Thread", FakeThread)


def test_accepted_regeneration_clears_the_pending_marker(monkeypatch):
    session = _session()
    session.save(touch_updated_at=False)
    plan = plan_regeneration(session)
    _stub_launch(monkeypatch)

    observed = {}
    real_save = Session.save

    def save(self, *args, **kwargs):
        if self.session_id == session.session_id and "pending" not in observed:
            observed["pending"] = getattr(self, "_intentional_shrink_pending_count", None)
            observed["generation"] = getattr(self, "intentional_shrink_generation", None)
            observed["rows"] = [row.get("content") for row in self.messages]
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(Session, "save", save)

    response = _start_locked(session, plan.turn)
    assert response["session_id"] == session.session_id

    # The shrink was real and published: the marker existed at the write and
    # the write carried the truncated transcript.
    assert observed["pending"] == len(ROWS)
    assert observed["generation"]
    assert observed["rows"][0] == "prompt"
    assert "failed answer" not in observed["rows"]

    # The successful save closed the window; nothing is left for the next GET.
    assert session._intentional_shrink_pending_count is None
    persisted = json.loads(session.path.read_text(encoding="utf-8"))["messages"]
    assert persisted == session.messages
    assert models._cached_session_lags_disk(session) is False

    fetched = models.get_session(session.session_id)
    assert [row.get("content") for row in fetched.messages] == [
        row.get("content") for row in session.messages
    ]


def test_rejected_regeneration_restores_the_marker_with_the_transcript(monkeypatch):
    from api import routes

    session = _session()
    session.save(touch_updated_at=False)
    plan = plan_regeneration(session)
    before = copy.deepcopy(session.__dict__)

    seen = {}

    def fail_start(session_obj, **_kwargs):
        seen["pending"] = getattr(session_obj, "_intentional_shrink_pending_count", None)
        seen["generation"] = getattr(session_obj, "intentional_shrink_generation", None)
        seen["rows"] = [row.get("content") for row in session_obj.messages]
        raise RuntimeError("stream startup failed")

    monkeypatch.setattr(routes, "_prepare_chat_start_session_for_stream", fail_start)

    with pytest.raises(RuntimeError, match="stream startup failed"):
        _start_locked(session, plan.turn)

    # The truncation (and its marker) had already been applied when the start
    # failed...
    assert seen["pending"] == len(ROWS)
    assert seen["generation"]
    assert seen["rows"] == ["prompt"]

    # ...and the snapshot restore hands the pre-shrink state back, marker
    # included: no in-memory claim of a shrink that never landed.
    assert session.__dict__ == before
    assert getattr(session, "_intentional_shrink_pending_count", None) is None
    assert session.intentional_shrink_generation is None
    assert [row.get("content") for row in session.messages] == ["prompt", "failed answer"]
    assert models._cached_session_lags_disk(session) is False

    fetched = models.get_session(session.session_id)
    assert [row.get("content") for row in fetched.messages] == ["prompt", "failed answer"]
    session.save(touch_updated_at=False)
    persisted = json.loads(session.path.read_text(encoding="utf-8"))["messages"]
    assert [row.get("content") for row in persisted] == ["prompt", "failed answer"]
