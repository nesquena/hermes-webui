"""POST /api/chat/start resolves the session before it takes the session lock, then saves that
same object under the lock. If the LRU cap evicts the session in between, a rename or draft
saved in that gap goes to a fresh object, which is left in the cache.

Real code: _handle_chat_start, the /api/session/rename and /api/session/draft routes
(handle_post), the eviction that loading another conversation runs, and the turn worker
api.streaming._run_agent_streaming. Stand-ins: the AIAgent (replies "answer"), CSRF, and
webui.sessions_cache_max = 1. The worker is run after chat/start returns, in the test thread.
"""
import io
import json
import sys
import threading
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
    return (d["title"], (d.get("composer_draft") or {}).get("text"), d["pending_user_message"],
            [m["content"] for m in d["messages"]])


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted", "not_evicted"])
@pytest.mark.parametrize("write", ["rename_in_gap", "draft_in_gap", "rename_during_turn"])
def test_chat_start_and_turn_keep_a_concurrent_write(store, monkeypatch, evicted, write):
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    assert models.SESSIONS is routes.SESSIONS is sessions
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_resolve = routes._get_or_materialize_session
    seen = {}

    def other_request():  # another tab, on the same conversation, in its own thread
        path, body = (("/api/session/draft", {"session_id": SID, "text": "half-typed"})
                      if write == "draft_in_gap" else
                      ("/api/session/rename", {"session_id": SID, "title": "New title"}))
        t = threading.Thread(target=lambda: seen.setdefault("status", _post(path, body).status))
        t.start()
        t.join()

    def resolve_then_gap(sid, **kw):  # chat/start's resolve, before its session lock
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = s
            if evicted:
                models.get_session(OTHER)  # another conversation is opened: cache miss, cap 1
            seen["evicted"] = sessions.get(SID) is not s
            if write.endswith("_in_gap"):
                other_request()
        return s

    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)
    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": "next message", "profile": "default"})
    assert h.status == 200, bytes(h.body)
    after_start = _disk(directory)
    channel = config.STREAMS[json.loads(bytes(h.body))["stream_id"]]
    # Thread.start() does not wait for the target: await the captured worker
    # launch before reading calls[0] so the assertions are deterministic.
    deadline = time.monotonic() + 5.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls, "the worker launch was never captured"
    _run_worker(*calls[0], during_turn=other_request if write == "rename_during_turn" else None)
    end = _disk(directory)
    done = "done" in [e[0] for e in channel._offline_buffer]
    sessions.clear()                     # what a page reload then gets: GET /api/session
    g = _Handler()
    g.command = "GET"
    routes.handle_get(g, urllib.parse.urlparse(f"/api/session?session_id={SID}"))
    page = json.loads(bytes(g.body))["session"]
    print(f"\n[{write}, cache over cap={evicted}, evicted={seen['evicted']}] other request: {seen['status']}"
          f"\n  after chat/start: title={after_start[0]!r} draft={after_start[1]!r} pending={after_start[2]!r}"
          f"\n  end of turn:      title={end[0]!r} draft={end[1]!r} pending={end[2]!r} "
          f"messages={end[3]} done_event={done}"
          f"\n  GET /api/session: {g.status} title={page.get('title')!r} "
          f"messages={[(m.get('role'), m.get('content')) for m in page.get('messages') or []]} "
          f"pending={page.get('pending_user_message')!r}")

    expected = ("New title", None) if write != "draft_in_gap" else (f"Title {SID}", "half-typed")
    assert seen["status"] == 200
    if write.endswith("_in_gap"):
        assert after_start[:2] == expected, "chat/start wrote the old state over the other request"
    assert end[3] == ["q", "a", "next message", "answer"] and done, "the turn was not saved"
    assert end[:2] == expected
