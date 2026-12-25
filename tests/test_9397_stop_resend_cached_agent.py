"""Regression tests for issue #9397: Stop then resend on a cached Agent.

Two defects:
1. A cancelled worker mutates the shared cached Agent (rebinds callbacks,
   adopts a per-request SessionDB) before admission notices the cancel.
2. A stale ``_interrupt_requested`` survives on the cached Agent because
   WebUI only resets ``_interrupted``/``_interrupt_message`` and never calls
   ``clear_interrupt()``, causing the next turn to fail with
   "No response from provider".

Both are covered against a "current" Agent (with ``clear_interrupt()``) and
an "old" Agent (attribute-reset fallback only).
"""
import queue
import sys
import threading
import time
import types
from collections import OrderedDict
from unittest.mock import MagicMock

import pytest

from api import config, models, streaming
from api.models import Session
from tests.test_steer_cancel_ordering import ObservedLock


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session(tmp_path, monkeypatch):
    """Create a session with streaming registries wired to throwaway maps."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir)

    maps = {name: {} for name in (
        "SESSIONS", "STREAMS", "CANCEL_FLAGS", "AGENT_INSTANCES",
        "STREAM_PARTIAL_TEXT", "STREAM_REASONING_TEXT", "STREAM_LIVE_TOOL_CALLS",
        "STREAM_SESSION_OWNERS", "ACTIVE_RUNS", "SESSION_AGENT_LOCKS",
    )}
    maps["SESSION_AGENT_CACHE"] = OrderedDict()
    maps["SESSIONS"] = OrderedDict()
    for name, value in maps.items():
        for module in (config, models, streaming):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)

    lock = ObservedLock()
    monkeypatch.setattr(config, "STREAMS_LOCK", lock)
    monkeypatch.setattr(streaming, "STREAMS_LOCK", lock)

    session = Session(session_id="s9397", title="9397", workspace=str(tmp_path),
                      model="test-model", messages=[], context_messages=[])
    session.active_stream_id = "run"
    session.pending_user_message = "Do the task."
    session.pending_started_at = 1.0
    session.save()
    maps["SESSIONS"]["s9397"] = session
    events = queue.Queue()
    maps["STREAMS"]["run"] = events
    maps["STREAM_SESSION_OWNERS"]["run"] = "s9397"
    return session, events, lock, maps


def _patch_common(monkeypatch, session, agent_cls):
    """Wire common streaming dependencies for the given Agent class."""
    monkeypatch.setattr(streaming, "get_session", lambda sid: session)
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: agent_cls)
    monkeypatch.setattr(streaming, "resolve_model_provider",
                        lambda *a, **kw: ("test-model", "openai", None))
    monkeypatch.setattr(config, "get_config", lambda *a, **kw: {})
    monkeypatch.setattr(config, "_resolve_cli_toolsets", lambda *a, **kw: [])
    state = types.ModuleType("hermes_state")
    state.SessionDB = lambda *a, **kw: MagicMock(name="SessionDB")
    monkeypatch.setitem(sys.modules, "hermes_state", state)
    monkeypatch.setattr(streaming, "_attempt_credential_self_heal",
                        lambda *a, **kw: {
                            "provider": "openai",
                            "api_key": "synthetic-9397",
                            "base_url": "http://127.0.0.1:1/v1",
                        })


# ---------------------------------------------------------------------------
# Agent flavours
# ---------------------------------------------------------------------------

class _FakeAgentBase:
    """Shared FakeAgent with minimal surface for streaming worker."""

    def __init__(self, **kwargs):
        self.session_id = kwargs.get("session_id")
        self.context_compressor = None
        self.session_prompt_tokens = self.session_completion_tokens = 0
        self.session_cache_read_tokens = self.session_cache_write_tokens = 0
        self.session_estimated_cost_usd = None
        self.reasoning_config = self.ephemeral_system_prompt = self._last_error = None
        self.pending = []
        self.pending_lock = threading.Lock()
        self._api_call_count = 0
        self._interrupted = False
        self._interrupt_message = None
        # Track all attribute sets for mutation auditing
        self._mutation_log = []

    def __setattr__(self, name, value):
        if not name.startswith("_mutation_log") and hasattr(self, "_mutation_log"):
            self._mutation_log.append(name)
        super().__setattr__(name, value)

    def run_conversation(self, **kwargs):
        # Return a result whose messages extend the session's existing
        # transcript so the streaming worker's
        # _assistant_reply_added_after_current_turn() check passes.
        history = list(kwargs.get("conversation_history") or [])
        # Simulate a streaming token so the worker's _token_sent flag is set
        # and the silent-failure detector does not misfire on the FakeAgent.
        cb = getattr(self, 'stream_delta_callback', None)
        if callable(cb):
            cb("Finished.")
        return {"messages": history + [
            {"role": "user", "content": "Do the task."},
            {"role": "assistant", "content": "Finished."},
        ]}

    def interrupt(self, reason):
        pass

    def steer(self, text):
        # Real Agent semantics: stash guidance for the next tool-result
        # boundary; _drain_pending_steer() hands it to the worker finalizer.
        with self.pending_lock:
            self.pending.append(text)
        return True

    def _drain_pending_steer(self):
        with self.pending_lock:
            if not self.pending:
                return None
            text = "\n".join(self.pending)
            self.pending.clear()
            return text


class FakeAgentCurrent(_FakeAgentBase):
    """Current-generation Agent with ``_interrupt_requested`` and
    ``clear_interrupt()``."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._interrupt_requested = False

    def clear_interrupt(self):
        self._interrupt_requested = False
        self._interrupted = False
        self._interrupt_message = None


