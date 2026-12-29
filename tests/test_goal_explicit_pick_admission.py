"""Goal explicit-pick intent must reach the canonical admitted session.

Real code: _handle_goal_command, _start_run, _start_chat_stream_for_session,
the LRU eviction, Session.save/load, and api.config.resolve_model_provider.
Stand-ins: the goal manager, CSRF/profile lookup, and the worker body (the
launch is captured but never executed).
"""

import copy
import io
import json
import time
from collections import OrderedDict

import pytest

SID, OTHER = "goal-conv-a", "goal-conv-b"
MODEL = "openai/gpt-5.4"
PROVIDER = "custom"
BASE_URL = "https://proxy.example.com/v1"
OLD_SIGNATURE = "previous-selection-signature"


class _Handler:
    def __init__(self, body=None, tmp_path=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.status, self.body, self.wfile = None, bytearray(), self
        self.tmp_path = tmp_path
        self.rfile = io.BytesIO(raw)
        self.headers = {
            "Content-Length": str(len(raw)),
            "Content-Type": "application/json",
        }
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


class _FakeState:
    def __init__(self, goal):
        self.goal = goal
        self.status = "active"
        self.turns_used = 0
        self.max_turns = 20
        self.last_verdict = None
        self.last_reason = None
        self.paused_reason = None


class _FakeGoalManager:
    states = {}

    def __init__(self, session_id, default_max_turns=20):
        self.session_id = session_id
        self.default_max_turns = default_max_turns
        self.state = self.states.get(session_id)

    def set(self, goal):
        state = _FakeState(goal)
        self.states[self.session_id] = state
        self.state = state
        return state

    def clear(self):
        self.states[self.session_id] = None
        self.state = None

    def has_goal(self):
        return self.state is not None

    def is_active(self):
        return self.state is not None and self.state.status == "active"

    def status_line(self):
        return "No active goal. Set one with /goal <text>."


def _clear_stream_state(config, models, routes):
    for registry in (
        getattr(models, "STREAMS", None),
        getattr(config, "ACTIVE_RUNS", None),
        getattr(config, "STREAM_SESSION_OWNERS", None),
        getattr(config, "STREAM_GOAL_RELATED", None),
        getattr(config, "SESSION_WRITEBACK_OWNERS", None),
        getattr(routes, "STREAMS", None),
    ):
        if registry is not None:
            registry.clear()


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
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda _sid: False)
    monkeypatch.setattr(config, "get_sessions_cache_max", lambda *a, **k: 1)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: workspace)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: config.cfg)
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda _s, _p: (None, None, config.cfg))

    # A cold, undeclared custom-proxy catalog: the persisted signature is the
    # only evidence that can preserve the vendor prefix in this state.
    monkeypatch.setitem(config.cfg, "model", {
        "provider": PROVIDER,
        "default": "unrelated-default",
        "base_url": BASE_URL,
    })
    monkeypatch.setitem(config.cfg, "custom_providers", [])
    monkeypatch.setitem(config.cfg, "providers", {})
    for name in (
        "_available_models_cache",
        "_available_models_cache_source_fingerprint",
        "_advertised_model_ids_memo",
        "_models_cache_provenance",
    ):
        monkeypatch.setattr(config, name, getattr(config, name))
    config._available_models_cache = None
    config._advertised_model_ids_memo = None
    config._sync_models_cache_provenance()

    import api.runtime_adapter as runtime_adapter

    monkeypatch.delenv("HERMES_WEBUI_RUNTIME_ADAPTER", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_RUNNER_BASE_URL", raising=False)
    monkeypatch.setattr(runtime_adapter, "runtime_adapter_enabled", lambda: False)
    monkeypatch.setattr(runtime_adapter, "runtime_adapter_runner_enabled", lambda: False)

    from api import goals

    _FakeGoalManager.states = {}
    monkeypatch.setattr(goals, "GoalManager", _FakeGoalManager)
    monkeypatch.setattr(goals, "_default_max_turns", lambda: 20)

    def restore_goal_state(session_id, snapshot, *, profile_home=None):
        _FakeGoalManager.states[session_id] = copy.deepcopy(snapshot)

    monkeypatch.setattr(goals, "restore_goal_state", restore_goal_state)

    for sid in (SID, OTHER):
        session = models.Session(
            session_id=sid,
            title=f"Title {sid}",
            profile="default",
            workspace=str(tmp_path),
            model=MODEL,
            model_provider=PROVIDER,
        )
        session.model_explicit_pick_signature = OLD_SIGNATURE
        session.messages = [
            {"role": "user", "content": "q", "timestamp": 1},
            {"role": "assistant", "content": "a", "timestamp": 2},
        ]
        session.save(touch_updated_at=False)
    sessions.clear()
    config.SESSION_AGENT_CACHE.clear()
    _clear_stream_state(config, models, routes)

    yield directory, sessions

    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()
    _clear_stream_state(config, models, routes)


def _capture_worker(monkeypatch):
    import api.routes as routes

    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    return calls


def _await_launch(calls, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    return bool(calls)


def _install_gap(monkeypatch, scenario):
    import api.routes as routes

    real_resolve = routes.get_session
    seen = {}

    def resolve_then_gap(sid, *args, **kwargs):
        session = real_resolve(sid, *args, **kwargs)
        if sid == SID and "outside" not in seen:
            seen["outside"] = session
            scenario(seen)
        return session

    monkeypatch.setattr(routes, "get_session", resolve_then_gap)
    return seen


def _evict(seen):
    import api.models as models

    models.get_session(OTHER)
    seen["evicted"] = SID not in models.SESSIONS


def _publish_replacement(seen):
    import api.models as models

    with models.LOCK:
        models.SESSIONS.pop(SID, None)
    replacement = models.get_session(SID)
    seen["replacement"] = replacement
    seen["canonical_is_outside"] = replacement is seen["outside"]


def _goal(handler, *, explicit=True):
    import api.routes as routes

    body = {
        "session_id": SID,
        "profile": "default",
        "args": "ship the feature",
        "workspace": str(handler.tmp_path),
        "model": MODEL,
        "model_provider": PROVIDER,
    }
    if explicit:
        body["explicit_model_pick"] = True
    routes._handle_goal_command(handler, body)
    return json.loads(bytes(handler.body))


def _cold_worker_resolution(session):
    """Replay the worker's persisted-signature decision through the real resolver."""
    import api.config as config
    from api.models import model_explicit_pick_signature

    picked = getattr(session, "model_explicit_pick_signature", None)
    current = model_explicit_pick_signature(session.model, session.model_provider)
    explicitly_picked = bool(picked) and picked == current
    return config.resolve_model_provider(
        config.model_with_provider_context(session.model, session.model_provider),
        explicitly_picked=explicitly_picked,
    )


def _assert_persisted_pick(directory, sessions):
    import api.models as models
    from api.models import model_explicit_pick_signature

    expected_signature = model_explicit_pick_signature(MODEL, PROVIDER)
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    resident = sessions.get(SID)
    loaded = models.Session.load(SID)
    assert resident is not None
    for label, session in (("disk", disk), ("resident", resident), ("reload", loaded)):
        signature = (
            session.get("model_explicit_pick_signature")
            if isinstance(session, dict)
            else session.model_explicit_pick_signature
        )
        assert signature == expected_signature, f"{label} lost the explicit-pick signature"
    # The worker's subsequent get_session() must resolve the admitted object,
    # not a second cache object without this turn's explicit-pick intent.
    assert models.get_session(SID) is resident

    resolved_model, resolved_provider, resolved_base_url = _cold_worker_resolution(loaded)
    assert (resolved_model, resolved_provider, resolved_base_url) == (
        MODEL,
        PROVIDER,
        BASE_URL,
    ), "the persisted signature did not preserve the cold custom-proxy namespace"

    # Control: the same cold route without signature evidence must still take
    # the legacy redundant-prefix strip, proving the assertion above is causal.
    unsigned = copy.copy(loaded)
    unsigned.model_explicit_pick_signature = None
    assert _cold_worker_resolution(unsigned)[0] == "gpt-5.4"


def _record_admitted(monkeypatch):
    import api.routes as routes

    real_prepare = routes._prepare_chat_start_session_for_stream
    admitted = {}

    def prepare(session, **kwargs):
        result = real_prepare(session, **kwargs)
        admitted["object"] = session
        return result

    monkeypatch.setattr(routes, "_prepare_chat_start_session_for_stream", prepare)
    return admitted


def test_goal_explicit_pick_survives_lru_eviction_and_cold_reload(store, monkeypatch, tmp_path):
    import api.routes as routes

    directory, sessions = store
    calls = _capture_worker(monkeypatch)
    seen = _install_gap(monkeypatch, _evict)
    admitted = _record_admitted(monkeypatch)

    # Count the real callback at the shared start-run seam: the intent must be
    # applied exactly once, to the same canonical object admission prepares.
    real_start = routes._start_run
    hook_calls = []

    def start_with_counted_hook(session, **kwargs):
        callback = kwargs.get("on_admitted")
        if callback is None:
            # Let the pre-fix tree reach its real persistence assertion; the
            # reverse-break must fail on the lost signature, not probe setup.
            return real_start(session, **kwargs)

        def counted_hook(canonical, stream_id=None):
            hook_calls.append((canonical, stream_id))
            return callback(canonical, stream_id)

        kwargs["on_admitted"] = counted_hook
        return real_start(session, **kwargs)

    monkeypatch.setattr(routes, "_start_run", start_with_counted_hook)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler)

    assert handler.status == 200, bytes(handler.body)
    assert payload["stream_id"]
    assert _await_launch(calls)
    assert len(calls) == 1
    assert seen["evicted"] is True
    assert admitted["object"] is not seen["outside"]
    assert sessions[SID] is admitted["object"]
    _assert_persisted_pick(directory, sessions)
    assert len(hook_calls) == 1
    assert hook_calls[0][0] is admitted["object"]


def test_goal_explicit_pick_resident_control(store, monkeypatch, tmp_path):
    directory, sessions = store
    calls = _capture_worker(monkeypatch)
    seen = _install_gap(monkeypatch, lambda _seen: None)
    admitted = _record_admitted(monkeypatch)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler)

    assert handler.status == 200, bytes(handler.body)
    assert payload["stream_id"]
    assert _await_launch(calls)
    assert len(calls) == 1
    assert SID in sessions
    assert admitted["object"] is seen["outside"]
    _assert_persisted_pick(directory, sessions)


