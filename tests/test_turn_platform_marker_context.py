"""Each chat turn keeps its session platform marker for the whole turn.

Turn-start writes ``HERMES_SESSION_PLATFORM`` into the shared ``os.environ``
and every turn puts back the value it saw at its own start when it ends. When
two chats overlap, the one that ends first therefore removes the marker while
the other is still running. Each turn now also binds the marker in its own
context (``gateway.session_context._SESSION_PLATFORM``), which the Agent's
reader (``get_session_env``) checks before the environment.

The tests drive the real streaming worker (``_run_agent_streaming``) and the
real synchronous route (``_handle_chat_sync``) with an Agent double, and read
the marker through the Agent's own reader from inside the later turn. Where
the shared environment copy is gone at that moment, the overlap tests check
that too, so it is the context binding alone that keeps the marker. When the
later turn ends first, the shared copy survives and the test checks that the
context binding agrees with it.
"""

from __future__ import annotations

import contextvars
import os
import queue
import sys
import threading
import types
import uuid
from unittest import mock

import pytest

import api.config as config
import api.models as models
import api.state_sync as state_sync
import api.streaming as streaming
from api.models import Session

_MARKER = "HERMES_SESSION_PLATFORM"
_WAIT = 20

# Every environment key a turn writes and restores. Registered with
# setenv + delenv so the fixture's undo puts back whatever was there before.
_TURN_ENV_KEYS = (
    _MARKER,
    "HERMES_EXEC_ASK",
    "HERMES_SESSION_KEY",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_CHAT_ID",
    "TERMINAL_CWD",
)


def _session_context():
    return pytest.importorskip("gateway.session_context", reason="hermes-agent not installed")


class _FakeSessionDB:
    def __init__(self):
        self.rows = {}

    def create_session(self, session_id, source="webui", cwd=None, **_kw):
        self.rows.setdefault(session_id, {"id": session_id, "source": source, "cwd": cwd})

    def get_session(self, session_id):
        row = self.rows.get(session_id)
        return dict(row) if row else None

    def update_session_cwd(self, session_id, cwd, *_a, **_kw):
        row = self.rows.get(session_id)
        if row is None:
            return None
        row["cwd"] = cwd
        return 1

    def close(self):
        pass


class _Turns:
    """Per-session scripts the Agent double runs inside ``run_conversation``.

    A script returns the outcome of its turn: ``success``, ``error`` (the
    Agent reports a provider error), ``raise`` (the Agent raises) or
    ``cancel`` (the user stops the turn while it runs).
    """

    def __init__(self):
        self.scripts = {}
        self.threads = {}
        self.after = {}
        # Each test gets fresh session ids: the worker keeps per-session
        # state in process-wide registries between tests.
        self.run_id = uuid.uuid4().hex[:8]

    def sid(self, name):
        return f"{name}-{self.run_id}"

    def name_of(self, sid):
        return sid.rsplit("-", 1)[0]

    def agent_class(self):
        turns = self

        class _Agent:
            def __init__(self, **kwargs):
                self.session_id = kwargs.get("session_id")
                self._session_db = None
                self.stream_delta_callback = kwargs.get("stream_delta_callback")
                self.session_prompt_tokens = 0
                self.session_completion_tokens = 0
                self.session_estimated_cost_usd = 0.0
                self.context_compressor = None
                self._last_error = None
                self.ephemeral_system_prompt = None

            def run_conversation(self, **kwargs):
                history = list(kwargs.get("conversation_history") or [])
                outcome = turns.scripts[turns.name_of(self.session_id)]() or "success"
                if outcome == "raise":
                    raise RuntimeError("provider exploded")
                if outcome == "error":
                    return {"messages": history, "error": {"error": {
                        "type": "authentication_error", "status_code": 401,
                        "code": "auth_unavailable", "message": "token invalidated"}}}
                if outcome == "cancel":
                    config.CANCEL_FLAGS[f"stream-{self.session_id}"].set()
                user = kwargs.get("persist_user_message") or "hi"
                return {
                    "status": "ok",
                    "messages": history + [
                        {"role": "user", "content": user},
                        {"role": "assistant", "content": "ok"},
                    ],
                    "final_response": "ok",
                    "completed": True,
                }

            def interrupt(self, _message):
                pass

        return _Agent

    def start_streamed(self, name, workspace):
        """Start a real streaming worker for turn *name* in its own thread."""
        sid = self.sid(name)
        stream_id = f"stream-{sid}"
        session = Session(session_id=sid, title="t")
        session.messages, session.context_messages = [], []
        session.pending_user_message = "hi"
        session.pending_started_at = 1.0
        session.active_stream_id = stream_id
        session.workspace = str(workspace)
        session.save()
        models.SESSIONS[sid] = session
        config.STREAMS[stream_id] = queue.Queue()
        config.STREAM_PARTIAL_TEXT[stream_id] = ""

        def _target():
            try:
                streaming._run_agent_streaming(
                    session_id=sid, msg_text="hi", model="test-model",
                    workspace=str(workspace), stream_id=stream_id,
                )
            finally:
                # Same thread, after the worker returned: what is left bound.
                sc = sys.modules.get("gateway.session_context")
                var = getattr(sc, "_SESSION_PLATFORM", None)
                self.after[name] = var.get() if var is not None else None

        thread = threading.Thread(target=_target, name=f"turn-{sid}", daemon=True)
        self.threads[name] = thread
        thread.start()
        return thread

    def ended(self, name):
        thread = self.threads[name]
        thread.join(timeout=_WAIT)
        return not thread.is_alive()


