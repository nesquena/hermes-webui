"""POST /api/chat/start admits a turn on the session object it resolved BEFORE it
took the session lock. If that object is no longer the canonical one for the id
-- the LRU evicted it, and a concurrent rename/draft published a different
object meanwhile -- the admission and the settlement run on two different
objects: the worker resolves the other one, whose active_stream_id is not its
stream, so the writeback is skipped as stale. The turn never reaches the
sidecar and no `done` event is delivered.

The fix re-resolves the canonical object under the session lock (the same
helper the rename/draft routes use, #7738) and publishes it, so the admission
and the settlement share one object and that object carries the metadata a
concurrent writer saved meanwhile.

Real code: _handle_chat_start, _start_chat_stream_for_session, the
/api/session/rename and /api/session/draft routes (handle_post), GET
/api/session, the eviction that loading another conversation runs, and the
turn worker api.streaming._run_agent_streaming. Stand-ins: the AIAgent
(replies "answer"), CSRF, and webui.sessions_cache_max = 1. The worker is run
after chat/start returns, in the test thread.
"""
import io
import json
import sys
import time
import types
import urllib.parse
from collections import OrderedDict
from unittest import mock

import pytest

SID, OTHER = "conv-a", "conv-b"
_MISSING = object()


class _Handler:
    def __init__(self, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.status, self.body, self.wfile = None, bytearray(), self
        self.rfile = io.BytesIO(raw)
        self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
        self.client_address, self.command, self.request = ("127.0.0.1", 1), "POST", None

    def send_response(self, status):
        self.status = status

    def send_header(self, *_):
        pass

    def end_headers(self):
        pass

    def write(self, data):
        self.body.extend(data)

    def flush(self):
        pass

    def _safe_webui_print(self, *_a, **_k):
        pass


@pytest.fixture
def store(tmp_path, monkeypatch):
    import api.config as config
    import api.models as models
    import api.profiles as profiles
    import api.routes as routes

    sessions = OrderedDict()
    directory = tmp_path / "sessions"
    directory.mkdir()
    for module in (models, routes):
        monkeypatch.setattr(module, "SESSION_DIR", directory)
        monkeypatch.setattr(module, "SESSIONS", sessions)
    for module in (config, models, routes):
        if hasattr(module, "SESSION_INDEX_FILE"):
            monkeypatch.setattr(module, "SESSION_INDEX_FILE", directory / "_index.json")
    routes._session_list_cache_clear()
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "default")
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "default")
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(config, "get_sessions_cache_max", lambda *a, **k: 1)
    for sid in (SID, OTHER):
        s = models.Session(session_id=sid, title=f"Title {sid}", profile="default")
        s.messages = [{"role": "user", "content": "q", "timestamp": 1},
                      {"role": "assistant", "content": "a", "timestamp": 2}]
        s.save(touch_updated_at=False)
    sessions.clear()
    config.SESSION_AGENT_CACHE.clear()
    _clear_stream_state(config, routes)
    yield directory, sessions
    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()
    _clear_stream_state(config, routes)


def _clear_stream_state(config, routes):
    """Drop every stream/run registration this module's turns leave behind.

    ``_active_stream_ids()`` unions ``models.STREAMS`` with ``config.ACTIVE_RUNS``.
    A turn that launches a worker leaves entries in both (plus the owner map and
    the writeback-owner map), so ``_cli_sessions_streaming_freeze_marker()``
    keeps answering a marker for the rest of the process -- and that bypasses
    the ``_CLI_SESSIONS_CACHE_TTL_SECONDS`` gate, which makes an unrelated test
    asserting a disabled cache defers fail. Clearing the real registries here
    keeps this module from leaking into its neighbours.
    """
    import api.models as models

    for registry in (
        getattr(models, "STREAMS", None),
        getattr(config, "STREAMS", None),
        getattr(config, "ACTIVE_RUNS", None),
        getattr(config, "STREAM_SESSION_OWNERS", None),
        getattr(config, "STREAM_GOAL_RELATED", None),
        getattr(routes, "STREAMS", None),
        getattr(config, "SESSION_WRITEBACK_OWNERS", None),
    ):
        if registry is not None:
            registry.clear()