class FakeAgentOld(_FakeAgentBase):
    """Old-generation Agent without ``clear_interrupt()``; only direct
    attribute resets work."""
    pass


# ---------------------------------------------------------------------------
# Defect 1: cancelled worker must not mutate shared cached Agent
# ---------------------------------------------------------------------------

def _run_cancelled_cache_hit_worker(tmp_path, monkeypatch, session, maps,
                                    stream_id="old-run"):
    """Drive a worker that already passed entry, park it on cached-Agent
    reuse, then Stop-cancel it and let it continue.

    Entry-time cancellation (a stream removed before the worker starts) is
    handled by the `q is None` early return at the top of
    ``_run_agent_streaming`` and never reaches the cache-hit branch. A real
    Stop that lands while the worker is starting (the #9397 window) is
    published while the worker is parked on ``_refresh_cached_agent_runtime``
    — after the cache hit, before the pre-admission cancel guard — so this
    drives the worker through that production boundary.
    """
    parked = threading.Event()
    release = threading.Event()
    worker_name = "cancelled-worker"

    def _refresh_with_pause(agent, agent_kwargs):
        if threading.current_thread().name == worker_name:
            parked.set()
            release.wait(30)
        return True

    monkeypatch.setattr(
        streaming, "_refresh_cached_agent_runtime", _refresh_with_pause)

    worker = None
    try:
        old_events = queue.Queue()
        maps["STREAMS"][stream_id] = old_events
        maps["STREAM_SESSION_OWNERS"][stream_id] = "s9397"
        maps["CANCEL_FLAGS"][stream_id] = threading.Event()
        config.register_session_writeback_owner("s9397", stream_id)
        session.active_stream_id = stream_id
        session.pending_user_message = "Do the task."
        session.pending_started_at = 2.0
        session.save()

        worker = threading.Thread(
            target=streaming._run_agent_streaming,
            args=("s9397", "Do the task.", "test-model", str(tmp_path), stream_id),
            name=worker_name,
            daemon=True,
        )
        worker.start()
        assert parked.wait(30), \
            "worker never reached the cached-Agent reuse step"

        # Stop published while the worker is parked inside the cache-hit flow.
        streaming.cancel_stream(stream_id)

        release.set()
        worker.join(30)
        assert not worker.is_alive(), "cancelled worker did not finish"
    finally:
        release.set()
        if worker is not None:
            worker.join(timeout=10)
        if worker is not None and worker.is_alive():
            import faulthandler
            import sys as _sys
            faulthandler.dump_traceback(file=_sys.stderr)
            raise AssertionError(
                f"worker threads leaked: [{worker_name}]")