def _observe():
    """The marker as the running turn sees it: the Agent's reader, plus the
    shared environment copy on its own."""
    sc = _session_context()
    return sc.get_session_env(_MARKER, ""), os.environ.get(_MARKER)


@pytest.fixture
def turns(tmp_path, monkeypatch):
    for key in _TURN_ENV_KEYS:
        monkeypatch.setenv(key, "x")
        monkeypatch.delenv(key)
    sc = sys.modules.get("gateway.session_context")
    if sc is not None and hasattr(sc, "_SESSION_PLATFORM"):
        assert sc._SESSION_PLATFORM.get() is sc._UNSET

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(streaming, "_attempt_credential_self_heal", lambda *a, **k: None)
    db = _FakeSessionDB()
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: db)
    registries = (config.STREAMS, config.CANCEL_FLAGS, config.AGENT_INSTANCES,
                  config.STREAM_PARTIAL_TEXT, config.SESSION_AGENT_LOCKS, models.SESSIONS)
    for registry in registries:
        registry.clear()

    fake_runtime = types.ModuleType("hermes_cli.runtime_provider")
    fake_runtime.resolve_runtime_provider = lambda requested=None, **_kw: {
        "provider": requested or "test-provider", "api_key": "synthetic-key", "base_url": None,
    }
    fake_cli = types.ModuleType("hermes_cli")
    fake_cli.runtime_provider = fake_runtime
    fake_state = types.ModuleType("hermes_state")
    fake_state.SessionDB = mock.Mock(return_value=None)
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.runtime_provider", fake_runtime)
    monkeypatch.setitem(sys.modules, "hermes_state", fake_state)

    t = _Turns()
    agent_cls = t.agent_class()
    monkeypatch.setattr(streaming, "get_session", lambda sid, *a, **k: models.SESSIONS[sid])
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda *a, **k: agent_cls)
    monkeypatch.setattr(streaming, "resolve_model_provider",
                        lambda *a, **k: ("test-model", "test-provider", None))
    monkeypatch.setattr(config, "get_config", lambda: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **k: [])

    workspace = tmp_path / "ws"
    workspace.mkdir()
    t.workspace = workspace
    t.agent_cls = agent_cls
    t.monkeypatch = monkeypatch
    t.state_dir = state_dir
    yield t
    for name in list(t.threads):
        t.ended(name)
    state_sync.drain_cwd_syncs()
    for registry in registries:
        registry.clear()


def _wait(event, what):
    assert event.wait(timeout=_WAIT), f"timed out waiting for {what}"