def test_goal_explicit_pick_reaches_replacement_resident(store, monkeypatch, tmp_path):
    directory, sessions = store
    calls = _capture_worker(monkeypatch)
    seen = _install_gap(monkeypatch, _publish_replacement)
    admitted = _record_admitted(monkeypatch)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler)

    assert handler.status == 200, bytes(handler.body)
    assert payload["stream_id"]
    assert _await_launch(calls)
    assert seen["canonical_is_outside"] is False
    assert admitted["object"] is seen["replacement"]
    assert admitted["object"] is not seen["outside"]
    _assert_persisted_pick(directory, sessions)


def test_goal_explicit_pick_preserves_concurrent_rename_and_draft(store, monkeypatch, tmp_path):
    import urllib.parse

    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = _capture_worker(monkeypatch)

    def rename_and_draft(seen):
        with models.LOCK:
            models.SESSIONS.pop(SID, None)
        rename = _Handler({"session_id": SID, "title": "Concurrent title"})
        routes.handle_post(rename, urllib.parse.urlparse("/api/session/rename"))
        assert rename.status == 200, bytes(rename.body)
        draft = _Handler({"session_id": SID, "text": "half-typed"})
        routes.handle_post(draft, urllib.parse.urlparse("/api/session/draft"))
        assert draft.status == 200, bytes(draft.body)
        seen["replacement"] = sessions[SID]
        assert seen["replacement"] is not seen["outside"]

    seen = _install_gap(monkeypatch, rename_and_draft)
    admitted = _record_admitted(monkeypatch)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler)

    assert handler.status == 200, bytes(handler.body)
    assert payload["stream_id"]
    assert _await_launch(calls)
    assert admitted["object"] is seen["replacement"]
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert disk["title"] == "Concurrent title"
    assert (disk.get("composer_draft") or {}).get("text") == "half-typed"
    _assert_persisted_pick(directory, sessions)


