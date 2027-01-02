"""POST /api/goal retags an empty chat to the requested profile.

The goal handler resolves the session outside the session lock and retags it
(profile claim); the kickoff admission re-resolves the canonical object under
that lock. If the LRU evicted the outside object in between, the canonical
object loaded from disk still carries the previous owner -- saving it reverts
the retag. The claim must travel as an admission intent applied to the
canonical object.

Real code: _handle_goal_command, _retag_empty_session_profile, _start_run,
_start_chat_stream_for_session and the session store. Stand-ins: the goal
manager, CSRF/profile lookup, and the worker launch (captured, never run).
"""
import copy
import io
import json
from collections import OrderedDict

import pytest

SID = "goal-retag-conv"
MODEL = "openai/gpt-5.4"
PROVIDER = "custom"
BASE_URL = "https://proxy.example.com/v1"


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
    monkeypatch.setattr(routes, "_get_active_profile_name", lambda: "beta")
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: "beta")
    monkeypatch.setattr(routes, "_check_csrf", lambda handler: True)
    monkeypatch.setattr(routes, "_session_is_subagent_view_only", lambda _sid: False)
    monkeypatch.setattr(config, "get_sessions_cache_max", lambda *a, **k: 1)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: workspace)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: config.cfg)
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda _s, _p: (None, None, config.cfg))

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

    session = models.Session(
        session_id=SID,
        title="Untitled",
        profile="alpha",
        workspace=str(tmp_path),
        model=MODEL,
        model_provider=PROVIDER,
    )
    session.messages = []
    session.save(touch_updated_at=False)
    sessions.clear()
    config.SESSION_AGENT_CACHE.clear()
    _clear_stream_state(config, models, routes)

    yield directory, sessions

    config.SESSION_AGENT_CACHE.clear()
    routes._session_list_cache_clear()
    _clear_stream_state(config, models, routes)


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_goal_retag_reaches_the_persisted_session(store, monkeypatch, tmp_path, evicted):
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_get = routes.get_session

    def get_then_gap(sid, *args, **kwargs):
        session = real_get(sid, *args, **kwargs)
        if sid == SID and evicted:
            # LRU eviction (cap 1): the outside object leaves the cache before
            # admission re-resolves the canonical one under the session lock.
            sessions.pop(sid, None)
        return session

    monkeypatch.setattr(routes, "get_session", get_then_gap)

    handler = _Handler(tmp_path=tmp_path)
    routes._handle_goal_command(handler, {
        "session_id": SID,
        "profile": "beta",
        "args": "ship the feature",
        "workspace": str(tmp_path),
        "model": MODEL,
        "model_provider": PROVIDER,
    })
    assert handler.status == 200, bytes(handler.body)
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert disk.get("profile") == "beta", (
        "the requested profile claim was lost: the persisted session reverted to "
        f"{disk.get('profile')!r}"
    )


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
@pytest.mark.parametrize(
    "blocker",
    ["pending_user_message", "pinned"],
    ids=["concurrent-writer-pending", "concurrent-writer-pinned"],
)
def test_goal_refuses_retag_when_session_becomes_nonempty_or_pinned(
    store, monkeypatch, tmp_path, evicted, blocker
):
    """A concurrent writer filling/pinning the session after the eligibility
    check must refuse the goal retag (409) instead of overwriting the owner.

    Same shape as the chat-start contract: the re-apply of the profile claim
    on the canonical admitted object re-runs the emptiness/pin checks under
    the session lock (no same_owner short-circuit -- with no eviction the
    admitted object IS the outside one, already carrying the new profile) and
    refuses, leaving the persisted owner, the canonical object and the pending
    message untouched, and no goal kickoff running.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))

    real_get = routes.get_session

    def get_then_gap(sid, *args, **kwargs):
        session = real_get(sid, *args, **kwargs)
        if sid == SID and evicted:
            # LRU eviction (cap 1): the outside object leaves the cache before
            # admission re-resolves the canonical one under the session lock.
            sessions.pop(sid, None)
        return session

    monkeypatch.setattr(routes, "get_session", get_then_gap)

    injected = {}
    real_under_lock = routes._resolve_session_under_lock

    def resolve_under_lock_then_blocker(sid, outside=None):
        canonical = real_under_lock(sid, outside)
        if sid == SID and not injected:
            injected["done"] = True
            if blocker == "pending_user_message":
                canonical.pending_user_message = "concurrent writer prompt"
            else:
                canonical.pinned = True
        return canonical

    monkeypatch.setattr(routes, "_resolve_session_under_lock", resolve_under_lock_then_blocker)

    handler = _Handler(tmp_path=tmp_path)
    routes._handle_goal_command(handler, {
        "session_id": SID,
        "profile": "beta",
        "args": "ship the feature",
        "workspace": str(tmp_path),
        "model": MODEL,
        "model_provider": PROVIDER,
    })
    assert handler.status == 409, bytes(handler.body)
    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert disk.get("profile") == "alpha", (
        "the goal retag overwrote a session a concurrent writer had just filled/pinned: "
        f"persisted profile is {disk.get('profile')!r}"
    )
    # The canonical object must not carry the lock-outside retag residue.
    resident = sessions.get(SID)
    if resident is not None:
        assert getattr(resident, "profile", None) == "alpha", (
            f"canonical profile is {getattr(resident, 'profile', None)!r}, not alpha"
        )
    assert calls == [], "a goal kickoff worker was launched for a refused retag"
    if blocker == "pending_user_message":
        if resident is not None:
            assert getattr(resident, "pending_user_message", None) == "concurrent writer prompt", (
                "the refused kickoff overwrote the concurrent writer's pending message"
            )
        assert disk.get("pending_user_message") != "ship the feature", (
            "the refused kickoff's prompt leaked into the persisted pending state"
        )


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_goal_preserves_a_concurrent_owner_claim(store, monkeypatch, tmp_path, evicted):
    """A third-party profile claim in the goal kickoff gap must win.

    Frozen master admits the kickoff and preserves the concurrent owner; the
    repaired head may refuse, but must not replace that owner with the
    stale requested profile.
    """
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_retag = routes._retag_empty_session_profile
    injected = {}

    def retag_then_concurrent_claim(session, requested_profile):
        result = real_retag(session, requested_profile)
        if session.session_id == SID and result[1] == "retagged" and not injected:
            injected["done"] = True
            session.profile = "gamma"
            session.save(touch_updated_at=False)
            if evicted:
                sessions.pop(SID, None)
        return result

    monkeypatch.setattr(routes, "_retag_empty_session_profile", retag_then_concurrent_claim)

    handler = _Handler(tmp_path=tmp_path)
    routes._handle_goal_command(handler, {
        "session_id": SID,
        "profile": "beta",
        "args": "ship the feature",
        "workspace": str(tmp_path),
        "model": MODEL,
        "model_provider": PROVIDER,
    })

    disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
    assert disk.get("profile") == "gamma", (
        "goal kickoff overwrote the concurrent owner claim: "
        f"status={handler.status}, persisted profile={disk.get('profile')!r}"
    )
    resident = sessions.get(SID)
    if resident is not None:
        assert getattr(resident, "profile", None) == "gamma"
    if handler.status is not None and int(handler.status) >= 400:
        assert calls == [], "a goal worker was launched for the refused retag"


@pytest.mark.parametrize("evicted", [True, False], ids=["evicted-in-gap", "resident"])
def test_goal_external_refusal_leaves_no_retag_residue(store, monkeypatch, tmp_path, evicted):
    """A goal retag refused after externalisation must roll its residue back."""
    import api.routes as routes

    directory, sessions = store
    calls = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *a, **k: calls.append((a, k)))
    real_retag = routes._retag_empty_session_profile
    injected = {}

    def retag_then_externalise(session, requested_profile):
        result = real_retag(session, requested_profile)
        if session.session_id == SID and result[1] == "retagged" and not injected:
            injected["done"] = True
            session.raw_source = "cli"
            session.save(touch_updated_at=False)
            if evicted:
                sessions.pop(SID, None)
        return result

    monkeypatch.setattr(routes, "_retag_empty_session_profile", retag_then_externalise)

    handler = _Handler(tmp_path=tmp_path)
    routes._handle_goal_command(handler, {
        "session_id": SID,
        "profile": "beta",
        "args": "ship the feature",
        "workspace": str(tmp_path),
        "model": MODEL,
        "model_provider": PROVIDER,
    })

    if handler.status is not None and int(handler.status) >= 400:
        disk = json.loads((directory / f"{SID}.json").read_text(encoding="utf-8"))
        assert disk.get("profile") == "alpha", (
            "a refused goal retag left its lock-outside profile on disk: "
            f"status={handler.status}, persisted profile={disk.get('profile')!r}"
        )
        resident = sessions.get(SID)
        if resident is not None:
            assert getattr(resident, "profile", None) == "alpha"
        assert calls == [], "a goal worker was launched for the refused external retag"
