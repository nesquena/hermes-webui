"""Tests for gateway restart subprocess tracking and targeted zombie reaping."""
from __future__ import annotations

import subprocess
import sys
import time
from unittest.mock import MagicMock

import pytest

from api.gateway_restart import (
    _ACTIVE_RESTART_LOCK,
    _ACTIVE_RESTART_PROCS,
    _GATEWAY_RESTART_LOCK,
    reap_stray_restart_processes,
    restart_active_profile_gateway,
)

_LOCK_WAIT_SECONDS = 5.0


@pytest.fixture(autouse=True)
def _isolated_restart_state():
    """Keep the process-global restart registry local to the running test.

    The registry and the restart lock are module globals: a test must neither
    inherit another test's entries (a live sibling ``Popen`` would be counted by
    the reaper here) nor destroy them. Save the current set, start empty, and
    restore it afterwards; the lock is released by the waiter thread in the same
    ``finally`` block that retires the entry, so wait for it instead of sleeping.
    """
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while _GATEWAY_RESTART_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    if _GATEWAY_RESTART_LOCK.locked():
        _GATEWAY_RESTART_LOCK.release()
    with _ACTIVE_RESTART_LOCK:
        saved = set(_ACTIVE_RESTART_PROCS)
        _ACTIVE_RESTART_PROCS.clear()
    try:
        yield
    finally:
        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        while _GATEWAY_RESTART_LOCK.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        with _ACTIVE_RESTART_LOCK:
            _ACTIVE_RESTART_PROCS.clear()
            _ACTIVE_RESTART_PROCS.update(saved)


def _stub_local_gateway_ownership(monkeypatch):
    """Pin the ownership read so the host's gateway env vars cannot decide it.

    ``restart_active_profile_gateway()`` consults
    ``gateway_lifecycle_capability()`` before spawning anything; on a host with a
    remote (or unproven loopback) gateway URL configured, every restart test
    would return ``external`` instead of exercising the path it covers.
    """
    monkeypatch.setattr(
        "api.gateway_restart.gateway_lifecycle_capability",
        lambda profile=None: {"managed": True, "reason": "local_gateway"},
    )


def _wait_for_restart_lock_release():
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while _GATEWAY_RESTART_LOCK.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _GATEWAY_RESTART_LOCK.locked(), "gateway restart lock was not released"


def test_reap_stray_restart_processes():
    mock_alive = MagicMock()
    mock_alive.poll.return_value = None

    mock_dead = MagicMock()
    mock_dead.poll.return_value = 0

    with _ACTIVE_RESTART_LOCK:
        _ACTIVE_RESTART_PROCS.add(mock_alive)
        _ACTIVE_RESTART_PROCS.add(mock_dead)

    reaped = reap_stray_restart_processes()

    assert reaped == 1
    with _ACTIVE_RESTART_LOCK:
        assert mock_alive in _ACTIVE_RESTART_PROCS
        assert mock_dead not in _ACTIVE_RESTART_PROCS


def test_reaper_does_not_interfere_with_synchronous_failing_process():
    # Verify that running a failing command returns its actual non-zero code
    # and is not corrupted by any reaper. ``sys.executable`` keeps this runnable
    # on hosts that only expose ``python3`` or a non-activated virtualenv.
    result = subprocess.run(
        [sys.executable, "-c", "import sys; sys.exit(42)"],
        capture_output=True,
    )
    assert result.returncode == 42


def test_gateway_restart_background_registration_and_cleanup(monkeypatch):
    fake_proc = MagicMock()
    fake_proc.returncode = None
    fake_proc.stdout = None
    fake_proc.stderr = None

    def fake_wait(timeout=None):
        fake_proc.returncode = 0
        return 0

    def fake_communicate(timeout=None):
        raise subprocess.TimeoutExpired(cmd=["hermes", "gateway", "restart"], timeout=0.01)

    fake_proc.communicate = fake_communicate
    fake_proc.wait = fake_wait

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: fake_proc)
    monkeypatch.setattr("api.gateway_restart._resolve_hermes_command", lambda: "hermes")
    monkeypatch.setattr("api.gateway_restart._gateway_restart_profile_context", lambda p: ("/tmp/home", None))
    _stub_local_gateway_ownership(monkeypatch)

    resp = restart_active_profile_gateway(quick_timeout_seconds=0.01, background_wait_seconds=0.5)
    assert resp["status"] == "in_progress"

    # The waiter retires the entry and then releases the gateway lock in the same
    # ``finally`` block, so observing the released lock proves the decision ran.
    _wait_for_restart_lock_release()

    with _ACTIVE_RESTART_LOCK:
        assert fake_proc not in _ACTIVE_RESTART_PROCS


def test_completed_restart_leaves_nothing_registered(monkeypatch):
    """Control: a synchronous completion must not leave an entry behind."""
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.stdout = None
    fake_proc.stderr = None
    fake_proc.communicate = lambda timeout=None: ("restarted", "")

    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: fake_proc)
    monkeypatch.setattr("api.gateway_restart._resolve_hermes_command", lambda: "hermes")
    monkeypatch.setattr("api.gateway_restart._gateway_restart_profile_context", lambda p: ("/tmp/home", None))
    _stub_local_gateway_ownership(monkeypatch)

    resp = restart_active_profile_gateway(quick_timeout_seconds=0.01)

    assert resp["status"] == "completed", resp
    with _ACTIVE_RESTART_LOCK:
        assert fake_proc not in _ACTIVE_RESTART_PROCS
