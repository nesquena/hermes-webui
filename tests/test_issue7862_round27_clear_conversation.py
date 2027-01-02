"""#7862 round 27 — Clear conversation must retire durable continuation intent."""
from __future__ import annotations

import json
import threading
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


def test_clear_fences_goal_worker_from_rearming_continuation(
    monkeypatch, isolated_state
):
    """A worker already past its goal judge must not undo a successful clear."""
    tmp_path, _session_dir, _store = isolated_state
    import api.config as config
    import api.gateway_chat as gateway_chat
    import api.models as models
    from api import goals
    from api.config import PENDING_GOAL_CONTINUATION_RECORDS

    sid = "sess-r27-clear-worker-rearm"
    stream_id = "stream-r27-clear-worker-rearm"
    messages = [
        {"role": "user", "content": "start the goal", "timestamp": 1},
        {"role": "assistant", "content": "working", "timestamp": 2},
    ]
    session = models.Session(
        session_id=sid,
        title="Goal session",
        workspace=str(tmp_path),
        model="test-model",
        model_provider="test-provider",
        messages=messages,
        context_messages=messages,
        active_stream_id=stream_id,
        pending_user_message=PROMPT,
        pending_started_at=3,
    )
    session.save()
    assert goals.register_pending_goal_continuation(sid, PROMPT)

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"goal reply"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://gateway.local")
    monkeypatch.setattr(
        gateway_chat.urllib.request, "urlopen", lambda req, timeout=0: FakeResponse()
    )
    monkeypatch.setattr(goals, "has_active_goal", lambda *args, **kwargs: True)
    goal_entered = threading.Event()
    release_goal = threading.Event()

    def blocked_goal_eval(*args, **kwargs):
        goal_entered.set()
        assert release_goal.wait(timeout=10)
        return {
            "should_continue": True,
            "continuation_prompt": PROMPT,
            "message": "Continuing goal",
            "message_key": "goal_continuing",
            "message_args": [],
        }

    monkeypatch.setattr(goals, "evaluate_goal_after_turn", blocked_goal_eval)
    channel = config.create_stream_channel()
    subscriber = channel.subscribe()
    config.STREAMS[stream_id] = channel
    worker = threading.Thread(
        target=gateway_chat._run_gateway_chat_streaming,
        args=(sid, PROMPT, "test-model", str(tmp_path), stream_id, []),
        kwargs={"goal_related": True},
        daemon=True,
    )
    worker.start()
    try:
        assert goal_entered.wait(timeout=10), "worker did not reach goal evaluation"
        captured = _post_clear(monkeypatch, sid)
        assert captured["status"] == 200, captured
        assert captured["payload"].get("ok") is True, captured
        assert sid not in PENDING_GOAL_CONTINUATION_RECORDS
    finally:
        release_goal.set()
        worker.join(timeout=10)
        config.STREAMS.pop(stream_id, None)

    assert not worker.is_alive(), "goal worker did not finish after clear"
    assert sid not in PENDING_GOAL_CONTINUATION_RECORDS, (
        "the cleared goal worker re-armed a continuation after clear succeeded"
    )
    events = []
    while not subscriber.empty():
        events.append(subscriber.get_nowait())
    assert not any(item[0] == "goal_continue" for item in events), (
        "the cleared goal worker emitted a new continuation after clear succeeded"
    )


def test_clear_refuses_when_registry_is_unreadable_without_local_record(
    monkeypatch, isolated_state
):
    """An unreadable authoritative registry is unknown state, not empty state."""
    tmp_path, _session_dir, store = isolated_state
    import api.models as models
    from api import goals
    from api.config import PENDING_GOAL_CONTINUATION_RECORDS

    sid = "sess-r27-clear-unreadable-registry"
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
    ).save()
    assert goals.register_pending_goal_continuation(sid, PROMPT)
    registry_path = store._PENDING_GOAL_FILE
    durable_bytes = registry_path.read_bytes()
    before = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))

    registry_path.write_text("{not-valid-json", encoding="utf-8")
    _cold_reset(store)
    assert sid not in PENDING_GOAL_CONTINUATION_RECORDS

    captured = _post_clear(monkeypatch, sid)

    assert captured["status"] == 500, captured
    assert "durably clear" in captured["payload"].get("error", ""), captured
    raw = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
    assert raw["title"] == before["title"]
    assert raw.get("clear_generation") == before.get("clear_generation")
    assert raw.get("truncation_watermark") == before.get("truncation_watermark")
    assert registry_path.read_text(encoding="utf-8") == "{not-valid-json"

    registry_path.write_bytes(durable_bytes)
    _cold_reset(store)
    assert store.restore_goal_continuations() == 1, (
        "the refused clear destroyed the durable continuation it could not read"
    )
    assert sid in PENDING_GOAL_CONTINUATION_RECORDS


def test_failed_clear_keeps_live_continuation_intent_in_memory(
    monkeypatch, isolated_state
):
    """A refused durable retirement must not drop the live in-memory intent."""
    tmp_path, _session_dir, store = isolated_state
    import api.models as models
    from api import goals
    from api.config import (
        PENDING_GOAL_CONTINUATION,
        PENDING_GOAL_CONTINUATION_RECORDS,
    )

    sid = "sess-r27-clear-write-failed"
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
    ).save()
    token = goals.register_pending_goal_continuation(sid, PROMPT)
    assert token
    record_before = dict(PENDING_GOAL_CONTINUATION_RECORDS[sid])
    registry_before = store._PENDING_GOAL_FILE.read_bytes()
    session_before = json.loads(
        (models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8")
    )
    tombstone_before = store._TOMBSTONES.get(sid)
    retired_before = store._RETIRED_GENERATIONS.get(sid)
    retired_log_before = list(store._RETIRED_LOG)

    monkeypatch.setattr(store, "_write_registry_unlocked", lambda *a, **k: False)

    captured = _post_clear(monkeypatch, sid)

    assert captured["status"] == 500, captured
    assert "durably clear" in captured["payload"].get("error", ""), captured
    assert sid in PENDING_GOAL_CONTINUATION, (
        "failed clear dropped the live continuation marker from memory"
    )
    assert PENDING_GOAL_CONTINUATION_RECORDS.get(sid) == record_before, (
        "failed clear dropped or changed the live continuation record in memory"
    )
    assert store._TOMBSTONES.get(sid) == tombstone_before
    assert store._RETIRED_GENERATIONS.get(sid) == retired_before
    assert list(store._RETIRED_LOG) == retired_log_before
    assert store._PENDING_GOAL_FILE.read_bytes() == registry_before
    raw = json.loads((models.SESSION_DIR / f"{sid}.json").read_text(encoding="utf-8"))
    assert raw["title"] == session_before["title"]
    assert raw.get("clear_generation") == session_before.get("clear_generation")
    assert raw.get("truncation_watermark") == session_before.get("truncation_watermark")