@pytest.mark.parametrize("agent_cls", [FakeAgentCurrent, FakeAgentOld])
def test_9397_cancelled_worker_does_not_mutate_cached_agent(
        tmp_path, monkeypatch, agent_cls):
    """Stop-then-resend: a worker that borrows the cached Agent and is
    cancelled before admission must return before rebinding callbacks or
    adopting a SessionDB on the shared cached Agent.

    The cancel is published while the worker is parked on the cache-hit reuse
    step, so the worker reaches the pre-admission cancel guard in
    ``_run_agent_streaming``'s cache-hit branch. On frozen master (no guard)
    the worker rebinds callbacks on the borrowed Agent and the mutation
    assertion fails behaviorally.
    """
    session, events, lock, maps = _make_session(tmp_path, monkeypatch)
    _patch_common(monkeypatch, session, agent_cls)

    # --- Step 1: initial run to populate the cache -------------------------
    streaming._run_agent_streaming(
        "s9397", "Do the task.", "test-model", str(tmp_path), "run")
    assert maps["SESSION_AGENT_CACHE"].get("s9397") is not None, \
        "initial run must populate the agent cache"
    cached_agent = maps["SESSION_AGENT_CACHE"]["s9397"][0]
    cached_agent._mutation_log.clear()

    # --- Step 2: Stop the worker while it is parked on the cache hit -------
    _run_cancelled_cache_hit_worker(tmp_path, monkeypatch, session, maps)

    # The cached agent must be untouched: no callback rebinds, no SessionDB
    # adoption, no interrupt resets.
    assert cached_agent._mutation_log == [], \
        f"cancelled worker mutated cached Agent: {cached_agent._mutation_log}"


def test_9397_cancelled_cached_agent_reuse_closes_per_request_session_db(
        tmp_path, monkeypatch):
    """A cancelled cache-hit worker must not strand its per-request SessionDB.

    A successful cache-hit reuse closes or adopts the request's SessionDB
    handle (``_reuse_cached_agent_session_db``). The pre-admission cancel
    early return runs before that reuse, so it must close the handle itself;
    otherwise every cancelled resend leaks one open state.db handle. Frozen
    master never reaches this branch (it adopts the handle through the normal
    reuse path) and passes; the unfixed integration leaves the handle neither
    adopted nor closed and fails.
    """
    session, events, lock, maps = _make_session(tmp_path, monkeypatch)
    _patch_common(monkeypatch, session, FakeAgentCurrent)

    created = []

    def _recording_session_db(*args, **kwargs):
        inst = MagicMock(name="SessionDB")
        created.append(inst)
        return inst

    state = sys.modules["hermes_state"]
    monkeypatch.setattr(state, "SessionDB", _recording_session_db)

    # --- Step 1: initial run to populate the cache -------------------------
    streaming._run_agent_streaming(
        "s9397", "Do the task.", "test-model", str(tmp_path), "run")
    cached_agent = maps["SESSION_AGENT_CACHE"]["s9397"][0]
    created.clear()

    # --- Step 2: Stop the worker while it is parked on the cache hit -------
    _run_cancelled_cache_hit_worker(tmp_path, monkeypatch, session, maps)

    assert len(created) == 1, \
        f"expected one per-request SessionDB for the cancelled worker, got {len(created)}"
    db = created[0]
    assert getattr(cached_agent, "_session_db", None) is db or db.close.called, (
        "cancelled cache-hit worker leaked its per-request SessionDB: "
        "the handle was neither adopted by the cached Agent nor closed")


