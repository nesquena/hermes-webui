import contextlib
import queue
import sqlite3
from collections import OrderedDict
from pathlib import Path

import pytest

pytestmark = pytest.mark.requires_agent_modules


@contextlib.contextmanager
def _isolated_derivations_cache():
    try:
        import api.streaming as streaming

        cache = getattr(streaming, "_CONFIG_DERIVATIONS_CACHE", None)
        lock = getattr(streaming, "_CONFIG_DERIVATIONS_CACHE_LOCK", None)
    except Exception:
        cache = None
        lock = None

    if not isinstance(cache, dict):
        yield
        return

    lock_ctx = lock if lock is not None else contextlib.nullcontext()
    with lock_ctx:
        snapshot = dict(cache)
        cache.clear()
    try:
        yield
    finally:
        with lock_ctx:
            cache.clear()
            cache.update(snapshot)


@pytest.fixture(autouse=True)
def _isolate_config_derivations_cache():
    with _isolated_derivations_cache():
        yield


def _drive_worker_turn(prefill_context, guard_path, monkeypatch, tmp_path):
    import api.config as config
    import api.models as models
    import api.streaming as streaming
    from api.models import new_session

    guard_file = Path(guard_path)
    if not guard_file.exists():
        guard_file.parent.mkdir(parents=True, exist_ok=True)
        guard_file.write_text("model:\n  default: test-model\n", encoding="utf-8")

    turn_tmp = Path(tmp_path)

    session_dir = turn_tmp / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "_index.json"

    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: turn_tmp / "state.db", raising=False)
    monkeypatch.setattr(config, "_get_config_path", lambda: guard_file)
    config.STREAMS.clear()
    config.CANCEL_FLAGS.clear()

    captured = {}

    class FakeAgent:
        def __init__(self, prefill_messages=None, **kwargs):
            captured["prefill_messages"] = kwargs.get("prefill_messages")
            if prefill_messages is not None:
                captured["prefill_messages"] = prefill_messages
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            return {
                "completed": True,
                "final_response": "ok",
                "messages": [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ],
            }

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    # The fake Agent ignores session_db; without this the real worker opens hermes_state.SessionDB in the
    # shared test state dir, and its unique title index breaks later fixtures (see #8277).
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(streaming, "resolve_model_provider", lambda *args, **kwargs: ("test-model", None, None))
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])
    monkeypatch.setattr(streaming, "_load_webui_prefill_context", lambda cfg: prefill_context)

    s = new_session(workspace=str(turn_tmp))
    stream_id = "stream-prefill-boundary-normalization"
    s.active_stream_id = stream_id
    s.pending_user_message = "new webui turn"
    s.pending_started_at = 0.0
    s.save(touch_updated_at=False)
    models.SESSIONS[s.session_id] = s

    config.STREAMS[stream_id] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=s.session_id,
            msg_text="new webui turn",
            model="test-model",
            workspace=str(turn_tmp),
            stream_id=stream_id,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id, None)

    return captured.get("prefill_messages") or []


def _make_state_db(path: Path, sid: str, rows):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, title TEXT, model TEXT, started_at REAL, message_count INTEGER)"
    )
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, timestamp REAL)"
    )
    conn.execute(
        "INSERT INTO sessions (id, source, title, model, started_at, message_count) VALUES (?, ?, ?, ?, ?, ?)",
        (sid, "webui", "Context Reconcile", "test-model", 1000.0, len(rows)),
    )
    for row in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
            (sid, row["role"], row["content"], row.get("timestamp", 1000.0)),
        )
    conn.commit()
    conn.close()


def test_next_webui_turn_context_includes_state_db_external_messages(monkeypatch, tmp_path):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.streaming as streaming
    from api.models import Session

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: tmp_path, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    config.STREAMS.clear()
    config.CANCEL_FLAGS.clear()
    config.AGENT_INSTANCES.clear()
    config.SESSION_AGENT_LOCKS.clear()

    sid = "webui_context_reconcile_001"
    sidecar_messages = [
        {"role": "user", "content": "old user", "timestamp": 1000.0},
        {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
    ]
    session = Session(
        session_id=sid,
        title="Context Reconcile",
        workspace=str(tmp_path),
        model="test-model",
        messages=list(sidecar_messages),
        context_messages=list(sidecar_messages),
    )
    session.active_stream_id = "stream-context-reconcile"
    session.pending_user_message = "new webui turn"
    session.pending_started_at = 1004.0
    session.save(touch_updated_at=False)
    models.SESSIONS[sid] = session

    _make_state_db(
        tmp_path / "state.db",
        sid,
        [
            {"role": "user", "content": "old user", "timestamp": 1000.0},
            {"role": "assistant", "content": "old assistant", "timestamp": 1001.0},
            {"role": "user", "content": "external gateway user", "timestamp": 1002.0},
            {"role": "assistant", "content": "external gateway assistant", "timestamp": 1003.0},
        ],
    )

    captured = {}

    class FakeAgent:
        def __init__(self, **kwargs):
            self.session_id = sid
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            captured["conversation_history"] = kwargs.get("conversation_history")
            history = kwargs.get("conversation_history") or []
            return {
                "completed": True,
                "final_response": "ok",
                "messages": history + [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ],
            }

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    # The fake Agent ignores session_db; without this the real worker opens hermes_state.SessionDB in the
    # shared test state dir, and its unique title index breaks later fixtures (see #8277).
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(streaming, "resolve_model_provider", lambda *args, **kwargs: ("test-model", None, None))
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])

    stream_id = "stream-context-reconcile"
    config.STREAMS[stream_id] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=sid,
            msg_text="new webui turn",
            model="test-model",
            workspace=str(tmp_path),
            stream_id=stream_id,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id, None)

    history_contents = [m.get("content") for m in captured.get("conversation_history") or []]
    assert history_contents == [
        "old user",
        "old assistant",
        "external gateway user",
        "external gateway assistant",
    ]

    reloaded = models.Session.load(sid)
    saved_contents = [m.get("content") for m in (reloaded.messages if reloaded else [])]
    assert saved_contents == [
        "old user",
        "old assistant",
        "external gateway user",
        "external gateway assistant",
        "new webui turn",
        "ok",
    ]
    assert saved_contents.count("old user") == 1
    assert saved_contents.count("external gateway user") == 1