# ── streamed route ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("first_outcome", ["success", "error", "raise", "cancel"])
def test_streamed_turn_keeps_marker_after_an_earlier_overlapping_turn_ends(turns, first_outcome):
    """A starts, B starts while A runs, A ends (however it ends): B still
    reads ``'webui'`` through the Agent's reader."""
    _session_context()
    a_running, b_running = threading.Event(), threading.Event()
    seen = {}

    def turn_a():
        a_running.set()
        _wait(b_running, "turn B to start")
        return first_outcome

    def turn_b():
        b_running.set()
        assert turns.ended("a"), "turn A did not end"
        seen["b"] = _observe()

    turns.scripts.update(a=turn_a, b=turn_b)
    turns.start_streamed("a", turns.workspace)
    _wait(a_running, "turn A to start")
    turns.start_streamed("b", turns.workspace)
    assert turns.ended("b"), "turn B did not end"

    reader_value, env_value = seen["b"]
    assert env_value is None, "precondition: turn A's end removed the shared copy"
    assert reader_value == "webui"


def test_streamed_turn_started_first_keeps_marker_when_the_later_turn_ends_first(turns):
    """B starts first, A starts while B runs, A ends first: B still reads
    ``'webui'`` (A's end writes back the value it saw, so the shared copy
    survives here; the context binding agrees with it)."""
    _session_context()
    b_running, a_running = threading.Event(), threading.Event()
    seen = {}

    def turn_b():
        b_running.set()
        _wait(a_running, "turn A to start")
        assert turns.ended("a"), "turn A did not end"
        seen["b"] = _observe()

    def turn_a():
        a_running.set()

    turns.scripts.update(a=turn_a, b=turn_b)
    turns.start_streamed("b", turns.workspace)
    _wait(b_running, "turn B to start")
    turns.start_streamed("a", turns.workspace)
    assert turns.ended("b"), "turn B did not end"
    assert seen["b"] == ("webui", "webui")


def test_three_overlapping_streamed_turns_keep_their_marker(turns):
    """A, B and C overlap. After A ends, B and C both read ``'webui'``;
    after B ends too, C still does."""
    _session_context()
    started = {sid: threading.Event() for sid in "abc"}
    release_b = threading.Event()
    c_checked_once = threading.Event()
    seen = {}

    def turn_a():
        started["a"].set()
        _wait(started["c"], "turn C to start")

    def turn_b():
        started["b"].set()
        assert turns.ended("a"), "turn A did not end"
        seen["b"] = _observe()
        _wait(release_b, "the test to end turn B")

    def turn_c():
        started["c"].set()
        assert turns.ended("a"), "turn A did not end"
        seen["c_after_a"] = _observe()
        c_checked_once.set()
        assert turns.ended("b"), "turn B did not end"
        seen["c_after_b"] = _observe()

    turns.scripts.update(a=turn_a, b=turn_b, c=turn_c)
    for sid in "abc":
        turns.start_streamed(sid, turns.workspace)
        _wait(started[sid], f"turn {sid.upper()} to start")
    _wait(c_checked_once, "turn C to read the marker")
    release_b.set()
    assert turns.ended("c"), "turn C did not end"

    assert seen["b"] == ("webui", None)
    assert seen["c_after_a"] == ("webui", None)
    assert seen["c_after_b"][0] == "webui"


def test_streamed_turn_releases_marker_from_its_context_when_it_ends(turns):
    _session_context()
    seen = {}

    def turn():
        seen["inside"] = _session_context()._SESSION_PLATFORM.get()

    turns.scripts["solo"] = turn
    turns.start_streamed("solo", turns.workspace)
    assert turns.ended("solo")
    sc = _session_context()
    assert seen["inside"] == "webui"
    assert turns.after["solo"] is sc._UNSET


def test_marker_binding_stays_inside_the_turn(turns):
    """Code outside the turn (another thread with its own context, such as a
    scheduled job) does not see the turn's binding: it keeps reading the
    environment, as before."""
    sc = _session_context()
    seen = {}

    def turn():
        def outside():
            seen["outside"] = sc._SESSION_PLATFORM.get()

        other = threading.Thread(target=outside)
        other.start()
        other.join(timeout=_WAIT)
        seen["inside"] = sc._SESSION_PLATFORM.get()

    turns.scripts["solo"] = turn
    turns.start_streamed("solo", turns.workspace)
    assert turns.ended("solo")
    assert seen == {"outside": sc._UNSET, "inside": "webui"}


# ── synchronous route ───────────────────────────────────────────────────────


class _Handler:
    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = types.SimpleNamespace(write=lambda _body: None)

    def send_response(self, status):
        self.status = status

    def send_header(self, _name, _value):
        return None

    def end_headers(self):
        return None