def test_rejected_goal_admission_does_not_persist_explicit_pick(store, monkeypatch, tmp_path):
    import api.models as models
    import api.routes as routes

    directory, sessions = store
    calls = _capture_worker(monkeypatch)

    def evict_with_active_stream(seen):
        _evict(seen)
        active = models.Session.load(SID)
        active.active_stream_id = "other-stream"
        active.save(touch_updated_at=False)
        models.get_session(SID)

    seen = _install_gap(monkeypatch, evict_with_active_stream)
    monkeypatch.setattr(routes, "_active_stream_blocks_chat_start", lambda *_a, **_k: True)
    admitted = _record_admitted(monkeypatch)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler)

    assert handler.status == 409, bytes(handler.body)
    assert payload["error"] == "session already has an active stream"
    assert not calls
    assert not admitted, "a refused admission must not run on_admitted"
    # Preserve the pre-existing lock-outside stamp, but never persist it for a
    # turn that was not admitted.
    from api.models import model_explicit_pick_signature

    assert seen["outside"].model_explicit_pick_signature == model_explicit_pick_signature(MODEL, PROVIDER)
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    resident = sessions.get(SID)
    assert disk["model_explicit_pick_signature"] == OLD_SIGNATURE
    assert resident is not None
    assert resident.model_explicit_pick_signature == OLD_SIGNATURE


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted", "resident"])
def test_failed_goal_launch_restores_pre_launch_signature(store, monkeypatch, tmp_path, evicted):
    import api.routes as routes

    directory, sessions = store
    calls = _capture_worker(monkeypatch)
    seen = _install_gap(monkeypatch, _evict if evicted else lambda _seen: None)
    admitted = _record_admitted(monkeypatch)

    real_thread = routes.threading.Thread

    class _BoomThread(real_thread):
        def __init__(self, *args, **kwargs):
            if kwargs.get("target") is routes._run_agent_streaming:
                raise RuntimeError("worker launch failed")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(routes.threading, "Thread", _BoomThread)
    handler = _Handler(tmp_path=tmp_path)

    with pytest.raises(RuntimeError, match="worker launch failed"):
        _goal(handler)

    assert not calls
    if evicted:
        assert admitted["object"] is not seen["outside"]
    else:
        assert admitted["object"] is seen["outside"]
    # The launch snapshot is taken AFTER the handler's lock-outside stamp. An
    # evicted start therefore restores the disk's old signature; a resident
    # start restores the already-stamped signature, preserving existing failure
    # semantics rather than inventing an extra rollback.
    from api.models import model_explicit_pick_signature

    expected = OLD_SIGNATURE if evicted else model_explicit_pick_signature(MODEL, PROVIDER)
    assert _FakeGoalManager.states[SID] is None, "the failed kickoff must restore the prior goal state"
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    resident = sessions.get(SID)
    assert disk["model_explicit_pick_signature"] == expected
    assert disk.get("pending_user_message") is None
    assert disk.get("active_stream_id") is None
    assert resident is not None
    assert resident.model_explicit_pick_signature == expected
    assert resident.pending_user_message is None
    assert resident.active_stream_id is None


def test_goal_without_explicit_pick_preserves_previous_signature(store, monkeypatch, tmp_path):
    import api.models as models

    directory, sessions = store
    calls = _capture_worker(monkeypatch)
    seen = _install_gap(monkeypatch, _evict)
    handler = _Handler(tmp_path=tmp_path)

    payload = _goal(handler, explicit=False)

    assert handler.status == 200, bytes(handler.body)
    assert payload["stream_id"]
    assert _await_launch(calls)
    assert seen["evicted"] is True
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    resident = sessions.get(SID)
    loaded = models.Session.load(SID)
    assert disk["model_explicit_pick_signature"] == OLD_SIGNATURE
    assert resident.model_explicit_pick_signature == OLD_SIGNATURE
    assert loaded.model_explicit_pick_signature == OLD_SIGNATURE
    assert _cold_worker_resolution(loaded)[0] == "gpt-5.4"