def test_state_db_delta_after_context_allows_recovered_turn_prefix():
    from api.models import state_db_delta_after_context

    sidecar_context = [
        {
            "role": "user",
            "content": "alright gateway restarted, lets give it a live test...",
            "_recovered": True,
        },
        {
            "role": "assistant",
            "content": (
                "**Response interrupted.**\n\n"
                "The live response stream stopped before this turn finished. "
                "The user message above was preserved, but no agent output was recovered."
            ),
            "_error": True,
            "type": "interrupted",
        },
    ]
    state_messages = [
        {
            "role": "user",
            "content": "alright gateway restarted, lets give it a live test...",
            "timestamp": 1.0,
        },
        {"role": "assistant", "content": "old assistant", "timestamp": 2.0},
        {"role": "user", "content": "new prompt", "timestamp": 3.0},
    ]

    delta = state_db_delta_after_context(sidecar_context, state_messages)

    assert [m.get("content") for m in delta] == ["old assistant", "new prompt"]


def test_state_db_delta_after_context_does_not_promote_unrelated_prefix_as_recovered():
    from api.models import state_db_delta_after_context

    sidecar_context = [
        {"role": "user", "content": "hi", "_recovered": True},
        {"role": "user", "content": "hello"},
    ]
    state_messages = [
        {"role": "user", "content": "hello", "timestamp": 1.0},
        {"role": "assistant", "content": "response", "timestamp": 2.0},
    ]

    delta = state_db_delta_after_context(sidecar_context, state_messages)

    assert [m.get("content") for m in delta] == ["hello", "response"]


def test_webui_streaming_normalizes_trailing_prefill_user_before_current_turn(monkeypatch, tmp_path):
    import api.config as config
    import api.models as models
    import api.streaming as streaming
    from api.models import new_session

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    index_file = session_dir / "_index.json"
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", index_file)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    config.STREAMS.clear()
    config.CANCEL_FLAGS.clear()

    captured = {}

    class FakeAgent:
        def __init__(self, prefill_messages=None, **kwargs):
            captured["prefill_messages"] = kwargs.get("prefill_messages")
            if prefill_messages is not None:
                captured["prefill_messages"] = prefill_messages
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            return {
                "completed": True,
                "final_response": "ok",
                "messages": [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ],
            }

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    # The fake Agent ignores session_db; without this the real worker opens hermes_state.SessionDB in the
    # shared test state dir, and its unique title index breaks later fixtures (see #8277).
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(streaming, "resolve_model_provider", lambda *args, **kwargs: ("test-model", None, None))
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])
    monkeypatch.setattr(streaming, "_load_webui_prefill_context", lambda cfg: {
        "status": "loaded",
        "source": "test",
        "label": "test",
        "message_count": 2,
        "messages": [
            {"role": "assistant", "content": "prefill summary"},
            {"role": "user", "content": "webui session context"},
        ],
    })

    s = new_session(workspace=str(tmp_path))
    stream_id = "stream-prefill-boundary-normalization"
    s.active_stream_id = stream_id
    s.pending_user_message = "new webui turn"
    s.pending_started_at = 0.0
    s.save(touch_updated_at=False)
    models.SESSIONS[s.session_id] = s

    config.STREAMS[stream_id] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=s.session_id,
            msg_text="new webui turn",
            model="test-model",
            workspace=str(tmp_path),
            stream_id=stream_id,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id, None)

    prefill = captured.get("prefill_messages") or []
    assert prefill == [{"role": "assistant", "content": "prefill summary"}]


