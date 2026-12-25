"""A chat/start on a CLI session that has NO WebUI sidecar yet is materialized
from CLI metadata, then the LRU evicts it in the resolve/admission gap
(``sessions_cache_max = 1`` and another conversation is opened), and the turn
worker settles afterwards.

This is the missing-sidecar counterexample kept as committed coverage: the
session is not an ordinary stored session, so ``_resolve_session_under_lock``
cannot return a cache resident -- it must reload the sidecar the materialization
just wrote, while the outside object still carries the CLI source identity that
the sidecar does not (``_carry_cli_source_identity``). Admission and settlement
must still share one object, the turn must reach the sidecar, ``done`` must be
delivered, and the CLI identity must not be flushed on that save.

Real code: _handle_chat_start, _start_chat_stream_for_session,
_get_or_materialize_session (CLI fallback), import_cli_session, the eviction
that loading another conversation runs, and the turn worker
api.streaming._run_agent_streaming. Stand-ins: CLI metadata/messages, the
AIAgent (replies "answer"), CSRF, and webui.sessions_cache_max = 1.
"""
import io
import json
import sys
import time
import types
from collections import OrderedDict
from unittest import mock

import pytest

SID, OTHER = "cli-conv-a", "conv-b"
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
    """Only OTHER has a sidecar; SID must be materialized from CLI metadata."""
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
    other = models.Session(session_id=OTHER, title=f"Title {OTHER}", profile="default")
    other.messages = [{"role": "user", "content": "q", "timestamp": 1}]
    other.save(touch_updated_at=False)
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


def _run_worker(args, kwargs):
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
            history = kw.get("conversation_history", [])
            return {"messages": history + [
                {"role": "user", "content": kw["persist_user_message"]},
                {"role": "assistant", "content": "answer"}]}

        def interrupt(self, _m):
            pass

    runtime = types.ModuleType("hermes_cli.runtime_provider")
    runtime.resolve_runtime_provider = mock.Mock(return_value={
        "provider": "openai", "base_url": None, "api_key": "sk-test",
        "api_mode": "chat_completions", "command": None, "args": [],
        "credential_pool": None})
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


def _start(routes, config, calls, message="next message"):
    h = _Handler()
    routes._handle_chat_start(h, {"session_id": SID, "message": message, "profile": "default"})
    assert h.status == 200, bytes(h.body)
    channel = config.STREAMS[json.loads(bytes(h.body))["stream_id"]]
    deadline = time.monotonic() + 5.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls, "the worker launch was never captured"
    return channel, calls[0]


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted", "not_evicted"])
def test_missing_sidecar_materialization_survives_eviction_and_settlement(
    store, monkeypatch, evicted
):
    """Materialize from CLI metadata, evict in the gap, settle the turn."""
    import api.config as config
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    assert not (directory / f"{SID}.json").exists(), "precondition: no sidecar for SID"

    monkeypatch.setattr(routes, "_resolve_cli_import_metadata", lambda sid, **kw: {
        "session_id": SID, "title": "CLI chat", "profile": "default",
        "model": "m", "source_tag": "tui", "raw_source": "tui",
        "session_source": "other", "created_at": 1.0, "updated_at": 2.0,
    })
    monkeypatch.setattr(routes, "get_cli_session_messages", lambda sid, **kw: [
        {"role": "user", "content": "q", "timestamp": 1},
        {"role": "assistant", "content": "a", "timestamp": 2},
    ])

    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    seen = {}
    real_resolve = routes._get_or_materialize_session

    def resolve_then_gap(sid, **kw):
        s = real_resolve(sid, **kw)
        if sid == SID and "held" not in seen:
            seen["held"] = True
            seen["outside"] = s
            # The materialization wrote the sidecar, but the identity it stamped
            # afterwards lives only on this in-memory object.
            seen["sidecar_after_materialize"] = (directory / f"{SID}.json").exists()
            # A concurrent reader cold-loads the just-written sidecar and
            # publishes it; that copy does not have the CLI identity either.
            cached = models.get_session(SID)
            seen["cached"] = cached
            seen["cached_identity_at_publish"] = (
                getattr(cached, "is_cli_session", None), getattr(cached, "source_tag", None))
            if evicted:
                models.get_session(OTHER)  # cache miss, cap 1 -> SID evicted
            seen["evicted"] = SID not in sessions
        return s
    monkeypatch.setattr(routes, "_get_or_materialize_session", resolve_then_gap)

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
        resolved.append((obj, getattr(obj, "active_stream_id", None)))
        return obj
    monkeypatch.setattr(models, "get_session", traced_get)
    # The worker calls its own module-level binding of get_session.
    import api.streaming as streaming
    monkeypatch.setattr(streaming, "get_session", traced_get, raising=False)

    channel, args = _start(routes, config, calls)
    _run_worker(args[0], args[1])

    events = [e[0] for e in channel._offline_buffer]
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert seen["sidecar_after_materialize"] is True, seen
    assert seen["evicted"] is evicted, seen
    # The published copy was cold-loaded from the sidecar written before the CLI
    # identity was stamped, so at publish time it carries none; the identity
    # lives only on the outside materialized object.
    assert seen["cached_identity_at_publish"] == (False, None), seen
    # With eviction the admission had to reload the materialized sidecar; without
    # it the cache resident is the published copy.
    assert (admitted["object"] is not seen["cached"]) is evicted, seen
    assert admitted.get("stream_id")
    worker_object = [obj for obj, active in resolved if active == admitted["stream_id"]]
    assert worker_object, (
        "no resolved session object carries this turn's active_stream_id: the "
        "worker settled on a different object than the admission prepared"
    )
    assert worker_object[0] is admitted["object"], (
        "the worker settled on a different object than the admission prepared"
    )
    assert "done" in events, events
    assert [m["content"] for m in disk["messages"]] == [
        "q", "a", "next message", "answer"], disk["messages"]
    # The lock-held reload reads a sidecar written before the CLI identity was
    # stamped, so a settlement on that object must not flush the identity away.
    assert disk.get("is_cli_session") is True, "CLI identity was flushed on settlement"
    assert disk.get("source_tag") == "tui", "CLI source_tag was flushed on settlement"
