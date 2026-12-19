"""Regression for #9706: eviction must stop the Agent's prompt-cache warmer
before closing the borrowed ``_session_db``.

The warmer runs on a ``threading.Timer`` and reads the Agent's persistence
handle on its next tick. When WebUI eviction closed the handle without
cancelling the warmer, that tick raised
``RuntimeError: persistence handle used after close`` inside the timer thread.
Both WebUI close sites must call the Agent's
``agent.prompt_cache_lifecycle.cancel_prompt_cache_warming`` hook first, and
must still close the handle on Agent builds that lack the module.
"""

import sys
import types
from unittest.mock import MagicMock

import pytest

import api.config as config
import api.streaming as streaming


class _ClosedHandleError(RuntimeError):
    pass


class _FakePersistence:
    """Stands in for the Agent's ``Persistence`` handle."""

    def __init__(self, events):
        self.closed = False
        self._events = events

    def close(self):
        self._events.append("session_db.close")
        self.closed = True

    @property
    def usage(self):
        if self.closed:
            raise _ClosedHandleError("persistence handle used after close")
        return object()


class _FakeWarmer:
    """A warmer with one pending timer tick that reads the Agent's handle."""

    def __init__(self, agent, events):
        self.agent = agent
        self.pending = True
        self._events = events

    def cancel(self, reason="inactive"):
        self._events.append(("warmer.cancel", reason))
        self.pending = False

    def tick(self):
        if self.pending:
            self.agent._session_db.usage  # noqa: B018 - the read the timer performs


def _fake_agent(events):
    agent = MagicMock()
    agent._memory_manager = None
    agent._session_messages = []
    agent._session_db = _FakePersistence(events)
    agent._prompt_cache_warmer = _FakeWarmer(agent, events)
    return agent


@pytest.fixture
def agent_lifecycle_module(monkeypatch):
    """Install the Agent's cancel hook with the same shape as hermes-agent's."""
    pkg = types.ModuleType("agent")
    pkg.__path__ = []
    mod = types.ModuleType("agent.prompt_cache_lifecycle")

    def cancel_prompt_cache_warming(agent, reason="inactive"):
        warmer = getattr(agent, "_prompt_cache_warmer", None)
        if warmer is not None:
            warmer.cancel(reason)

    mod.cancel_prompt_cache_warming = cancel_prompt_cache_warming
    pkg.prompt_cache_lifecycle = mod
    if "agent" not in sys.modules:
        monkeypatch.setitem(sys.modules, "agent", pkg)
    monkeypatch.setitem(sys.modules, "agent.prompt_cache_lifecycle", mod)
    return mod


@pytest.fixture
def clean_streaming_lifecycle(monkeypatch):
    monkeypatch.setattr(streaming, "_lifecycle_commit_session_memory", lambda *a, **kw: True)
    monkeypatch.setattr(streaming, "_lifecycle_has_uncommitted_work", lambda session_id: False)
    monkeypatch.setattr(streaming, "_lifecycle_unregister_agent", MagicMock())
    monkeypatch.setattr(streaming, "_lifecycle_discard_session", MagicMock())


@pytest.fixture
def clean_config_lifecycle(monkeypatch):
    monkeypatch.setattr("api.session_lifecycle.has_uncommitted_work", lambda *_a, **_k: False)
    monkeypatch.setattr("api.session_lifecycle.unregister_agent", lambda *_a, **_k: None)
    monkeypatch.setattr("api.session_lifecycle.discard_session", lambda *_a, **_k: None)
    with config.ACTIVE_RUNS_LOCK:
        config.ACTIVE_RUNS.clear()


def _evict_from_cache(session_id, agent):
    with config.SESSION_AGENT_CACHE_LOCK:
        config.SESSION_AGENT_CACHE[session_id] = (agent, "sig")
    try:
        config._evict_session_agent(session_id)
    finally:
        with config.SESSION_AGENT_CACHE_LOCK:
            config.SESSION_AGENT_CACHE.pop(session_id, None)


def test_lru_eviction_cancels_warmer_before_closing_session_db(
    agent_lifecycle_module, clean_streaming_lifecycle
):
    events = []
    agent = _fake_agent(events)

    assert streaming._close_evicted_agent_at_session_boundary("evicted-9706", agent) is True

    assert events == [("warmer.cancel", "webui_eviction"), "session_db.close"]
    # The timer's next tick no longer reads the closed handle.
    agent._prompt_cache_warmer.tick()


def test_evict_session_agent_cancels_warmer_before_closing_session_db(
    agent_lifecycle_module, clean_config_lifecycle
):
    events = []
    agent = _fake_agent(events)

    _evict_from_cache("clear-9706", agent)

    assert events == [("warmer.cancel", "webui_eviction"), "session_db.close"]
    agent._prompt_cache_warmer.tick()


def test_eviction_still_closes_session_db_without_the_agent_module(
    monkeypatch, clean_streaming_lifecycle, clean_config_lifecycle
):
    # An Agent build without prompt_cache_lifecycle: import fails, close proceeds.
    monkeypatch.setitem(sys.modules, "agent.prompt_cache_lifecycle", None)

    events = []
    agent = _fake_agent(events)
    assert streaming._close_evicted_agent_at_session_boundary("old-agent-9706", agent) is True
    assert events == ["session_db.close"]

    events = []
    agent = _fake_agent(events)
    _evict_from_cache("old-agent-clear-9706", agent)
    assert events == ["session_db.close"]