def _drive_sync_chat(turns, name, agent_cls=None):
    import api.routes as routes

    sid = turns.sid(name)
    mp = turns.monkeypatch
    mp.setattr(routes, "SESSION_INDEX_FILE", turns.state_dir / "session_index.json")
    mp.setattr(routes, "get_session", models.get_session)
    mp.setattr(routes, "title_from", models.title_from)
    mp.setattr(routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    mp.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: turns.workspace)
    mp.setattr(routes, "load_settings", lambda: {})
    mp.setattr(routes, "_resolve_cli_toolsets", lambda: [])
    mp.setattr(routes, "_agent_runtime_barrier_response", lambda **_k: None)
    mp.setitem(sys.modules, "run_agent",
               types.SimpleNamespace(AIAgent=agent_cls or turns.agent_cls))

    session = Session(
        session_id=sid, workspace=str(turns.workspace), messages=[], context_messages=[],
        model="test-model", model_provider="test-provider",
    )
    session.save(touch_updated_at=False)
    models.SESSIONS[sid] = session
    handler = _Handler()
    routes._handle_chat_sync(
        handler, {"session_id": sid, "message": "hi", "workspace": str(turns.workspace)}
    )
    return handler


def test_sync_turn_keeps_marker_after_an_earlier_overlapping_streamed_turn_ends(turns):
    """A streamed turn A starts, the synchronous turn B starts while A runs,
    A ends: B still reads ``'webui'``."""
    _session_context()
    a_running, b_running = threading.Event(), threading.Event()
    seen = {}

    def turn_a():
        a_running.set()
        _wait(b_running, "sync turn B to start")

    def turn_b():
        b_running.set()
        assert turns.ended("a"), "turn A did not end"
        seen["b"] = _observe()

    turns.scripts.update(a=turn_a, syncb=turn_b)
    turns.start_streamed("a", turns.workspace)
    _wait(a_running, "turn A to start")
    handler = _drive_sync_chat(turns, "syncb")

    assert handler.status == 200
    reader_value, env_value = seen["b"]
    assert env_value is None, "precondition: turn A's end removed the shared copy"
    assert reader_value == "webui"


def test_sync_turn_releases_marker_from_its_context(turns):
    sc = _session_context()
    seen = {}

    def turn():
        seen["inside"] = sc._SESSION_PLATFORM.get()

    turns.scripts["syncsolo"] = turn
    handler = _drive_sync_chat(turns, "syncsolo")
    assert handler.status == 200
    assert seen["inside"] == "webui"
    assert sc._SESSION_PLATFORM.get() is sc._UNSET


def test_sync_turn_releases_marker_when_the_agent_raises(turns):
    sc = _session_context()
    turns.scripts["syncboom"] = lambda: "raise"
    with pytest.raises(RuntimeError, match="provider exploded"):
        _drive_sync_chat(turns, "syncboom")
    assert sc._SESSION_PLATFORM.get() is sc._UNSET


# ── a child started by a turn ───────────────────────────────────────────────


def _context_propagator():
    """The Agent's helper that starts a thread with the caller's context
    copied in, as it does for a background child."""
    ctx_mod = pytest.importorskip("tools.context", reason="hermes-agent not installed")
    propagate = getattr(ctx_mod, "propagate_context_to_thread", None)
    if propagate is None:
        pytest.skip("installed hermes-agent cannot copy a context into a thread")
    return propagate


def test_child_started_by_a_streamed_turn_keeps_marker_after_the_turn_ends(turns):
    """A child started inside a streamed turn, with the turn's context copied
    in, still reads ``'webui'`` once that turn has ended."""
    _session_context()
    propagate = _context_propagator()
    seen, done = {}, threading.Event()

    def child():
        try:
            assert turns.ended("parent"), "parent turn did not end"
            seen["child"] = _observe()
        finally:
            done.set()

    def turn():
        threading.Thread(target=propagate(child), daemon=True).start()

    turns.scripts["parent"] = turn
    turns.start_streamed("parent", turns.workspace)
    assert turns.ended("parent"), "parent turn did not end"
    _wait(done, "the child to read the marker")

    reader_value, env_value = seen["child"]
    assert env_value is None, "precondition: the turn's end removed the shared copy"
    assert reader_value == "webui"