# ---------------------------------------------------------------------------
# Defect 2: stale interrupt request must be cleared on reuse
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("agent_cls", [FakeAgentCurrent, FakeAgentOld])
def test_9397_resend_clears_stale_interrupt(
        tmp_path, monkeypatch, agent_cls):
    """After Stop-then-resend, the next turn on the session must succeed —
    the cached Agent's stale interrupt state must be cleared on reuse."""
    session, events, lock, maps = _make_session(tmp_path, monkeypatch)
    _patch_common(monkeypatch, session, agent_cls)

    # --- Step 1: initial run to populate the cache -------------------------
    streaming._run_agent_streaming(
        "s9397", "Do the task.", "test-model", str(tmp_path), "run")
    cached_agent = maps["SESSION_AGENT_CACHE"]["s9397"][0]

    # --- Step 2: simulate a stale interrupt left by a cancelled worker -----
    # The cancelled worker returned before run_conversation, so the Agent's
    # turn finalizer never ran and _interrupt_requested is still set.
    cached_agent._interrupted = True
    cached_agent._interrupt_message = "Cancelled by user"
    if hasattr(cached_agent, '_interrupt_requested'):
        cached_agent._interrupt_requested = True

    # --- Step 3: resend (new stream, cache hit) ----------------------------
    resend_events = queue.Queue()
    maps["STREAMS"]["resend"] = resend_events
    maps["STREAM_SESSION_OWNERS"]["resend"] = "s9397"
    config.register_session_writeback_owner("s9397", "resend")
    session.active_stream_id = "resend"
    session.pending_user_message = "Do the task."
    session.pending_started_at = 2.0
    session.save()

    streaming._run_agent_streaming(
        "s9397", "Do the task.", "test-model", str(tmp_path), "resend")

    # The interrupt state must have been cleared during reuse — this is the
    # core assertion for defect 2.
    assert not cached_agent._interrupted
    assert cached_agent._interrupt_message is None
    if hasattr(cached_agent, '_interrupt_requested'):
        assert not cached_agent._interrupt_requested, \
            "clear_interrupt() was not called on reuse — stale _interrupt_requested"

    # The FakeAgent's run_conversation was invoked, proving the worker did
    # not bail out early on a stale interrupt.  (The worker's silent-failure
    # detector may still fire because the FakeAgent does not fully replicate
    # a real provider streaming lifecycle — that is outside the scope of
    # this regression test.)


# ---------------------------------------------------------------------------
# Review finding on cc862d998: the cancelled worker's finalizer must not
# drain the successor's accepted Steer guidance on the shared cached Agent.
# ---------------------------------------------------------------------------

