"""#6733 re-expression gate: canonical record required, both generation
fingerprints matched to the live restart child.

Every case drives the real ``restart_active_profile_gateway`` body with the
background wait timing out, so the terminate/survive decision under test is
the production one.  The live process-start fingerprint is read through the
module seam ``_live_process_start_fingerprint`` so a fake ``Popen`` needs no
real operating-system process.

Contract measured before the dispatch (3 defects + 3 controls):

* a missing canonical record must NOT exempt the child (require it);
* a canonical ``start_time`` that does not match the live child is not a
  confirmed replacement;
* a runtime ``start_time`` that does not match the live child is not a
  confirmed replacement either;
* both fingerprints matched (and a fresh ``running`` record) survives;
* a mismatching canonical PID still terminates;
* a malformed canonical record still terminates and releases the lock.
"""

import json
import subprocess
import threading
from datetime import datetime, timedelta, timezone

import api.gateway_restart as gateway_restart

PID = 5151
LIVE_START = 990001
FOREIGN_START = 770007


class MockPopen:
    def __init__(self, args, *, pid=None, env=None):
        self.args = args
        self.pid = pid
        self.env = env or {}
        self.returncode = None
        self.stdout = None
        self.stderr = None
        self.terminated = False
        self.killed = False

    def communicate(self, timeout=None):
        raise subprocess.TimeoutExpired(self.args, timeout)

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired(self.args, timeout)

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class InlineThread:
    def __init__(self, *, target, args=(), daemon=None):
        self.target = target
        self.args = args
        self.daemon = daemon

    def start(self):
        self.target(*self.args)


def _future_timestamp() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _write_state(home, *, pid=PID, start=LIVE_START, state="running"):
    (home / "gateway_state.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "start_time": start,
                "gateway_state": state,
                "updated_at": _future_timestamp(),
            }
        ),
        encoding="utf-8",
    )


def _write_canonical(home, *, pid=PID, start=LIVE_START):
    (home / "gateway.pid").write_text(
        json.dumps({"pid": pid, "kind": "gateway", "start_time": start}),
        encoding="utf-8",
    )


def _run_timeout_restart(monkeypatch, tmp_path):
    proc = MockPopen(
        ["/mock/bin/hermes", "gateway", "restart"],
        pid=PID,
        env={"HERMES_HOME": str(tmp_path)},
    )
    gateway_restart._GATEWAY_RESTART_LOCK = threading.Lock()
    monkeypatch.setattr(gateway_restart, "get_active_hermes_home", lambda: str(tmp_path))
    monkeypatch.setattr(gateway_restart.shutil, "which", lambda cmd: "/mock/bin/hermes")
    monkeypatch.setattr(gateway_restart.subprocess, "Popen", lambda *args, **kwargs: proc)
    monkeypatch.setattr(gateway_restart.threading, "Thread", InlineThread)
    # Seam introduced by the repair.  Absent on the pre-fix blob on purpose:
    # there the product never compares a process-start fingerprint at all, so
    # the defect cases below fail for a behavioural reason, not a naming one.
    if hasattr(gateway_restart, "_live_process_start_fingerprint"):
        monkeypatch.setattr(
            gateway_restart, "_live_process_start_fingerprint", lambda pid: LIVE_START
        )
    result = gateway_restart.restart_active_profile_gateway()
    assert result["status"] == "in_progress"
    return proc


def test_missing_canonical_record_still_terminates(monkeypatch, tmp_path):
    """The exemption must require the canonical record: a runtime record that
    matches the live child but has no canonical ``gateway.pid`` is not a
    confirmed replacement, so the timed-out child is terminated and the
    restart lock is released."""
    _write_state(tmp_path)

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is True
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False


def test_canonical_start_time_mismatch_terminates(monkeypatch, tmp_path):
    """A canonical record whose ``start_time`` belongs to another process
    generation cannot confirm this child, even with a matching PID."""
    _write_state(tmp_path)
    _write_canonical(tmp_path, start=FOREIGN_START)

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is True
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False


def test_runtime_start_time_mismatch_terminates(monkeypatch, tmp_path):
    """The runtime record's ``start_time`` is the generation fingerprint: a
    mismatched value means a recycled PID, not this child."""
    _write_state(tmp_path, start=FOREIGN_START)
    _write_canonical(tmp_path)

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is True
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False


def test_confirmed_replacement_survives(monkeypatch, tmp_path):
    """Control: both fingerprints matched and the record is a fresh
    ``running`` one, so the subprocess IS the healthy replacement."""
    _write_state(tmp_path)
    _write_canonical(tmp_path)

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is False
    assert proc.killed is False
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False


def test_canonical_pid_mismatch_terminates(monkeypatch, tmp_path):
    """Control: the canonical record names a different PID."""
    _write_state(tmp_path)
    _write_canonical(tmp_path, pid=PID + 1)

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is True
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False


def test_malformed_canonical_record_terminates(monkeypatch, tmp_path):
    """Control: unreadable canonical bytes are rejected without bypassing the
    cleanup path."""
    _write_state(tmp_path)
    (tmp_path / "gateway.pid").write_bytes(b"\xff\xfe\x00\x80not-utf8")

    proc = _run_timeout_restart(monkeypatch, tmp_path)

    assert proc.terminated is True
    assert gateway_restart._GATEWAY_RESTART_LOCK.locked() is False