def _post(path, body):
    import api.routes as routes
    h = _Handler(body)
    routes.handle_post(h, urllib.parse.urlparse(path))
    return h


def _run_worker(args, kwargs, during_turn=None):
    import api.streaming as streaming

    class Agent:
        def __init__(self, *a, **k):
            self.session_id = k.get("session_id")
            self.context_compressor = None
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_estimated_cost_usd = 0
            self.session_cache_read_tokens = self.session_cache_write_tokens = 0
            self.reasoning_config = self.ephemeral_system_prompt = self._last_error = None

        def run_conversation(self, **kw):
            if during_turn:
                during_turn()
            history = kw.get("conversation_history", [])
            return {"messages": history + [{"role": "user", "content": kw["persist_user_message"]},
                                           {"role": "assistant", "content": "answer"}]}

        def interrupt(self, _m):
            pass

    runtime = types.ModuleType("hermes_cli.runtime_provider")
    runtime.resolve_runtime_provider = mock.Mock(return_value={
        "provider": "openai", "base_url": None, "api_key": "sk-test", "api_mode": "chat_completions",
        "command": None, "args": [], "credential_pool": None})
    cli = types.ModuleType("hermes_cli")
    cli.runtime_provider = runtime
    state = types.ModuleType("hermes_state")
    state.SessionDB = mock.Mock(return_value=None)
    injected = {"hermes_cli": cli, "hermes_cli.runtime_provider": runtime, "hermes_state": state}
    saved = {k: sys.modules.get(k, _MISSING) for k in injected}
    sys.modules.update(injected)
    try:
        with mock.patch.object(streaming, "_get_ai_agent", return_value=Agent), \
             mock.patch.object(streaming, "resolve_model_provider", return_value=(args[2], "openai", None)), \
             mock.patch("api.config.get_config", return_value={}), \
             mock.patch("api.config._resolve_cli_toolsets", return_value=[]):
            streaming._run_agent_streaming(*args, **kwargs)
    finally:
        for k, prev in saved.items():
            if prev is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev


def _disk(directory):
    d = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    return (d["title"], (d.get("composer_draft") or {}).get("text"), d.get("pending_user_message"),
            [m["content"] for m in d["messages"]])


def _start(routes, config, calls, message="next message"):
    """Run the production chat/start caller and return its stream channel.

    ``Thread.start()`` does not wait for the target, so the captured launch is
    awaited before it is read; reading ``calls[0]`` immediately races the worker.
    """
    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": message, "profile": "default"})
    assert h.status == 200, bytes(h.body)
    channel = config.STREAMS[json.loads(bytes(h.body))["stream_id"]]
    deadline = time.monotonic() + 5.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls, "the worker launch was never captured"
    return channel, calls[0]


def test_turn_settles_on_the_object_the_admission_admitted(store, monkeypatch):
    """The worker must settle on the SAME object the admission prepared.

    With the session evicted in the gap, the admission ran on the
    outside-resolved object while the worker resolved the object a concurrent
    writer published. The worker then saw an active_stream_id that was not its
    own stream, skipped the writeback as stale, and delivered no `done`.
    """
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    admitted = {}
    real_prepare = routes._prepare_chat_start_session_for_stream

    def prepare(s, **kw):
        out = real_prepare(s, **kw)
        admitted["object"] = s
        admitted["stream_id"] = kw.get("stream_id")
        return out
    monkeypatch.setattr(routes, "_prepare_chat_start_session_for_stream", prepare)

    resolved = []
    real_get = models.get_session

    def traced_get(sid, *a, **kw):
        obj = real_get(sid, *a, **kw)
        # Record the state AT RESOLVE TIME: the settlement clears
        # active_stream_id on the same object afterwards.
        resolved.append((obj, getattr(obj, "active_stream_id", None)))
        return obj
    monkeypatch.setattr(models, "get_session", traced_get)
    # The worker calls its own module-level binding of get_session.
    import api.streaming as streaming
    monkeypatch.setattr(streaming, "get_session", traced_get, raising=False)

    real_resolve = routes._get_or_materialize_session

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in admitted:
            admitted["held"] = True
            models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    channel, args = _start(routes, config, calls)
    _run_worker(args[0], args[1])

    events = [e[0] for e in channel._offline_buffer]
    assert admitted.get("object") is not None
    worker_object = [obj for obj, active in resolved if active == admitted["stream_id"]]
    assert worker_object, (
        "no resolved session object carries this turn's active_stream_id: the "
        "worker settled on a different object than the admission prepared"
    )
    assert worker_object[0] is admitted["object"], (
        "the worker settled on a different object than the admission prepared"
    )
    assert "done" in events, events
    assert _disk(directory)[3] == ["q", "a", "next message", "answer"], _disk(directory)


