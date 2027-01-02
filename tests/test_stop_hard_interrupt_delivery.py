"""Regression tests: Stop must reach the Agent on every cancellation path.

Review repair for PR #9541 (nesquena-hermes CHANGES_REQUESTED, 2026-12-05):
the hard-interrupt call sites in ``api/streaming.py`` must not depend on the
Agent installation's ``agent.interrupt_compat`` module — an older installation
without it used to raise ImportError inside the same try as the interrupt, so
the stream was removed and the running Agent received neither a hard nor a
soft interrupt. The adapter now lives in the WebUI (``api/stop_interrupt.py``).

Pinned here:
  * direct path (``cancel_stream`` default initiator): hard-method preference
    when both callables exist, legacy-only Agent fallback, and delivery with
    ``agent.interrupt_compat`` unimportable;
  * deferred path (server settle): the same delivery through
    ``cancel_stream``'s finally-apply loop, outside the held session lock;
  * adapter unit semantics mirroring agent/interrupt_compat (static lookup so
    a dynamic ``__getattr__`` proxy is not mistaken for the new ABI; a bare
    no-positional callable is still called).
"""
import queue
import sys
import threading
from unittest.mock import Mock

import pytest

from api import streaming
from api.stop_interrupt import request_hard_interrupt
from api.config import (
    ACTIVE_RUNS,
    AGENT_INSTANCES,
    CANCEL_FLAGS,
    SESSION_AGENT_CACHE,
    SESSION_AGENT_CACHE_LOCK,
    STREAMS,
)

REASON = "Cancelled by test"


class _HardAgent:
    """A current-ABI agent: exposes BOTH hard_interrupt and interrupt."""

    def __init__(self):
        self.calls = []

    def hard_interrupt(self, message=None):
        self.calls.append(("hard", message))

    def interrupt(self, message=None):
        self.calls.append(("soft", message))


class _LegacyAgent:
    """An older agent: only the legacy soft ABI exists."""

    def __init__(self):
        self.calls = []

    def interrupt(self, message=None):
        self.calls.append(("soft", message))


class _BareInterruptAgent:
    """A stop seam whose interrupt takes no positional argument."""

    def __init__(self):
        self.called = 0

    def interrupt(self):
        self.called += 1


def _clear_stream_state():
    AGENT_INSTANCES.clear()
    STREAMS.clear()
    CANCEL_FLAGS.clear()
    ACTIVE_RUNS.clear()
    with SESSION_AGENT_CACHE_LOCK:
        SESSION_AGENT_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolate_stream_state():
    _clear_stream_state()
    yield
    _clear_stream_state()


def _seed_stream(stream_id, agent):
    STREAMS[stream_id] = queue.Queue()
    CANCEL_FLAGS[stream_id] = threading.Event()
    AGENT_INSTANCES[stream_id] = agent


# --------------------------------------------------------------------------
# Direct path: cancel_stream() -> _cancel_stream_impl -> interrupt delivery
# --------------------------------------------------------------------------

def test_direct_path_prefers_hard_method_when_both_abis_exist():
    agent = _HardAgent()
    _seed_stream("st_hard_direct", agent)

    assert streaming.cancel_stream("st_hard_direct", reason=REASON) is True

    assert agent.calls == [("hard", REASON)], (
        "Stop must use hard_interrupt when the agent exposes it; soft-only "
        "interrupts are masked by compression and hung executor threads"
    )


def test_direct_path_falls_back_to_legacy_only_agent():
    agent = _LegacyAgent()
    _seed_stream("st_legacy_direct", agent)

    assert streaming.cancel_stream("st_legacy_direct", reason=REASON) is True

    assert agent.calls == [("soft", REASON)]


