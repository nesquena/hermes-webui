"""PR #9221: watchdog gaps named in review.

Round 2 findings (each pinned by a scenario the first cut missed):

1. the watchdog was disarmed at ``update_active_run(phase="running")``,
   *before* the session agent lock wait — a worker parked on another
   turn's lock never triggered the warning the PR promised;
2. only the success path disarmed the watchdog, so a worker that exited
   before reaching running (e.g. ``get_session`` raised) left it armed
   and the deadline produced a false "worker is blocked" warning;
3. the warning was queued with ``put_nowait()`` only, so a browser that
   reconnected after the alert could not replay it from the run journal.

Round 3 findings (round-2 coverage stopped at the session lock):

4. profile setup, MCP discovery, model/credential resolution and agent
   construction all run before ``run_conversation()``; a worker parked
   there was still silent. The watchdog now stays armed until the agent
   call itself, and is pinned here by parking model resolution.
5. ``_settle_pending_steer()`` can raise during ``finally`` teardown; the
   watchdog must be disarmed before it, or the timer stays armed and
   fires a false warning while the turn is already dead.

These tests use a sub-second ``HERMES_WEBUI_TURN_START_TIMEOUT`` instead
of the 120 s default.
"""
import queue
import sys
import threading
import time
import types

import pytest

from api import models, streaming
from api.models import Session
from api.run_journal import RunJournalWriter, read_run_events


class _SnapshotChannel:
    """Stream queue stand-in that records journal ids it is handed."""

    def __init__(self):
        self.items = []
        self.event_ids = []

    def subscribe_with_snapshot(self):  # pragma: no cover - shape probe only
        return None

    def note_last_event_id(self, event_id):
        self.event_ids.append(event_id)

    def put_nowait(self, item):
        self.items.append(item)


