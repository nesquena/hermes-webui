"""#7862 round 27 — Clear conversation must retire durable continuation intent."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

PROMPT = "keep refining the release checklist"


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes
    from api import goal_continuation_store as store

    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "STATE_DIR", tmp_path, raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(routes, "SESSION_DIR", session_dir)
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(routes, "_active_state_db_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(store, "STATE_DIR", tmp_path)
    monkeypatch.setattr(store, "_PENDING_GOAL_FILE", tmp_path / "pending_goal_continuations.json")
    monkeypatch.setattr(store, "_REGISTRY_LOCK_FILE", tmp_path / "pending_goal_continuations.lock")
    models.SESSIONS.clear()
    routes.SESSIONS.clear()

    from api.config import (
        PENDING_GOAL_CONTINUATION,
        PENDING_GOAL_CONTINUATION_PROMPTS,
        PENDING_GOAL_CONTINUATION_RECORDS,
    )

    with store._LOCK:
        PENDING_GOAL_CONTINUATION.clear()
        PENDING_GOAL_CONTINUATION_PROMPTS.clear()
        PENDING_GOAL_CONTINUATION_RECORDS.clear()
        store._CONTINUATION_HANDOFF_TOKENS.clear()
        store._ADOPTED_HANDOFF_SESSIONS.clear()
        store._ROLLBACK_RECEIPTS.clear()
        store._RETIRED_GENERATIONS.clear()
        store._TOMBSTONES.clear()
        store._SPENT_GENERATIONS.clear()
        store._RETIRED_LOG.clear()
        store._DEFERRED_HANDOFF_RECOVERY.clear()
        store._GENERATION = 0
        store._LAST_LOAD_ERROR = None
        store._LAST_WRITE_ERROR = None
        store._LAST_LOCK_ERROR = None
    store._PENDING_GOAL_FILE.unlink(missing_ok=True)
    return tmp_path, session_dir, store


def _post_clear(monkeypatch, sid: str):
    import api.routes as routes

    monkeypatch.setattr(routes, "_check_csrf", lambda _handler: True)
    monkeypatch.setattr(routes, "read_body", lambda _handler: {"session_id": sid})
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda _sid: False)
    monkeypatch.setattr("api.config._evict_session_agent", lambda _sid: None)
    captured = {}

    def fake_j(_handler, payload, status=200, extra_headers=None):
        captured.update(payload=payload, status=status)
        return True

    monkeypatch.setattr(routes, "j", fake_j)
    import api.helpers as helpers

    monkeypatch.setattr(helpers, "j", fake_j)
    handler = SimpleNamespace(command="POST")
    routes.handle_post(handler, SimpleNamespace(path="/api/session/clear"))
    return captured


def _cold_reset(store) -> None:
    from api.config import (
        PENDING_GOAL_CONTINUATION,
        PENDING_GOAL_CONTINUATION_PROMPTS,
        PENDING_GOAL_CONTINUATION_RECORDS,
    )

    with store._LOCK:
        PENDING_GOAL_CONTINUATION.clear()
        PENDING_GOAL_CONTINUATION_PROMPTS.clear()
        PENDING_GOAL_CONTINUATION_RECORDS.clear()
        store._CONTINUATION_HANDOFF_TOKENS.clear()
        store._ADOPTED_HANDOFF_SESSIONS.clear()
        store._ROLLBACK_RECEIPTS.clear()
        store._RETIRED_GENERATIONS.clear()
        store._TOMBSTONES.clear()
        store._SPENT_GENERATIONS.clear()
        store._DEFERRED_HANDOFF_RECOVERY.clear()
        store._GENERATION = 0
        store._LAST_LOAD_ERROR = None
        store._LAST_WRITE_ERROR = None
        store._LAST_LOCK_ERROR = None


def test_clear_conversation_retires_intent_before_cold_restore(
    monkeypatch, isolated_state
):
    tmp_path, _session_dir, store = isolated_state
    import api.models as models
    from api import goals
    from api.config import (
        PENDING_GOAL_CONTINUATION,
        PENDING_GOAL_CONTINUATION_PROMPTS,
        PENDING_GOAL_CONTINUATION_RECORDS,
    )

    sid = "sess-r27-clear-continuation"
    session = models.Session(
        session_id=sid,
        title="Goal session",
        workspace=str(tmp_path),
        model="test-model",
        model_provider="test-provider",
        messages=[
            {"role": "user", "content": "start the goal", "timestamp": 1},
            {"role": "assistant", "content": "working", "timestamp": 2},
        ],
        context_messages=[
            {"role": "user", "content": "start the goal", "timestamp": 1},
            {"role": "assistant", "content": "working", "timestamp": 2},
        ],
        active_stream_id="stream-old",
        pending_user_message=PROMPT,
        pending_started_at=3,
    )
    session.save()
    token = goals.register_pending_goal_continuation(sid, PROMPT)
    assert token
    assert sid in PENDING_GOAL_CONTINUATION_RECORDS

    captured = _post_clear(monkeypatch, sid)
    assert captured["status"] == 200, captured
    assert captured["payload"].get("ok") is True, captured

    _cold_reset(store)
    assert store.restore_goal_continuations() == 0, (
        "Clear conversation left a durable continuation that cold restore "
        "turned back into a claimable goal intent"
    )
    assert sid not in PENDING_GOAL_CONTINUATION
    assert sid not in PENDING_GOAL_CONTINUATION_RECORDS
    assert sid not in PENDING_GOAL_CONTINUATION_PROMPTS


def test_clear_without_goal_state_does_not_write_registry(
    monkeypatch, isolated_state
):
    tmp_path, _session_dir, store = isolated_state
    import api.models as models

    sid = "sess-r27-clear-no-goal"
    messages = [{"role": "user", "content": "ordinary chat", "timestamp": 1}]
    models.Session(
        session_id=sid,
        title="Ordinary session",
        workspace=str(tmp_path),
        messages=messages,
        context_messages=messages,
    ).save()
    assert not store._PENDING_GOAL_FILE.exists()

    captured = _post_clear(monkeypatch, sid)

    assert captured["status"] == 200, captured
    assert captured["payload"].get("ok") is True, captured
    assert not store._PENDING_GOAL_FILE.exists(), (
        "clearing a session with no continuation state wrote a registry snapshot"
    )


def test_clear_refuses_when_continuation_retirement_fails(
    monkeypatch, isolated_state
):
    tmp_path, _session_dir, _store = isolated_state
    import api.models as models
    import api.routes as routes
    from api import goals
    from api.config import PENDING_GOAL_CONTINUATION_RECORDS

    sid = "sess-r27-clear-retire-failed"
    messages = [
        {"role": "user", "content": "start the goal", "timestamp": 1},
        {"role": "assistant", "content": "working", "timestamp": 2},
    ]
    models.Session(
        session_id=sid,
        title="Goal session",
        workspace=str(tmp_path),
        messages=messages,
        context_messages=messages,
        active_stream_id="stream-old",
        pending_user_message=PROMPT,
        pending_started_at=3,
    ).save()
    assert goals.register_pending_goal_continuation(sid, PROMPT)
    before = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
    monkeypatch.setattr(
        routes, "retire_pending_goal_continuation", lambda *_args, **_kwargs: False
    )

    captured = _post_clear(monkeypatch, sid)

    assert captured["status"] == 500, captured
    assert "durably clear" in captured["payload"].get("error", ""), captured
    raw = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
    assert raw["title"] == before["title"]
    assert raw.get("clear_generation") == before.get("clear_generation")
    assert raw.get("truncation_watermark") == before.get("truncation_watermark")
    assert sid in PENDING_GOAL_CONTINUATION_RECORDS