def test_prefill_boundary_normalization_preserved_on_cache_hit(
    monkeypatch, tmp_path
):
    from api import config, models, streaming
    from api.models import new_session

    session_dir = tmp_path / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)
    index_file = session_dir / "index.json"
    monkeypatch.setattr(models, "SESSIONS", OrderedDict(), raising=False)
    monkeypatch.setattr(config, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", index_file, raising=False)
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir, raising=False)
    monkeypatch.setattr(models, "_active_state_db_path", lambda: tmp_path / "state.db", raising=False)
    config.STREAMS.clear()
    config.CANCEL_FLAGS.clear()

    captured_turns = []

    class FakeAgent:
        def __init__(self, prefill_messages=None, **kwargs):
            msgs = prefill_messages if prefill_messages is not None else kwargs.get("prefill_messages")
            captured_turns.append(list(msgs or []))
            self.context_compressor = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            return {
                "completed": True,
                "final_response": "ok",
                "messages": [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ],
            }

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("model:\n  default: test-model\n", encoding="utf-8")

    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: FakeAgent)
    # The fake Agent ignores session_db; without this the real worker opens hermes_state.SessionDB in the
    # shared test state dir, and its unique title index breaks later fixtures (see #8277).
    monkeypatch.setattr(streaming, "_build_session_db_for_stream", lambda _: None)
    monkeypatch.setattr(streaming, "resolve_model_provider", lambda *args, **kwargs: ("test-model", None, None))
    monkeypatch.setattr(streaming, "get_config", lambda: {})
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *args, **kwargs: [])
    monkeypatch.setattr(config, "_get_config_path", lambda: cfg_file)
    streaming.clear_config_derivations_cache()

    prefill_loads = []

    def fake_load_webui_prefill_context(cfg):
        prefill_loads.append(1)
        return {
            "status": "loaded",
            "source": "test",
            "label": "test",
            "message_count": 2,
            "messages": [
                {"role": "assistant", "content": "prefill summary"},
                {"role": "user", "content": "webui session context"},
            ],
        }

    monkeypatch.setattr(streaming, "_load_webui_prefill_context", fake_load_webui_prefill_context)

    # Turn 1
    s1 = new_session(workspace=str(tmp_path))
    s1.profile = "default"
    stream_id_1 = "stream-turn-1"
    s1.active_stream_id = stream_id_1
    s1.pending_user_message = "turn 1"
    s1.pending_started_at = 0.0
    s1.save(touch_updated_at=False)
    models.SESSIONS[s1.session_id] = s1
    config.STREAMS[stream_id_1] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=s1.session_id,
            msg_text="turn 1",
            model="test-model",
            workspace=str(tmp_path),
            stream_id=stream_id_1,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id_1, None)

    # Turn 2 (with cache hit on profile derivations)
    s2 = new_session(workspace=str(tmp_path))
    s2.profile = "default"
    stream_id_2 = "stream-turn-2"
    s2.active_stream_id = stream_id_2
    s2.pending_user_message = "turn 2"
    s2.pending_started_at = 0.0
    s2.save(touch_updated_at=False)
    models.SESSIONS[s2.session_id] = s2
    config.STREAMS[stream_id_2] = queue.Queue()
    try:
        streaming._run_agent_streaming(
            session_id=s2.session_id,
            msg_text="turn 2",
            model="test-model",
            workspace=str(tmp_path),
            stream_id=stream_id_2,
            attachments=[],
        )
    finally:
        config.STREAMS.pop(stream_id_2, None)

    assert len(prefill_loads) == 1, "Expected derivation cache hit on turn 2"
    assert len(captured_turns) == 2
    assert captured_turns[0] == [{"role": "assistant", "content": "prefill summary"}]
    assert captured_turns[1] == [{"role": "assistant", "content": "prefill summary"}]


def test_prior_no_prefill_worker_turn_caches_an_empty_prefill_context(
    monkeypatch, tmp_path, tmp_path_factory
):
    import api.profiles as profiles
    import api.streaming as streaming

    guard_path = tmp_path_factory.getbasetemp() / "guard_config.yaml"
    prefill_ctx = {
        "status": "missing",
        "source": "",
        "label": "",
        "message_count": 0,
        "messages": [],
    }
    prefill = _drive_worker_turn(
        prefill_ctx,
        guard_path,
        monkeypatch=monkeypatch,
        tmp_path=tmp_path,
    )
    assert prefill == []
    profile_home = profiles.get_hermes_home_for_profile(None)
    cached = streaming._CONFIG_DERIVATIONS_CACHE[str(profile_home)]["_prefill_context"]
    assert len(cached.get("messages", [])) == 0
    assert cached.get("message_count", 0) == 0


def test_isolated_prefill_turn_after_that_poison_still_receives_its_prefill(
    monkeypatch, tmp_path, tmp_path_factory
):
    guard_path = tmp_path_factory.getbasetemp() / "guard_config.yaml"
    prefill_ctx = {
        "status": "loaded",
        "source": "test",
        "label": "test",
        "message_count": 2,
        "messages": [
            {"role": "assistant", "content": "prefill summary"},
            {"role": "user", "content": "webui session context"},
        ],
    }
    prefill = _drive_worker_turn(
        prefill_ctx,
        guard_path,
        monkeypatch=monkeypatch,
        tmp_path=tmp_path,
    )
    assert prefill == [{"role": "assistant", "content": "prefill summary"}]