class _BlockingLock:
    """Stands in for the session agent lock held by another turn."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __enter__(self):
        self.entered.set()
        self.release.wait(10)
        return self

    def __exit__(self, *exc):
        return False


class _FakeAgent:
    def __init__(self, **_kwargs):
        pass

    def run_conversation(self, **_kwargs):
        return {
            "messages": [{"role": "assistant", "content": "done"}],
            "final_response": "done",
            "completed": True,
        }

    def interrupt(self, _message):
        return None


def _seed_session(tmp_path, monkeypatch, sid, stream_id):
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(streaming, "SESSION_DIR", session_dir)
    models.SESSIONS.clear()
    streaming.SESSIONS.clear()
    streaming.STREAMS.clear()
    streaming.AGENT_INSTANCES.clear()
    streaming.SESSION_AGENT_LOCKS.clear()
    streaming.CANCEL_FLAGS.pop(stream_id, None)
    session = Session(
        session_id=sid,
        title="Watchdog gap",
        workspace=str(tmp_path),
        model="gpt-4o",
        messages=[],
        context_messages=[],
    )
    session.active_stream_id = stream_id
    session.pending_user_message = "Do the task."
    session.pending_started_at = 1.0
    session.save()
    models.SESSIONS[sid] = session
    streaming.SESSIONS[sid] = session
    event_queue = queue.Queue()
    streaming.STREAMS[stream_id] = event_queue
    return session, event_queue


def _worker_patches(monkeypatch, session, get_session=None):
    fake_hermes_state = types.ModuleType("hermes_state")
    fake_hermes_state.SessionDB = lambda *_args, **_kwargs: object()
    monkeypatch.setattr(
        streaming, "get_session", get_session or (lambda _sid: session))
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: _FakeAgent)
    monkeypatch.setattr(
        streaming, "resolve_model_provider",
        lambda *_args, **_kwargs: ("gpt-4o", "openai", None))
    monkeypatch.setattr("api.config.get_config", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        "api.config._resolve_cli_toolsets", lambda *_args, **_kwargs: [])
    monkeypatch.setitem(sys.modules, "hermes_state", fake_hermes_state)


def _drain(event_queue):
    frames = []
    while True:
        try:
            frames.append(event_queue.get_nowait())
        except queue.Empty:
            return frames


def _timeout_warnings(frames):
    found = []
    for frame in frames:
        event, payload = frame[0], frame[1]
        if event == "warning" and isinstance(payload, dict):
            if payload.get("type") == "turn_start_timeout":
                found.append(payload)
    return found


def _wait_for_timeout_warning(event_queue, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        warnings = _timeout_warnings(_drain(event_queue))
        if warnings:
            return warnings[0]
        time.sleep(0.05)
    return None


def test_watchdog_covers_session_lock_wait(tmp_path, monkeypatch):
    """F1: a worker parked on the session agent lock still gets the warning."""
    sid = "lockwait-session"
    stream_id = "lockwait-stream-01"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)

    lock = _BlockingLock()
    monkeypatch.setattr(streaming, "_get_session_agent_lock", lambda _sid: lock)
    _worker_patches(monkeypatch, _session)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    worker = threading.Thread(
        target=streaming._run_agent_streaming,
        kwargs={
            "session_id": sid,
            "msg_text": "Do the task.",
            "model": "gpt-4o",
            "workspace": str(tmp_path),
            "stream_id": stream_id,
        },
        daemon=True,
    )
    worker.start()
    try:
        assert lock.entered.wait(5), "worker never reached the session agent lock"
        warning = _wait_for_timeout_warning(event_queue, timeout=5)
    finally:
        lock.release.set()
        worker.join(10)

    assert warning is not None, (
        "watchdog was disarmed before the session agent lock wait; a worker "
        "parked on another turn's lock stayed silent")
    assert warning["timeout_seconds"] == pytest.approx(0.5)
    assert warning["stream_id"] == stream_id


def test_exited_worker_leaves_no_false_warning(tmp_path, monkeypatch):
    """F2: a worker that dies before running must disarm the watchdog."""
    sid = "deadworker-session"
    stream_id = "deadworker-stream-1"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)

    def _boom(_sid):
        raise RuntimeError("session does not exist")

    _worker_patches(monkeypatch, _session, get_session=_boom)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    streaming._run_agent_streaming(
        session_id=sid,
        msg_text="Do the task.",
        model="gpt-4o",
        workspace=str(tmp_path),
        stream_id=stream_id,
    )

    # Outlive the deadline: an armed watchdog would fire here.
    time.sleep(1.2)

    warnings = _timeout_warnings(_drain(event_queue))
    assert warnings == [], (
        "worker exited before running but the watchdog still fired a false "
        "'worker is blocked' warning")


def test_watchdog_warning_is_journal_backed_and_replayable(monkeypatch, tmp_path):
    """F3: the warning lands in the run journal and survives a reconnect."""
    sid = "journal-session"
    stream_id = "journal-stream-01"
    writer = RunJournalWriter(sid, stream_id, session_dir=tmp_path)
    writer.append_sse_event("worker_started", {"session_id": sid})

    channel = _SnapshotChannel()
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.2")
    done = streaming._start_turn_start_watchdog(
        stream_id=stream_id, session_id=sid, channel=channel,
        journal_writer=writer)
    assert done is not None

    time.sleep(0.7)

    assert channel.event_ids, "warning carried no journal event id"
    event_id = channel.event_ids[-1]
    assert streaming.STREAM_LAST_EVENT_ID.get(stream_id) == event_id

    # Reconnect: replay the journal from the event id the warning carried.
    journal = read_run_events(sid, stream_id, session_dir=tmp_path)
    warnings = [
        event for event in journal["events"]
        if event.get("event") == "warning"
        and (event.get("payload") or {}).get("type") == "turn_start_timeout"
    ]
    assert warnings, "warning was not journaled for replay"
    assert warnings[-1]["event_id"] == event_id
    seq = int(warnings[-1]["seq"])
    replayed = read_run_events(
        sid, stream_id, session_dir=tmp_path, after_seq=seq - 1)
    assert any(
        (event.get("payload") or {}).get("type") == "turn_start_timeout"
        for event in replayed["events"]
    ), "replaying from the warning's cursor did not recover the warning"
    done.set()


def test_worker_lock_wait_warning_replayed_from_run_journal(tmp_path, monkeypatch):
    """F3 end-to-end: the worker path journals its lock-wait warning."""
    sid = "replay-session"
    stream_id = "replay-stream-001"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)

    lock = _BlockingLock()
    monkeypatch.setattr(streaming, "_get_session_agent_lock", lambda _sid: lock)
    _worker_patches(monkeypatch, _session)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    worker = threading.Thread(
        target=streaming._run_agent_streaming,
        kwargs={
            "session_id": sid,
            "msg_text": "Do the task.",
            "model": "gpt-4o",
            "workspace": str(tmp_path),
            "stream_id": stream_id,
        },
        daemon=True,
    )
    worker.start()
    try:
        assert lock.entered.wait(5), "worker never reached the session agent lock"
        warning = _wait_for_timeout_warning(event_queue, timeout=5)
    finally:
        lock.release.set()
        worker.join(10)

    assert warning is not None, "no timeout warning was produced"
    journal = read_run_events(sid, stream_id)
    warnings = [
        event for event in journal["events"]
        if event.get("event") == "warning"
        and (event.get("payload") or {}).get("type") == "turn_start_timeout"
    ]
    assert warnings, (
        "the worker path did not journal the warning; a reconnect could not "
        "replay it")


def test_watchdog_covers_pre_run_model_resolution_park(tmp_path, monkeypatch):
    """Round 3: a worker parked before run_conversation() still warns.

    Model/credential resolution, profile setup and agent construction all run
    after the session lock but before ``run_conversation()``. Round 2 disarmed
    the watchdog right after the session lock, so a worker parked here stayed
    silent — the exact gap the round-3 review named.
    """
    sid = "prerun-session"
    stream_id = "prerun-stream-01"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)

    entered = threading.Event()
    release = threading.Event()

    def _blocking_resolve(*_args, **_kwargs):
        entered.set()
        release.wait(10)
        return ("gpt-4o", "openai", None)

    _worker_patches(monkeypatch, _session)
    # Installed after _worker_patches so it replaces the plain resolver.
    monkeypatch.setattr(streaming, "resolve_model_provider", _blocking_resolve)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    worker = threading.Thread(
        target=streaming._run_agent_streaming,
        kwargs={
            "session_id": sid,
            "msg_text": "Do the task.",
            "model": "gpt-4o",
            "workspace": str(tmp_path),
            "stream_id": stream_id,
        },
        daemon=True,
    )
    worker.start()
    try:
        assert entered.wait(5), "worker never reached model resolution"
        warning = _wait_for_timeout_warning(event_queue, timeout=5)
    finally:
        release.set()
        worker.join(10)

    assert warning is not None, (
        "watchdog disarmed before run_conversation(); a worker parked in "
        "pre-run model resolution stayed silent")
    assert warning["stream_id"] == stream_id


def test_watchdog_disarms_before_pending_steer_settle(tmp_path, monkeypatch):
    """Round 3: a raising ``_settle_pending_steer()`` must not leave it armed.

    ``_settle_pending_steer()`` is the first teardown call in ``finally`` and
    can raise (``update_active_run``). If the watchdog were disarmed after it,
    the raise would skip the disarm and the deadline would fire a false
    "worker is blocked" warning for a turn that has already finished.

    The worker is driven into the pre-invoke admission failure branch: it
    returns before ``run_conversation()`` without a terminal ``done`` /
    ``apperror`` frame, so ``finally`` is the first caller of
    ``_settle_pending_steer()``.
    """
    sid = "settle-raise-session"
    stream_id = "settle-raise-stream"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)
    _worker_patches(monkeypatch, _session)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    # _agent_can_invoke() compares the constructed candidate against the
    # registry entry. Never returning the candidate makes admission fail
    # without setting cancel_event, so the teardown settles a live stream.
    class _NeverMatchingAgents(dict):
        def get(self, key, default=None):
            return default if default is not None else object()

    monkeypatch.setattr(streaming, "AGENT_INSTANCES", _NeverMatchingAgents())

    _real_update_active_run = streaming.update_active_run

    def _fail_on_finalize(stream_id_arg, **metadata):
        if metadata.get("phase") == "finalizing":
            raise RuntimeError("settle teardown boom")
        return _real_update_active_run(stream_id_arg, **metadata)

    monkeypatch.setattr(streaming, "update_active_run", _fail_on_finalize)

    # The settle raise escapes the worker's finally; the contract under test
    # is that it cannot leave the watchdog armed.
    with pytest.raises(RuntimeError, match="settle teardown boom"):
        streaming._run_agent_streaming(
            session_id=sid,
            msg_text="Do the task.",
            model="gpt-4o",
            workspace=str(tmp_path),
            stream_id=stream_id,
        )

    # Outlive the deadline: an armed watchdog would fire here.
    time.sleep(1.2)

    assert _timeout_warnings(_drain(event_queue)) == [], (
        "watchdog was still armed after finally teardown raised; it fired a "
        "false 'worker is blocked' warning for a finished turn")


def test_settle_raise_does_not_leak_the_skill_home_patch_lock(tmp_path, monkeypatch):
    """Round 4: a raising settle must not leak the process-wide skill lock.

    ``_settle_pending_steer()`` is the FIRST teardown call in the outer
    ``finally``. A raise there used to escape the block and skip every later
    step — including ``_SKILL_HOME_MODULE_PATCH_LOCK.release()`` — so the
    process-wide lock stayed held by the dying worker FOREVER.

    A later worker that needs the same lock (the models-catalog rebuild
    thread, or another turn's profile setup) then parks on it indefinitely.
    In CI that surfaced as a 7-failure mass red in
    ``test_profile_switch_models_disk_cache.py`` and two 60 s timeouts in
    ``test_self_heal_worker_cancellation.py`` — while master stayed green.

    The lock is only TAKEN on the legacy fallback path (no context-local home
    override available), which is why the leak was CI-only: CI installs no
    Hermes Agent, so the override is never installed and the lock is always
    taken. This test forces that fallback explicitly so the leak is caught in
    EVERY environment, not only where the Agent is missing.
    """
    from api import profiles

    sid = "lockleak-session"
    stream_id = "lockleak-stream-01"
    _session, event_queue = _seed_session(tmp_path, monkeypatch, sid, stream_id)
    _worker_patches(monkeypatch, _session)
    monkeypatch.setenv("HERMES_WEBUI_TURN_START_TIMEOUT", "0.5")

    # Force the legacy fallback: no context-local home override -> the worker
    # acquires the process-wide lock (the CI shape).
    monkeypatch.setattr(streaming, "_set_streaming_hermes_home_override",
                        lambda _home: (None, None, False))

    class _NeverMatchingAgents(dict):
        def get(self, key, default=None):
            return default if default is not None else object()

    monkeypatch.setattr(streaming, "AGENT_INSTANCES", _NeverMatchingAgents())

    _real_update_active_run = streaming.update_active_run

    def _fail_on_finalize(stream_id_arg, **metadata):
        if metadata.get("phase") == "finalizing":
            raise RuntimeError("settle teardown boom")
        return _real_update_active_run(stream_id_arg, **metadata)

    monkeypatch.setattr(streaming, "update_active_run", _fail_on_finalize)

    with pytest.raises(RuntimeError, match="settle teardown boom"):
        streaming._run_agent_streaming(
            session_id=sid,
            msg_text="Do the task.",
            model="gpt-4o",
            workspace=str(tmp_path),
            stream_id=stream_id,
        )

    # The lock must be free for the next worker. A DIFFERENT thread must be
    # able to take it — that is exactly what the catalog rebuild thread does.
    lock = profiles._SKILL_HOME_MODULE_PATCH_LOCK
    acquired = {}

    def _other_thread():
        got = lock.acquire(timeout=5)
        acquired["ok"] = got
        if got:
            lock.release()

    probe = threading.Thread(target=_other_thread, daemon=True)
    probe.start()
    probe.join(10)

    assert acquired.get("ok"), (
        "the skill-home patch lock was leaked by the raising settle: a later "
        "worker would park on it forever (this is what turned PR #9221's own "
        "settle-raises test into a CI-only mass failure)")


def test_finally_disarms_watchdog_before_pending_steer_settle():
    """Round 3, review note 4: ordering contract inside the outer ``finally``.

    ``_settle_pending_steer()`` can raise, and a raise skips every later
    statement in ``finally``. The disarm must therefore come first. Pinned at
    source level because ``_steer_settled`` is set before the only injectable
    raise, so a black-box worker cannot observe the pre-fix ordering (the
    round-2 code disarmed earlier, after the session lock).

    The settle call is located by regex so the assertion is about ORDER, not
    about the exact indentation of the call site (round 4 wrapped the settle
    in a try/except, which moved it one level deeper).
    """
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "api" / "streaming.py").read_text()
    fn_start = src.index("def _run_agent_streaming(")
    finally_at = src.index("\n    finally:\n", fn_start)
    # The outer finally's first statements only; the metering teardown follows.
    window = src[finally_at:finally_at + 2000]

    disarm_at = window.index("_turn_start_watchdog_done.set()")
    settle_match = re.search(r"^\s*_settle_pending_steer\(\)\s*$", window, re.M)
    assert settle_match is not None, "the settle call is gone from the finally"
    settle_at = settle_match.start()
    assert disarm_at < settle_at, (
        "the turn-start watchdog must be disarmed before "
        "_settle_pending_steer(): a raise there would skip the disarm and "
        "leave a false 'worker is blocked' warning armed")