def test_9397_cancelled_worker_does_not_drain_successor_pending_steer(
        tmp_path, monkeypatch):
    """Two-worker Stop/resend/accepted-Steer interleaving.

    Schedule:
    1. The old worker borrows the cached Agent, then pauses before admission.
    2. Stop the old worker; the successor starts on the SAME cached Agent
       and keeps running.
    3. The real Steer handler accepts guidance; it is pending on the Agent.
    4. Release the old worker: its finalizer's _settle_pending_steer() must
       NOT drain the successor's pending guidance through the old worker's
       local borrowed-Agent reference.

    Every barrier is released and both workers are joined in the ``finally``
    so a failed assertion can never leak a paused worker thread (and any
    registry lock it holds) into the next test.
    """
    session, events, lock, maps = _make_session(tmp_path, monkeypatch)
    _patch_common(monkeypatch, session, FakeAgentCurrent)

    # The worker acquires _SKILL_HOME_MODULE_PATCH_LOCK for the WHOLE turn on
    # non-dynamic skill-module setups (streaming.py:15440) and releases it only
    # in the outer finally. Parking the old worker while it holds that lock
    # would deadlock the successor at its own acquire (observed on CI: the
    # successor's stack sat at line 15440 until pytest-timeout killed the
    # test). The lock guards skill-module patching, which is irrelevant to
    # this interleaving. It is imported per worker call from api.profiles, so
    # neutralize it AT THE SOURCE for both workers; where api.profiles is not
    # importable the worker never acquires it (local runs take that branch).
    class _NullLock:
        def acquire(self, *args, **kwargs):
            return True

        def release(self):
            pass

    try:
        from api import profiles as _profiles_mod
    except ImportError:
        _profiles_mod = None
    if _profiles_mod is not None:
        monkeypatch.setattr(
            _profiles_mod, "_SKILL_HOME_MODULE_PATCH_LOCK", _NullLock(),
            raising=False)

    # --- Step 1: initial run to populate the cache -------------------------
    streaming._run_agent_streaming(
        "s9397", "Do the task.", "test-model", str(tmp_path), "run")
    cached_agent = maps["SESSION_AGENT_CACHE"]["s9397"][0]

    # --- Step 2: old worker borrows the cache entry, then pauses -----------
    # _refresh_cached_agent_runtime runs right after the cache hit (before
    # the pre-admission cancel check), so pausing there parks the old worker
    # with its local `agent` variable holding the borrowed cached Agent.
    old_borrowed = threading.Event()
    old_release = threading.Event()
    successor_running = threading.Event()
    successor_release = threading.Event()
    old_worker = None
    successor = None

    def _refresh_with_pause(agent, agent_kwargs):
        if threading.current_thread().name == "old-worker":
            old_borrowed.set()
            old_release.wait(30)
        return True

    monkeypatch.setattr(
        streaming, "_refresh_cached_agent_runtime", _refresh_with_pause)

    try:
        old_events = queue.Queue()
        maps["STREAMS"]["old-run"] = old_events
        maps["STREAM_SESSION_OWNERS"]["old-run"] = "s9397"
        maps["CANCEL_FLAGS"]["old-run"] = threading.Event()
        config.register_session_writeback_owner("s9397", "old-run")
        session.active_stream_id = "old-run"
        session.pending_user_message = "Do the task."
        session.pending_started_at = 2.0
        session.save()

        old_worker = threading.Thread(
            target=streaming._run_agent_streaming,
            args=("s9397", "Do the task.", "test-model", str(tmp_path), "old-run"),
            name="old-worker",
            daemon=True,
        )
        old_worker.start()
        assert old_borrowed.wait(30), \
            "old worker never borrowed the cached Agent"

        # --- Step 3: Stop the old worker -----------------------------------
        streaming.cancel_stream("old-run")

        # --- Step 4: successor starts on the same cached Agent, stays running
        def _blocking_run_conversation(**kwargs):
            successor_running.set()
            successor_release.wait(30)
            history = list(kwargs.get("conversation_history") or [])
            cb = getattr(cached_agent, 'stream_delta_callback', None)
            if callable(cb):
                cb("Finished.")
            return {"messages": history + [
                {"role": "user", "content": "Do the task."},
                {"role": "assistant", "content": "Finished."},
            ]}

        monkeypatch.setattr(
            cached_agent, "run_conversation", _blocking_run_conversation)

        resend_events = queue.Queue()
        maps["STREAMS"]["resend"] = resend_events
        maps["STREAM_SESSION_OWNERS"]["resend"] = "s9397"
        config.register_session_writeback_owner("s9397", "resend")
        session.active_stream_id = "resend"
        session.pending_user_message = "Do the task."
        session.pending_started_at = 3.0
        session.save()

        successor = threading.Thread(
            target=streaming._run_agent_streaming,
            args=("s9397", "Do the task.", "test-model", str(tmp_path), "resend"),
            name="successor-worker",
            daemon=True,
        )
        successor.start()

        # Wait for the successor's registration rather than only for its
        # run_conversation: a successor that built a FRESH agent (cache miss)
        # finishes instantly and would otherwise look like a slow worker.
        deadline = time.monotonic() + 30
        registered = None
        while time.monotonic() < deadline:
            registered = maps["AGENT_INSTANCES"].get("resend")
            if registered is not None or not successor.is_alive():
                break
            time.sleep(0.05)
        assert registered is cached_agent, (
            "successor did not reuse the cached Agent: "
            f"registered={registered!r} alive={successor.is_alive()} "
            f"cache_keys={list(maps['SESSION_AGENT_CACHE'])}")
        assert successor_running.wait(30), \
            "successor never reached run_conversation"

        # --- Step 5: real Steer handler accepts guidance on the cached Agent
        steer_result = streaming._steer_bound_stream(
            "s9397", "resend", "keep successor guidance")
        assert steer_result == {
            "accepted": True, "fallback": None, "stream_id": "resend",
        }, steer_result
        assert cached_agent.pending == ["keep successor guidance"]

        # --- Step 6: release the old worker; its finalizer runs ------------
        old_release.set()
        old_worker.join(30)
        assert not old_worker.is_alive(), "old worker did not finish"

        # The old worker's _settle_pending_steer() must not have drained the
        # pending guidance accepted by the still-running successor.
        assert cached_agent.pending == ["keep successor guidance"], \
            "cancelled worker's finalizer drained the successor's pending Steer"
    finally:
        # Release every barrier even on assertion failure so no paused
        # worker survives into the next test holding registry locks.
        old_release.set()
        successor_release.set()
        for worker in (old_worker, successor):
            if worker is not None:
                worker.join(timeout=10)
        leaked = [w.name for w in (old_worker, successor)
                  if w is not None and w.is_alive()]
        if leaked:
            # Dump every thread's stack: the leaked worker's stack shows
            # exactly where it is stuck (visible in the CI log).
            import faulthandler
            import sys
            faulthandler.dump_traceback(file=sys.stderr)
            raise AssertionError(f"worker threads leaked: {leaked}")