def test_child_started_by_a_sync_turn_keeps_marker_after_the_turn_ends(turns):
    """The same for a child started inside a synchronous turn."""
    _session_context()
    propagate = _context_propagator()
    seen, done, turn_over = {}, threading.Event(), threading.Event()

    def child():
        try:
            _wait(turn_over, "the sync turn to end")
            seen["child"] = _observe()
        finally:
            done.set()

    def turn():
        threading.Thread(target=propagate(child), daemon=True).start()

    turns.scripts["syncparent"] = turn
    handler = _drive_sync_chat(turns, "syncparent")
    turn_over.set()
    _wait(done, "the child to read the marker")

    assert handler.status == 200
    reader_value, env_value = seen["child"]
    assert env_value is None, "precondition: no shared copy left after the turn"
    assert reader_value == "webui"


# ── background process watcher ──────────────────────────────────────────────


def test_completion_watcher_still_registers_inside_a_turn(monkeypatch):
    """``notify_on_complete`` registers its watcher only when it reads a
    session platform. Inside a turn it now reads ``'webui'`` from the
    context; with no environment copy at all it still registers."""
    sc = _session_context()
    background = pytest.importorskip("tools.terminal_tool_background")
    apply_support = getattr(background, "_apply_async_support", None)
    register = getattr(background, "_register_completion_watcher", None)
    if apply_support is None or register is None:
        pytest.skip("installed hermes-agent has no watcher helpers")
    for key in (_MARKER, "HERMES_SESSION_CHAT_ID"):
        monkeypatch.setenv(key, "x")
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "sid-watch")

    def spawn():
        fields = {attr: "" for attr, _ in background._ROUTING_FIELDS}
        fields.update(id="proc-1", watcher_platform="", watcher_interval=0)
        proc = types.SimpleNamespace(**fields)
        registry = types.SimpleNamespace(pending_watchers=[])
        notify, _patterns = apply_support(proc, {}, True, None)
        if notify and proc.watcher_platform:
            register(registry, proc, "sid-watch")
        return proc, registry.pending_watchers

    def in_turn():
        tokens = streaming._set_turn_session_identity("sid-watch")
        try:
            return spawn()
        finally:
            streaming._reset_turn_session_identity(tokens)

    proc, watchers = contextvars.copy_context().run(in_turn)
    assert proc.watcher_platform == "webui"
    assert proc.watcher_chat_id == "sid-watch"
    assert [w["platform"] for w in watchers] == ["webui"]
    assert watchers[0]["session_key"] == "sid-watch"
    assert sc._SESSION_PLATFORM.get() is sc._UNSET

    # Outside any turn, with no environment copy, nothing is registered.
    proc, watchers = contextvars.copy_context().run(spawn)
    assert proc.watcher_platform == ""
    assert watchers == []


# ── older Agent without the context variable ────────────────────────────────


def _older_session_context(monkeypatch):
    """A ``gateway.session_context`` from before ``_SESSION_PLATFORM`` existed."""
    old = types.ModuleType("gateway.session_context")
    old._SESSION_KEY = contextvars.ContextVar("HERMES_SESSION_KEY")
    old._SESSION_UI_SESSION_ID = contextvars.ContextVar("HERMES_UI_SESSION_ID")
    pkg = types.ModuleType("gateway")
    pkg.session_context = old
    pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "gateway", pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", old)
    return old


def test_binder_skips_the_marker_on_an_agent_without_it(monkeypatch):
    old = _older_session_context(monkeypatch)

    def in_turn():
        tokens = streaming._set_turn_session_identity("sid-old")
        bound = old._SESSION_KEY.get(None)
        streaming._reset_turn_session_identity(tokens)
        return tokens, bound, old._SESSION_KEY.get(None)

    tokens, bound, after = contextvars.copy_context().run(in_turn)
    assert "platform" not in tokens
    assert bound == "sid-old"
    assert after is None


def test_sync_turn_runs_on_an_agent_without_the_marker_variable(turns):
    seen = {}

    def turn():
        seen["ran"] = True

    turns.scripts["syncold"] = turn
    _older_session_context(turns.monkeypatch)
    handler = _drive_sync_chat(turns, "syncold")
    assert handler.status == 200
    assert seen == {"ran": True}