def test_direct_path_delivers_without_agent_interrupt_compat_module(monkeypatch):
    """The whole point of the review repair: with no ``agent`` package
    importable at all (older install, or this WebUI test host), a legacy
    agent must STILL be interrupted — no silent no-op cancellation."""
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.interrupt_compat", None)

    agent = _LegacyAgent()
    _seed_stream("st_nomod_direct", agent)

    assert streaming.cancel_stream("st_nomod_direct", reason=REASON) is True

    assert agent.calls == [("soft", REASON)], (
        "the interrupt must not depend on importing anything from the Agent "
        "installation; api.stop_interrupt is WebUI-owned"
    )


def test_direct_path_bare_interrupt_seam_is_still_called():
    agent = _BareInterruptAgent()
    _seed_stream("st_bare_direct", agent)

    assert streaming.cancel_stream("st_bare_direct", reason=REASON) is True

    assert agent.called == 1, (
        "a callable with no positional parameter must be called bare instead "
        "of raising TypeError into the cancel flow"
    )


# --------------------------------------------------------------------------
# Deferred path: server settle applies interrupts in cancel_stream's finally,
# after releasing the session lock — delivery must survive that restructuring.
# --------------------------------------------------------------------------

class _RecordingLock:
    def __init__(self):
        self.released_at = None

    def release(self):
        self.released_at = "released"


def test_deferred_server_settle_path_delivers_hard_interrupt(monkeypatch):
    agent = _HardAgent()
    lock = _RecordingLock()

    def fake_settle_lock(stream_id):
        return lock

    def fake_impl(stream_id, reason=None, *, initiator, held_session_lock=None,
                  deferred_interrupts=None):
        # Mirrors the real server-settle branch: with the session lock held,
        # the agent is queued for the deferred apply loop instead of being
        # interrupted under the lock.
        assert held_session_lock is lock
        assert deferred_interrupts is not None
        deferred_interrupts.append(agent)
        return True

    monkeypatch.setattr(streaming, "_settle_session_lock_for_stream", fake_settle_lock)
    monkeypatch.setattr(streaming, "_cancel_stream_impl", fake_impl)

    assert streaming.cancel_stream(
        "st_deferred", reason=REASON, initiator=streaming.CANCEL_INITIATOR_SERVER
    ) is True

    assert agent.calls == [("hard", REASON)]
    # The interrupt is queued while the lock is still held and applied in the
    # finally block — lock.release() must have happened before the call.
    assert lock.released_at == "released"


def test_deferred_path_falls_back_to_legacy_without_compat_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "agent", None)
    monkeypatch.setitem(sys.modules, "agent.interrupt_compat", None)

    agent = _LegacyAgent()
    lock = _RecordingLock()

    def fake_settle_lock(stream_id):
        return lock

    def fake_impl(stream_id, reason=None, *, initiator, held_session_lock=None,
                  deferred_interrupts=None):
        assert deferred_interrupts is not None
        deferred_interrupts.append(agent)
        return True

    monkeypatch.setattr(streaming, "_settle_session_lock_for_stream", fake_settle_lock)
    monkeypatch.setattr(streaming, "_cancel_stream_impl", fake_impl)

    assert streaming.cancel_stream(
        "st_deferred_legacy", reason=REASON, initiator=streaming.CANCEL_INITIATOR_SERVER
    ) is True

    assert agent.calls == [("soft", REASON)]


# --------------------------------------------------------------------------
# Adapter unit semantics (mirrors hermes-agent agent/interrupt_compat)
# --------------------------------------------------------------------------

def test_adapter_unspecced_mock_is_not_treated_as_hard_capable():
    """A dynamic ``__getattr__`` proxy must not be mistaken for the new ABI
    (static lookup first, exactly like agent/interrupt_compat)."""
    proxy = Mock()
    calls = []
    proxy.interrupt = lambda message=None: calls.append(message)

    assert request_hard_interrupt(proxy, REASON) is True
    assert calls == [REASON]
    assert not proxy.hard_interrupt.called, (
        "the adapter must route an attribute-less proxy through the legacy "
        "callable rather than conjuring hard_interrupt out of __getattr__"
    )


def test_adapter_returns_false_when_no_interrupt_surface_exists():
    class _Nothing:
        pass

    assert request_hard_interrupt(_Nothing(), REASON) is False