def test_turn_keeps_a_concurrent_write_that_lands_after_admission(store, monkeypatch):
    """A rename landing between admission and settlement must survive the turn."""
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    channel, args = _start(routes, config, calls)
    _run_worker(args[0], args[1], during_turn=lambda: _post(
        "/api/session/rename", {"session_id": SID, "title": "New title"}))

    events = [e[0] for e in channel._offline_buffer]
    title, _draft, _pending, messages = _disk(directory)
    assert "done" in events, events
    assert messages == ["q", "a", "next message", "answer"], messages
    assert title == "New title", title


def test_turn_keeps_a_concurrent_draft_that_lands_after_admission(store, monkeypatch):
    """A draft landing between admission and settlement must survive the turn."""
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    channel, args = _start(routes, config, calls)
    _run_worker(args[0], args[1], during_turn=lambda: _post(
        "/api/session/draft", {"session_id": SID, "text": "half-typed"}))

    events = [e[0] for e in channel._offline_buffer]
    title, draft, _pending, messages = _disk(directory)
    assert "done" in events, events
    assert messages == ["q", "a", "next message", "answer"], messages
    assert draft == "half-typed", draft


def test_admission_keeps_the_concurrent_write_that_landed_in_the_gap(store, monkeypatch):
    """A rename landing in the resolve/admission gap must survive the chat/start save.

    The chat/start save writes the admitted object; when that object is not the
    canonical one, the save writes the pre-rename state over the rename.
    """
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
            _post("/api/session/rename", {"session_id": SID, "title": "New title"})
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    channel, args = _start(routes, config, calls)
    title_after_start = _disk(directory)[0]
    assert title_after_start == "New title", title_after_start

    _run_worker(args[0], args[1])
    events = [e[0] for e in channel._offline_buffer]
    title, _draft, _pending, messages = _disk(directory)
    assert "done" in events, events
    assert messages == ["q", "a", "next message", "answer"], messages
    assert title == "New title", title


def test_admission_writes_the_canonical_object_not_the_stale_one(store, monkeypatch):
    """The chat/start save must write the object the cache holds.

    The session is evicted in the gap and a rename then loads a FRESH object
    and publishes it. The chat/start save still holds the outside-resolved
    object: writing THAT object puts the pre-rename state back on disk and
    drops the rename. The admission must re-resolve the canonical object
    under the session lock, so the rename survives.
    """
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_resolve = routes._get_or_materialize_session
    seen = {}

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            # The session is evicted BEFORE the rename: the rename then loads a
            # FRESH object from disk and publishes it as the canonical one.
            with models.LOCK:
                sessions.pop(SID, None)
            _post("/api/session/rename", {"session_id": SID, "title": "New title"})
            seen["published"] = sessions.get(SID)
            seen["title_after_rename"] = _disk(directory)[0]
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

    channel, args = _start(routes, config, calls)
    title_after_start = _disk(directory)[0]
    seen["title_after_start"] = title_after_start

    _run_worker(args[0], args[1])
    events = [e[0] for e in channel._offline_buffer]
    title, _draft, _pending, messages = _disk(directory)
    assert seen["title_after_rename"] == "New title", seen
    assert title_after_start == "New title", seen
    assert "done" in events, events
    assert messages == ["q", "a", "next message", "answer"], messages
    assert title == "New title", title
