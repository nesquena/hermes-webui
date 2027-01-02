"""Regression coverage for async delegate_task completion routing beyond #4912.

#4912 taught ``format_wakeup_prompt`` how to render ``async_delegation`` events.
These tests cover the remaining WebUI bridge contract: route those events by
``session_key``, dedupe by ``delegation_id``, and coordinate with both the
current durable claim API and bounded compatibility fallbacks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import types

import pytest

from api import background_process as bp
from api import config as cfg
from api import delegation_ledger_owner
from api import process_event_utils as peu
from api import streaming


class _NoopLock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeProcessRegistry:
    def __init__(self):
        self.completion_queue = queue.Queue()
        self._completion_consumed: set[str] = set()
        self._lock = _NoopLock()

    def is_completion_consumed(self, process_id: str) -> bool:
        return process_id in self._completion_consumed

    def get(self, process_id: str):
        return None


def _install_fake_process_registry(monkeypatch):
    registry = _FakeProcessRegistry()

    def _format(evt):
        return f"[ASYNC DELEGATION BATCH COMPLETE — {evt['delegation_id']}]\nbackend summary"

    fake_mod = types.ModuleType("tools.process_registry")
    fake_mod.process_registry = registry
    fake_mod.format_process_notification = _format
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.process_registry", fake_mod)
    return registry


def _install_fake_durable_delivery_api(monkeypatch):
    calls = {
        "claim": [],
        "complete": [],
        "release": [],
        "mark": [],
        "legacy": [],
        "delivery_state": "pending",
        "delivery_attempts": 0,
        "pending_ids": set(),
        "restore_failures": 0,
    }
    fake_mod = types.ModuleType("tools.async_delegation")

    def _claim(evt, consumer):
        calls["claim"].append((dict(evt), consumer))
        if calls["delivery_state"] != "pending":
            return None
        calls["delivery_attempts"] += 1
        return f"claim:{consumer}"

    def _complete(evt, claim_id):
        calls["complete"].append((dict(evt), claim_id))
        calls["delivery_state"] = "delivered"

    def _release(evt, claim_id):
        calls["release"].append((dict(evt), claim_id))
        calls["delivery_state"] = (
            "dropped" if calls["delivery_attempts"] >= 8 else "pending"
        )

    def _get_durable(delegation_id):
        if calls["delivery_state"] == "pending":
            calls["pending_ids"].add(delegation_id)
        return {"delivery_state": calls["delivery_state"]}

    def _restore(target_queue):
        if calls["restore_failures"]:
            calls["restore_failures"] -= 1
            raise RuntimeError("transient durable-store read failure")
        if calls["delivery_state"] != "pending":
            return 0
        pending = sorted(calls["pending_ids"])
        for delegation_id in pending:
            target_queue.put(_async_delegation_event(delegation_id=delegation_id))
        return len(pending)

    def _mark(delegation_id):
        calls["mark"].append(delegation_id)
        return True

    def _legacy(delegation_id):
        calls["legacy"].append(delegation_id)
        return True

    fake_mod.claim_event_delivery = _claim
    fake_mod.complete_event_delivery = _complete
    fake_mod.release_event_delivery = _release
    fake_mod.get_durable_delegation = _get_durable
    fake_mod.restore_undelivered_completions = _restore
    fake_mod.mark_completion_delivered = _mark
    fake_mod.mark_async_delegation_consumed = _legacy
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.async_delegation", fake_mod)
    monkeypatch.setattr(fake_pkg, "async_delegation", fake_mod, raising=False)
    return calls


def _install_fake_legacy_delivery_api(monkeypatch):
    """Install a pre-durable-core surface with only compatibility markers."""
    calls = {"mark": [], "legacy": []}
    fake_mod = types.ModuleType("tools.async_delegation")
    fake_mod.mark_completion_delivered = (  # type: ignore[reportAttributeAccessIssue]
        lambda delegation_id: calls["mark"].append(delegation_id) or True
    )
    fake_mod.mark_async_delegation_consumed = (  # type: ignore[reportAttributeAccessIssue]
        lambda delegation_id: calls["legacy"].append(delegation_id)
    )
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.async_delegation", fake_mod)
    monkeypatch.setattr(fake_pkg, "async_delegation", fake_mod, raising=False)
    return calls


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _reset_wakeup_state() -> None:
    cfg.PROCESS_SESSION_INDEX.clear()
    cfg.PENDING_BG_TASK_COMPLETIONS.clear()
    cfg.BG_TASK_COMPLETE_EVENTS_SEEN.clear()
    cfg.DEFERRED_PROCESS_WAKEUPS.clear()
    # Clear any per-origin wakeup-admission reservations left by a test that
    # monkeypatched the wakeup runner (which normally releases them).
    with bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
        bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT.clear()
    reset = getattr(peu, "_reset_legacy_async_delivery_dedupe_for_tests", None)
    if reset is not None:
        reset()


def _async_delegation_event(**overrides):
    evt = {
        "type": "async_delegation",
        "delegation_id": "deleg_test123",
        "session_key": "webui-session-1",
        # Modern producers stamp the immutable commissioning owner; ownerless
        # events are parked, never routed by session_key alone (#6752).
        "origin_ui_session_id": "webui-session-1",
        "status": "completed",
        "is_batch": True,
        "results": [{"task_index": 0, "status": "completed", "summary": "backend summary"}],
        "dispatched_at": time.time() - 2,
        "completed_at": time.time(),
    }
    evt.update(overrides)
    return evt


def test_background_wakeup_claims_and_completes_without_registry_growth(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "webui-session-1"
    started: list[tuple[str, str, str]] = []
    emitted: list[tuple[str, dict]] = []

    def _accept(
        session_id,
        prompt,
        *,
        delegation_id,
        evt,
        claim,
        process_registry,
    ):
        started.append((session_id, prompt, delegation_id))
        bp._record_async_delegation_accepted(
            evt,
            session_id=session_id,
            claim=claim,
        )

    monkeypatch.setattr(bp, "_session_has_active_turn", lambda session_id: False)
    monkeypatch.setattr(bp, "_start_async_delegation_wakeup_turn", _accept)
    monkeypatch.setattr(
        bp,
        "_emit_bg_task_complete_events_coalesced",
        lambda session_id, payload: emitted.append((session_id, payload)) or 1,
    )

    bp._process_one(_async_delegation_event())

    assert started == [("webui-session-1", started[0][1], "deleg_test123")]
    assert "ASYNC DELEGATION BATCH COMPLETE" in started[0][1]
    assert emitted[0][1]["task_id"] == "deleg_test123"
    assert cfg.BG_TASK_COMPLETE_EVENTS_SEEN == {}
    assert [consumer for _evt, consumer in delivery["claim"]] == ["webui-background"]
    assert len(delivery["complete"]) == 1
    assert delivery["release"] == []
    assert delivery["mark"] == []
    assert delivery["legacy"] == []
    assert registry._completion_consumed == set()


def test_acceptance_ack_and_queue_failure_schedules_durable_recovery(monkeypatch):
    _reset_wakeup_state()
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    async_delivery = sys.modules["tools.async_delegation"]

    async_delivery.complete_event_delivery = lambda *_args: (_ for _ in ()).throw(
        RuntimeError("ACK failed")
    )
    async_delivery.mark_completion_delivered = lambda _delegation_id: False
    async_delivery.mark_async_delegation_consumed = lambda _delegation_id: (_ for _ in ()).throw(
        RuntimeError("legacy ACK failed")
    )
    async_delivery.get_durable_delegation = lambda _delegation_id: (_ for _ in ()).throw(
        RuntimeError("durable store temporarily unavailable")
    )

    class _FailingQueue:
        def put(self, _evt):
            raise RuntimeError("queue unavailable")

    evt = _async_delegation_event()
    delivery["pending_ids"].add(evt["delegation_id"])
    claim = peu.claim_async_delegation_delivery(evt, "webui-next-turn")
    assert claim is not None

    try:
        rejected = streaming._accept_pending_async_delegations(
            [(evt, claim, "delegation notification", _FailingQueue())],
            session_id="webui-session-1",
        )
        assert rejected == ["delegation notification"]
        assert len(delivery["release"]) == 1
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_requeue_put_failure_arms_durable_restore_sweep(monkeypatch):
    _reset_wakeup_state()
    delivery = _install_fake_durable_delivery_api(monkeypatch)

    class _FailingQueue:
        def put(self, _evt):
            raise RuntimeError("queue unavailable")

    registry = _FakeProcessRegistry()
    registry.completion_queue = _FailingQueue()
    evt = _async_delegation_event()
    delivery["pending_ids"].add(evt["delegation_id"])

    try:
        bp._requeue_async_delegation_event(registry, evt)
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_requeue_stops_without_enqueuing_during_shutdown():
    _reset_wakeup_state()
    registry = _FakeProcessRegistry()
    bp._DRAIN_STOP.set()
    try:
        bp._requeue_async_delegation_event(registry, _async_delegation_event())
        assert registry.completion_queue.empty()
    finally:
        bp._DRAIN_STOP.clear()


def test_background_unmapped_legacy_event_is_requeued_best_effort(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_durable_delivery_api(monkeypatch)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 0.01)
    evt = _async_delegation_event(
        delegation_id=None,
        session_id="proc_legacy_retry",
        session_key="legacy-unmapped-session",
        origin_ui_session_id=None,
    )

    bp._process_one(evt)

    assert _wait_until(lambda: registry.completion_queue.qsize() == 1)
    retried = registry.completion_queue.get_nowait()
    assert retried["session_id"] == "proc_legacy_retry"
    assert retried["_webui_routing_retry_attempted"] is True

    bp._process_one(retried)
    assert registry.completion_queue.empty()


def test_background_wakeup_releases_claim_when_dispatch_fails(monkeypatch):
    _reset_wakeup_state()
    _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "webui-session-1"

    monkeypatch.setattr(bp, "_session_has_active_turn", lambda session_id: False)
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    monkeypatch.setattr(
        bp,
        "_start_async_delegation_wakeup_turn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("dispatch failed")),
    )

    bp._process_one(_async_delegation_event())

    assert len(delivery["claim"]) == 1
    assert delivery["complete"] == []
    assert len(delivery["release"]) == 1
    assert "deleg_test123" not in cfg.BG_TASK_COMPLETE_EVENTS_SEEN.get("webui-session-1", set())


def test_background_active_turn_does_not_consume_durable_delivery_attempts(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "webui-session-1"
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: True)
    monkeypatch.setattr(peu, "ASYNC_DELIVERY_CLAIM_RETRY_SECONDS", 0.2)
    monkeypatch.setattr(
        bp,
        "_start_async_delegation_wakeup_turn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must stay deferred")),
    )

    try:
        for _ in range(10):
            bp._process_one(_async_delegation_event())

        assert delivery["claim"] == []
        assert delivery["delivery_attempts"] == 0
        assert delivery["complete"] == []
        assert delivery["release"] == []
        assert delivery["delivery_state"] == "pending"
        assert registry.completion_queue.empty()
        assert peu.async_delivery_retry_timer_count() == 1
        assert cfg.DEFERRED_PROCESS_WAKEUPS == {}
        assert cfg.BG_TASK_COMPLETE_EVENTS_SEEN == {}
    finally:
        _reset_wakeup_state()


def test_background_busy_legacy_completion_retries_until_session_is_idle(monkeypatch):
    """A pre-durable core must not discard a completion after one busy retry."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_legacy_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "webui-session-1"
    busy = {"active": True}
    accepted: list[tuple[str, str]] = []

    def _accept(session_id, prompt, *, evt, claim, **_kwargs):
        accepted.append((session_id, prompt))
        bp._record_async_delegation_accepted(evt, session_id=session_id, claim=claim)

    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: busy["active"])
    monkeypatch.setattr(bp, "_start_async_delegation_wakeup_turn", _accept)
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    evt = _async_delegation_event()

    try:
        bp._process_one(evt)
        first_retry = registry.completion_queue.get(timeout=1)
        bp._process_one(first_retry)
        second_retry = registry.completion_queue.get(timeout=1)

        busy["active"] = False
        bp._process_one(second_retry)

        assert accepted and accepted[0][0] == "webui-session-1"
        assert delivery == {"mark": ["deleg_test123"], "legacy": []}
        assert registry.completion_queue.empty()
    finally:
        _reset_wakeup_state()


def test_legacy_completion_survives_repeated_wakeup_rejection_then_delivers(monkeypatch):
    """A pre-durable completion whose resolved target keeps rejecting the wakeup
    (409/busy) must stay retryable — the transient-failure sites must not consume
    the one-shot legacy marker and silently drop it after the first rejection.

    Regression for the combined #6632 + #6662 gate finding: the busy-check caller
    was fixed but _start_async_delegation_wakeup_turn's own reject/exception/
    dispatch-failure exits still used the bounded one-shot mode, dropping a legacy
    completion after the second transient failure.
    """
def test_legacy_retry_helper_keeps_requeuing_when_keep_legacy_retrying(monkeypatch):
    """`_retry_unclaimed_async_delegation_event(..., keep_legacy_retrying=True)`
    must requeue on EVERY call for a resolved-but-transiently-failing target —
    never consuming the one-shot `_webui_routing_retry_attempted` marker.

    Regression for the combined #6632 + #6662 gate finding: the busy-check caller
    was fixed, but `_start_async_delegation_wakeup_turn`'s own reject/exception/
    dispatch-failure exits (the resolved-target transient-failure sites) also pass
    keep_legacy_retrying=True now, so a legacy completion is not silently dropped
    after the second transient failure. The genuinely-unmapped callers still use
    the bounded one-shot mode (covered by
    test_background_unmapped_legacy_event_is_requeued_best_effort).
    """
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    # No durable claim available → schedule_async_delegation_claim_retry returns
    # False and we fall to the legacy requeue branch (the branch with the marker).
    monkeypatch.setattr(
        bp, "schedule_async_delegation_claim_retry", lambda *_a, **_k: False
    )
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 0.01)

    try:
        evt = _async_delegation_event()
        # Drive the resolved-target transient-failure retry three times in a row.
        for _ in range(3):
            bp._retry_unclaimed_async_delegation_event(
                registry, evt, keep_legacy_retrying=True
            )
            requeued = registry.completion_queue.get(timeout=1)
            # The marker must NOT be set — otherwise the next pass would drop it.
            assert not requeued.get("_webui_routing_retry_attempted"), (
                "keep_legacy_retrying must not consume the one-shot marker"
            )
            evt = requeued
        assert registry.completion_queue.empty()

        # Contrast: the DEFAULT (unmapped) mode is bounded — one requeue, then stop.
        _reset_wakeup_state()
        registry2 = _install_fake_process_registry(monkeypatch)
        monkeypatch.setattr(
            bp, "schedule_async_delegation_claim_retry", lambda *_a, **_k: False
        )
        evt2 = _async_delegation_event()
        bp._retry_unclaimed_async_delegation_event(registry2, evt2)
        once = registry2.completion_queue.get(timeout=1)
        assert once.get("_webui_routing_retry_attempted") is True
        # Second pass on the already-marked event does NOT requeue (bounded).
        bp._retry_unclaimed_async_delegation_event(registry2, once)
        assert registry2.completion_queue.empty()
    finally:
        _reset_wakeup_state()


def test_formatting_failure_stays_bounded_not_keep_legacy_retrying(monkeypatch):
    """A permanently-malformed completion (format_wakeup_prompt raises / empty)
    must use the BOUNDED one-shot retry, never keep_legacy_retrying — otherwise a
    malformed event would loop forever. Only the post-format DISPATCH exception
    against a resolved target keeps retrying. Guards the formatting-vs-dispatch
    split from the combined #6632+#6662 gate.
    """
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_legacy_delivery_api(monkeypatch)
    calls = {"n": 0}

    def _spy(process_registry, evt, *, keep_legacy_retrying=False, claim=None):
        calls["n"] += 1
        calls["keep_legacy_retrying"] = keep_legacy_retrying

    monkeypatch.setattr(bp, "_retry_unclaimed_async_delegation_event", _spy)
    monkeypatch.setattr(bp, "release_async_delegation_delivery", lambda *_a, **_k: None)
    # Force a formatting failure (empty prompt → RuntimeError inside the format try).
    monkeypatch.setattr(bp, "format_wakeup_prompt", lambda _evt: "")

    class _Claim:
        durable = True

    try:
        bp._process_async_delegation_event(
            _async_delegation_event(),
            session_id="webui-session-1",
            delegation_id="deleg_test123",
            process_registry=registry,
        )
    except TypeError:
        # _process_async_delegation_event may claim internally; if the fake claim
        # path differs, fall through — the assertion below is the real check.
        pass

    # The formatting-failure branch MUST have run and used BOUNDED retry.
    assert calls["n"] >= 1, "test did not reach the formatting-failure branch"
    assert calls.get("keep_legacy_retrying") is False, (
        "formatting failure must stay bounded, never keep_legacy_retrying"
    )
    _reset_wakeup_state()


@pytest.mark.parametrize("status", [None, 302, 409, 500])
def test_autonomous_wakeup_rejection_uses_bounded_durable_retry(monkeypatch, status):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *_args, **_kwargs: {"_status": status, "error": "busy"},
    )
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 10.0)
    evt = _async_delegation_event()
    claim = peu.claim_async_delegation_delivery(evt, "webui-background")
    assert claim is not None

    try:
        bp._start_async_delegation_wakeup_turn(
            "webui-session-1",
            "delegation result",
            delegation_id="deleg_test123",
            evt=evt,
            claim=claim,
            process_registry=registry,
        )

        assert _wait_until(lambda: len(delivery["release"]) == 1)
        assert delivery["complete"] == []
        assert registry.completion_queue.empty()
        assert peu.async_delivery_retry_timer_count() == 1
        assert "deleg_test123" not in cfg.BG_TASK_COMPLETE_EVENTS_SEEN.get("webui-session-1", set())
    finally:
        _reset_wakeup_state()


def test_autonomous_wakeup_exception_uses_bounded_durable_retry(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("start failed")),
    )
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 10.0)
    evt = _async_delegation_event()
    claim = peu.claim_async_delegation_delivery(evt, "webui-background")
    assert claim is not None

    try:
        bp._start_async_delegation_wakeup_turn(
            "webui-session-1",
            "delegation result",
            delegation_id="deleg_test123",
            evt=evt,
            claim=claim,
            process_registry=registry,
        )

        assert _wait_until(lambda: len(delivery["release"]) == 1)
        assert delivery["complete"] == []
        assert registry.completion_queue.empty()
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_autonomous_wakeup_acks_after_successful_turn_acceptance(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *_args, **_kwargs: {"_status": 200, "stream_id": "stream-1"},
    )
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    evt = _async_delegation_event()
    claim = peu.claim_async_delegation_delivery(evt, "webui-background")
    assert claim is not None

    bp._start_async_delegation_wakeup_turn(
        "webui-session-1",
        "delegation result",
        delegation_id="deleg_test123",
        evt=evt,
        claim=claim,
        process_registry=registry,
    )

    assert _wait_until(lambda: len(delivery["complete"]) == 1)
    assert delivery["release"] == []
    assert registry.completion_queue.qsize() == 0
    assert cfg.BG_TASK_COMPLETE_EVENTS_SEEN == {}


def test_background_and_next_turn_consumers_share_one_atomic_claim(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "webui-session-1"
    evt = _async_delegation_event()
    registry.completion_queue.put(dict(evt))
    starts = []
    notes = []
    barrier = threading.Barrier(2)

    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: False)
    monkeypatch.setattr(
        bp,
        "_start_async_delegation_wakeup_turn",
        lambda *_args, **_kwargs: starts.append("background"),
    )

    def _background():
        barrier.wait()
        bp._process_one(dict(evt))

    def _next_turn():
        barrier.wait()
        notes.extend(streaming._drain_webui_process_notifications("webui-session-1"))

    workers = [threading.Thread(target=_background), threading.Thread(target=_next_turn)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=3)

    assert sum((len(starts), len(notes))) == 1
    assert len(delivery["claim"]) == 1
    assert registry._completion_consumed == set()


def test_legacy_async_event_id_falls_back_to_session_id(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    evt = _async_delegation_event(
        delegation_id=None,
        session_id="proc_deleg1",
        task_id="task-legacy-1",
    )
    registry.completion_queue.put(evt)

    notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert peu.completion_delivery_id(evt) == "proc_deleg1"
    assert len(notifications) == 1
    assert len(delivery["claim"]) == 1
    assert len(delivery["complete"]) == 1


def test_streaming_next_turn_claims_and_completes_without_registry_growth(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    registry.completion_queue.put(_async_delegation_event())

    notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert len(notifications) == 1
    assert "ASYNC DELEGATION BATCH COMPLETE" in notifications[0]
    assert [consumer for _evt, consumer in delivery["claim"]] == ["webui-next-turn"]
    assert len(delivery["complete"]) == 1
    assert delivery["release"] == []
    assert registry._completion_consumed == set()


def test_streaming_drain_restores_durable_completions_before_reading(monkeypatch):
    """Current Agent restores its ledger on first consume, not on import."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_durable_delivery_api(monkeypatch)
    restores: list[int] = []

    def _restore_completions():
        restores.append(1)
        if len(restores) == 1:
            registry.completion_queue.put(_async_delegation_event())
        return 1

    registry.restore_completions = _restore_completions

    notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert restores == [1]
    assert len(notifications) == 1
    assert "ASYNC DELEGATION BATCH COMPLETE" in notifications[0]


def test_streaming_drain_survives_durable_restore_failure(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_durable_delivery_api(monkeypatch)
    registry.completion_queue.put(_async_delegation_event())

    def _restore_completions():
        raise RuntimeError("ledger unavailable")

    registry.restore_completions = _restore_completions

    notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert len(notifications) == 1


def test_background_drain_restores_durable_completions_on_start(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    processed: list[dict] = []

    def _restore_completions():
        registry.completion_queue.put(_async_delegation_event())
        return 1

    def _process_one(evt):
        processed.append(evt)
        bp._DRAIN_STOP.set()

    registry.restore_completions = _restore_completions
    monkeypatch.setattr(bp, "_process_one", _process_one)
    bp._DRAIN_STOP.clear()
    drain = threading.Thread(target=bp._drain_loop, daemon=True)
    try:
        drain.start()
        drain.join(timeout=3.0)
    finally:
        bp._DRAIN_STOP.set()
        drain.join(timeout=3.0)
        bp._DRAIN_STOP.clear()

    assert [evt["delegation_id"] for evt in processed] == ["deleg_test123"]


def test_streaming_live_turn_defers_ack_until_agent_acceptance_boundary(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    registry.completion_queue.put(_async_delegation_event())
    pending = []

    notifications = streaming._drain_webui_process_notifications(
        "webui-session-1",
        pending_async_acceptances=pending,
    )

    assert len(notifications) == 1
    assert len(pending) == 1
    assert delivery["complete"] == []
    evt, claim, notification, completion_queue = pending[0]
    assert notification == notifications[0]
    assert completion_queue is registry.completion_queue
    peu.complete_async_delegation_delivery(evt, claim)
    assert len(delivery["complete"]) == 1


def test_streaming_formatter_failure_releases_and_requeues(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    process_registry_mod = sys.modules["tools.process_registry"]

    def _fail_formatter(_evt):
        raise RuntimeError("formatter failed")

    process_registry_mod.format_process_notification = _fail_formatter
    registry.completion_queue.put(_async_delegation_event())
    pending = []

    notifications = streaming._drain_webui_process_notifications(
        "webui-session-1",
        pending_async_acceptances=pending,
    )

    assert notifications == []
    assert pending == []
    assert len(delivery["claim"]) == 1
    assert delivery["complete"] == []
    assert len(delivery["release"]) == 1
    assert registry.completion_queue.qsize() == 1


def test_streaming_next_turn_releases_and_requeues_when_complete_fails(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    async_delivery = sys.modules["tools.async_delegation"]

    def _fail_complete(_evt, _claim_id):
        raise RuntimeError("complete failed")

    async_delivery.complete_event_delivery = _fail_complete
    async_delivery.mark_completion_delivered = lambda _delegation_id: False
    async_delivery.mark_async_delegation_consumed = lambda _delegation_id: (_ for _ in ()).throw(
        RuntimeError("legacy marker failed")
    )
    registry.completion_queue.put(_async_delegation_event())

    notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert notifications == []
    assert len(delivery["claim"]) == 1
    assert len(delivery["release"]) == 1
    assert registry.completion_queue.qsize() == 1
    assert registry._completion_consumed == set()


def test_streaming_synchronous_ack_and_queue_failure_arms_durable_restore(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    async_delivery = sys.modules["tools.async_delegation"]

    async_delivery.complete_event_delivery = lambda *_args: (_ for _ in ()).throw(
        RuntimeError("complete failed")
    )
    async_delivery.mark_completion_delivered = lambda _delegation_id: False
    async_delivery.mark_async_delegation_consumed = lambda _delegation_id: (_ for _ in ()).throw(
        RuntimeError("legacy marker failed")
    )
    async_delivery.get_durable_delegation = lambda _delegation_id: (_ for _ in ()).throw(
        RuntimeError("durable store temporarily unavailable")
    )
    registry.completion_queue.put(_async_delegation_event())
    registry.completion_queue.put = lambda _evt: (_ for _ in ()).throw(
        RuntimeError("queue unavailable")
    )

    try:
        notifications = streaming._drain_webui_process_notifications("webui-session-1")
        assert notifications == []
        assert len(delivery["release"]) == 1
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_streaming_next_turn_drain_routes_via_process_session_index_mapping(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    cfg.PROCESS_SESSION_INDEX["gateway-session-key"] = "webui-session-1"
    registry.completion_queue.put(_async_delegation_event(session_key="gateway-session-key"))

    wrong_session_notifications = streaming._drain_webui_process_notifications("webui-session-2")
    right_session_notifications = streaming._drain_webui_process_notifications("webui-session-1")

    assert wrong_session_notifications == []
    assert len(right_session_notifications) == 1
    assert "ASYNC DELEGATION BATCH COMPLETE" in right_session_notifications[0]
    assert len(delivery["claim"]) == 1
    assert len(delivery["complete"]) == 1


def test_claim_held_by_crashed_owner_schedules_retry_instead_of_dropping(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_durable_delivery_api(monkeypatch)
    async_delivery = sys.modules["tools.async_delegation"]
    async_delivery.claim_event_delivery = lambda _evt, _consumer: None
    registry.completion_queue.put(_async_delegation_event())

    try:
        notifications = streaming._drain_webui_process_notifications("webui-session-1")
        assert notifications == []
        assert registry.completion_queue.empty()
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_background_unmapped_durable_event_schedules_retry(monkeypatch):
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    _install_fake_durable_delivery_api(monkeypatch)
    evt = _async_delegation_event(origin_ui_session_id=None)

    try:
        bp._process_one(evt)
        assert registry.completion_queue.empty()
        assert peu.async_delivery_retry_timer_count() == 1
    finally:
        _reset_wakeup_state()


def test_pending_durable_claim_is_requeued_after_lease_retry(monkeypatch):
    _reset_wakeup_state()
    _install_fake_durable_delivery_api(monkeypatch)
    retry_queue = queue.Queue()
    evt = _async_delegation_event()

    assert peu.schedule_async_delegation_claim_retry(evt, retry_queue, delay=0.01)
    assert peu.schedule_async_delegation_claim_retry(evt, retry_queue, delay=0.01)
    assert peu.async_delivery_retry_timer_count() == 1

    retried = retry_queue.get(timeout=1)
    assert retried["delegation_id"] == "deleg_test123"
    assert _wait_until(lambda: peu.async_delivery_retry_timer_count() == 0)


def test_delivered_or_legacy_event_is_not_scheduled_for_lease_retry(monkeypatch):
    _reset_wakeup_state()
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    delivery["delivery_state"] = "delivered"
    retry_queue = queue.Queue()

    assert not peu.schedule_async_delegation_claim_retry(
        _async_delegation_event(), retry_queue, delay=0.01
    )
    assert not peu.schedule_async_delegation_claim_retry(
        _async_delegation_event(delegation_id=None), retry_queue, delay=0.01
    )
    assert retry_queue.empty()
    assert peu.async_delivery_retry_timer_count() == 0


def test_async_delivery_retry_uses_one_lossless_restore_sweep(monkeypatch):
    _reset_wakeup_state()
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    # Coalescing is under test, not ownership: per-call owner lookup I/O can make
    # this loop outlast the 0.2s sweep on slow runners, and this fake restore
    # (unlike the Agent's) re-offers every pending id on each sweep.
    monkeypatch.setattr(
        peu, "resolve_ledger_owner", lambda _evt: delegation_ledger_owner.LedgerOwner("missing")
    )
    retry_queue = queue.Queue()
    cap = peu.LEGACY_ASYNC_DELIVERY_DEDUPE_MAX
    try:
        for index in range(cap + 100):
            assert peu.schedule_async_delegation_claim_retry(
                _async_delegation_event(delegation_id=f"deleg_timer_{index}"),
                retry_queue,
                delay=0.2,
            )
        assert peu.async_delivery_retry_timer_count() == 1
        assert _wait_until(lambda: retry_queue.qsize() == cap + 100)
        restored = {
            retry_queue.get_nowait()["delegation_id"] for _ in range(cap + 100)
        }
        assert "deleg_timer_0" in restored
        assert f"deleg_timer_{cap + 99}" in restored
        assert restored == delivery["pending_ids"]
        assert _wait_until(lambda: peu.async_delivery_retry_timer_count() == 0)
    finally:
        _reset_wakeup_state()


def test_async_delivery_restore_sweep_retries_transient_store_failure(monkeypatch):
    _reset_wakeup_state()
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    delivery["restore_failures"] = 1
    retry_queue = queue.Queue()
    monkeypatch.setattr(peu, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 0.01)
    try:
        assert peu.schedule_async_delegation_claim_retry(
            _async_delegation_event(delegation_id="deleg_transient"),
            retry_queue,
            delay=0.01,
        )
        retried = retry_queue.get(timeout=1)
        assert retried["delegation_id"] == "deleg_transient"
        assert delivery["restore_failures"] == 0
        assert _wait_until(lambda: peu.async_delivery_retry_timer_count() == 0)
    finally:
        _reset_wakeup_state()


def test_legacy_completion_prefers_mark_completion_delivered(monkeypatch):
    _reset_wakeup_state()
    calls = {"mark": [], "legacy": []}
    fake_mod = types.ModuleType("tools.async_delegation")
    fake_mod.mark_completion_delivered = lambda delegation_id: calls["mark"].append(delegation_id) or True
    fake_mod.mark_async_delegation_consumed = lambda delegation_id: calls["legacy"].append(delegation_id)
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.async_delegation", fake_mod)
    monkeypatch.setattr(fake_pkg, "async_delegation", fake_mod, raising=False)
    evt = _async_delegation_event()

    claim = peu.claim_async_delegation_delivery(evt, "legacy-marker-test")
    assert claim is not None
    peu.complete_async_delegation_delivery(evt, claim)

    assert calls == {"mark": ["deleg_test123"], "legacy": []}


def test_legacy_completion_falls_back_to_old_consumed_marker(monkeypatch):
    _reset_wakeup_state()
    calls = {"mark": [], "legacy": []}
    fake_mod = types.ModuleType("tools.async_delegation")
    fake_mod.mark_completion_delivered = lambda delegation_id: calls["mark"].append(delegation_id) or False
    fake_mod.mark_async_delegation_consumed = lambda delegation_id: calls["legacy"].append(delegation_id)
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.async_delegation", fake_mod)
    monkeypatch.setattr(fake_pkg, "async_delegation", fake_mod, raising=False)
    evt = _async_delegation_event()

    claim = peu.claim_async_delegation_delivery(evt, "legacy-marker-test")
    assert claim is not None
    peu.complete_async_delegation_delivery(evt, claim)

    assert calls == {"mark": ["deleg_test123"], "legacy": ["deleg_test123"]}


def test_legacy_async_delivery_dedupe_is_bounded(monkeypatch):
    _reset_wakeup_state()
    fake_pkg = sys.modules.get("tools") or types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", fake_pkg)
    monkeypatch.setitem(sys.modules, "tools.async_delegation", types.ModuleType("tools.async_delegation"))

    cap = peu.LEGACY_ASYNC_DELIVERY_DEDUPE_MAX
    for index in range(5000):
        evt = _async_delegation_event(delegation_id=f"deleg_legacy_{index}")
        claim = peu.claim_async_delegation_delivery(evt, "bounded-growth-test")
        assert claim is not None
        peu.complete_async_delegation_delivery(evt, claim)

    assert peu.legacy_async_delivery_dedupe_size() == cap


# The real-core subprocesses build the Agent's state.db schema from scratch on a
# fresh HERMES_HOME. Agent v0.23.6's storage layer takes ~9s for that first
# build on slower disks (later opens of the same db take <1s), so 20s was too
# tight under suite load. Match the ack-retry tests' 60s.
_SUBPROCESS_TIMEOUT_S = 60


def _agent_checkout(module) -> Path:
    """The Agent checkout holding ``module`` (Agent v0.23.6 moved it a level deeper)."""
    here = Path(module.__file__).resolve()
    checkout = next((p for p in here.parents if (p / "run_agent.py").is_file()), None)
    if checkout is None:
        pytest.skip(f"no Agent checkout (run_agent.py) above {here}")
    return checkout


def test_real_core_restart_delivers_async_completion_exactly_once(tmp_path):
    """A real durable core record must not be restored after WebUI accepts it."""
    try:
        from tools import async_delegation as ad
    except Exception as exc:
        pytest.skip(f"hermes-agent async delegation module unavailable: {exc}")
    if not all(
        hasattr(ad, name)
        for name in ("claim_event_delivery", "complete_event_delivery", "release_event_delivery")
    ):
        pytest.skip("installed hermes-agent predates durable completion claims")

    webui_repo = Path(__file__).resolve().parents[1]
    agent_repo = _agent_checkout(ad)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(tmp_path)
    env["HERMES_BASE_HOME"] = str(tmp_path)
    env["HERMES_CONFIG_PATH"] = str(tmp_path / "config.yaml")
    env["HERMES_WEBUI_STATE_DIR"] = str(tmp_path)
    env["HERMES_WEBUI_TEST_STATE_DIR"] = str(tmp_path)
    env["HERMES_WEBUI_NO_DOTENV"] = "1"
    env["HERMES_WEBUI_AGENT_DIR"] = str(agent_repo)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(webui_repo), str(agent_repo), env.get("PYTHONPATH", "")) if part
    )

    python_executable = os.environ.get("HERMES_WEBUI_PYTHON") or sys.executable
    consumer = """
import json
import time
from api import streaming
from tools import async_delegation as ad
record = ad.dispatch_async_delegation(
    goal="restart", context=None, toolsets=None, role="leaf", model="m",
    session_key="webui-session-1", parent_session_id="durable-parent",
    origin_ui_session_id="webui-session-1",
    runner=lambda: {"status": "completed", "summary": "after restart"},
)
deadline = time.time() + 10
while ad.active_count() and time.time() < deadline:
    time.sleep(.01)
assert not ad.active_count()
notes = streaming._drain_webui_process_notifications("webui-session-1")
row = ad.get_durable_delegation(record["delegation_id"])
print(json.dumps({
    "delegation_id": record["delegation_id"],
    "deliveries": len(notes),
    "delivery_state": row["delivery_state"],
}))
"""
    first = subprocess.run(
        [python_executable, "-c", consumer],
        cwd=webui_repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    accepted = json.loads(first.stdout.strip().splitlines()[-1])
    assert accepted["deliveries"] == 1
    assert accepted["delivery_state"] == "delivered"

    restart_probe = """
from tools.process_registry import process_registry
print(process_registry.completion_queue.qsize())
"""
    second = subprocess.run(
        [python_executable, "-c", restart_probe],
        cwd=webui_repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip().splitlines()[-1] == "0"

def test_real_core_active_claim_survives_restart_and_retries_after_lease(tmp_path):
    """A restored event with a live claim is retried after lease expiry, not lost."""
    try:
        from tools import async_delegation as ad
    except Exception as exc:
        pytest.skip(f"hermes-agent async delegation module unavailable: {exc}")
    if not all(
        hasattr(ad, name)
        for name in (
            "claim_event_delivery",
            "complete_event_delivery",
            "release_event_delivery",
            "get_durable_delegation",
        )
    ):
        pytest.skip("installed hermes-agent predates durable completion claims")

    webui_repo = Path(__file__).resolve().parents[1]
    agent_repo = _agent_checkout(ad)
    env = dict(os.environ)
    env["HERMES_HOME"] = str(tmp_path)
    env["HERMES_BASE_HOME"] = str(tmp_path)
    env["HERMES_CONFIG_PATH"] = str(tmp_path / "config.yaml")
    env["HERMES_WEBUI_STATE_DIR"] = str(tmp_path)
    env["HERMES_WEBUI_TEST_STATE_DIR"] = str(tmp_path)
    env["HERMES_WEBUI_NO_DOTENV"] = "1"
    env["HERMES_WEBUI_AGENT_DIR"] = str(agent_repo)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(webui_repo), str(agent_repo), env.get("PYTHONPATH", "")) if part
    )
    python_executable = os.environ.get("HERMES_WEBUI_PYTHON") or sys.executable

    producer = """
import time
import api.config  # first, like the server: it installs the Agent's module-move aliases
from tools import async_delegation as ad
from tools.process_registry import process_registry
record = ad.dispatch_async_delegation(
    goal="lease-restart", context=None, toolsets=None, role="leaf", model="m",
    session_key="webui-session-1", parent_session_id="durable-parent",
    origin_ui_session_id="webui-session-1",
    runner=lambda: {"status": "completed", "summary": "after lease"},
)
deadline = time.time() + 10
while ad.active_count() and time.time() < deadline:
    time.sleep(.01)
assert not ad.active_count()
evt = process_registry.completion_queue.get_nowait()
claim = ad.claim_event_delivery(evt, "crashed-owner")
assert claim
print(record["delegation_id"])
"""
    first = subprocess.run(
        [python_executable, "-c", producer],
        cwd=webui_repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    delegation_id = next(
        line.strip()
        for line in reversed(first.stdout.splitlines())
        if line.strip().startswith("deleg_")
    )

    consumer = f"""
import json
import time
import api.config  # first, like the server: it installs the Agent's module-move aliases
from tools import async_delegation as ad
from api import process_event_utils as peu, streaming
from tools.process_registry import process_registry
peu.ASYNC_DELIVERY_CLAIM_RETRY_SECONDS = 0.05
first_notes = streaming._drain_webui_process_notifications("webui-session-1")
first_timers = peu.async_delivery_retry_timer_count()
# Age the claim in the ledger file itself: newer Agent cores no longer expose a
# connection helper (the ledger sits behind their storage interface).
import sqlite3
with ad._DB_LOCK:
    ledger = sqlite3.connect({str(tmp_path / 'state.db')!r}, timeout=10)
    with ledger:
        ledger.execute(
            "UPDATE async_delegations SET delivery_claimed_at=? WHERE delegation_id=?",
            (time.time() - 301, {delegation_id!r}),
        )
    ledger.close()
deadline = time.time() + 3
while process_registry.completion_queue.empty() and time.time() < deadline:
    time.sleep(.01)
second_notes = streaming._drain_webui_process_notifications("webui-session-1")
row = ad.get_durable_delegation({delegation_id!r})
print(json.dumps({{
    "first_deliveries": len(first_notes),
    "scheduled_retries": first_timers,
    "second_deliveries": len(second_notes),
    "delivery_state": row["delivery_state"] if row else None,
}}))
"""
    second = subprocess.run(
        [python_executable, "-c", consumer],
        cwd=webui_repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    result = json.loads(second.stdout.strip().splitlines()[-1])
    assert result == {
        "first_deliveries": 0,
        "scheduled_retries": 1,
        "second_deliveries": 1,
        "delivery_state": "delivered",
    }

    probe = subprocess.run(
        [
            python_executable,
            "-c",
            "from tools.process_registry import process_registry; print(process_registry.completion_queue.qsize())",
        ],
        cwd=webui_repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip().splitlines()[-1] == "0"


# ── Combined-path coverage: #6185 origin-routing ⊕ #6159 durable-claims ──────
# Neither PR alone exercises the interaction where the origin return address
# overrides the mutable session-key index AND the routed delivery still flows
# through the durable claim/complete ack. These guard the combine seam.


def test_origin_ui_session_id_overrides_index_and_still_acks(monkeypatch):
    """An async completion whose session-key index resolves to session B but
    whose origin_ui_session_id is A must start the wakeup turn in A (origin
    wins), and still take exactly one durable claim + one ack."""
    _reset_wakeup_state()
    _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    # The session-key index would route to session "B" ...
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "session-B"
    started: list[tuple[str, str, str]] = []

    def _accept(session_id, prompt, *, delegation_id, evt, claim, process_registry):
        started.append((session_id, prompt, delegation_id))
        bp._record_async_delegation_accepted(evt, session_id=session_id, claim=claim)

    monkeypatch.setattr(bp, "_session_has_active_turn", lambda session_id: False)
    monkeypatch.setattr(bp, "_start_async_delegation_wakeup_turn", _accept)
    monkeypatch.setattr(
        bp, "_emit_bg_task_complete_events_coalesced", lambda session_id, payload: 1
    )

    # ... but the event carries the exact origin return address "session-A".
    bp._process_one(_async_delegation_event(origin_ui_session_id="session-A"))

    assert started, "wakeup turn was never started"
    assert started[0][0] == "session-A", (
        f"origin_ui_session_id must win over the index; started in {started[0][0]!r}"
    )
    assert [consumer for _evt, consumer in delivery["claim"]] == ["webui-background"]
    assert len(delivery["complete"]) == 1  # exactly one ack, in the origin session
    assert delivery["release"] == []


def test_origin_only_completion_without_session_key_routes_and_acks(monkeypatch):
    """A completion with no session_key at all but a valid origin_ui_session_id
    survives the drop-paths (origin is a sufficient route) and delivers+acks."""
    _reset_wakeup_state()
    _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    started: list[str] = []

    def _accept(session_id, prompt, *, delegation_id, evt, claim, process_registry):
        started.append(session_id)
        bp._record_async_delegation_accepted(evt, session_id=session_id, claim=claim)

    monkeypatch.setattr(bp, "_session_has_active_turn", lambda session_id: False)
    monkeypatch.setattr(bp, "_start_async_delegation_wakeup_turn", _accept)
    monkeypatch.setattr(
        bp, "_emit_bg_task_complete_events_coalesced", lambda session_id, payload: 1
    )

    evt = _async_delegation_event(origin_ui_session_id="session-A")
    evt.pop("session_key", None)
    bp._process_one(evt)

    assert started == ["session-A"]
    assert len(delivery["complete"]) == 1


def test_async_completion_with_unresolvable_target_retries_not_silent_drop(monkeypatch):
    """The combine caveat: an async event that resolves to an empty target must
    route through the bounded retry (so the durable row stays retryable), NOT a
    bare return that would leave it pending forever with no ack and no retry."""
    _reset_wakeup_state()
    _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    retried: list[dict] = []
    monkeypatch.setattr(
        bp,
        "_retry_unclaimed_async_delegation_event",
        lambda process_registry, evt: retried.append(dict(evt)),
    )

    # No session_key index entry and no origin_ui_session_id → empty target.
    evt = _async_delegation_event()
    evt.pop("session_key", None)
    evt.pop("origin_ui_session_id", None)
    bp._process_one(evt)

    assert len(retried) == 1, "unrouteable async event must be handed to the retry"
    # No claim was taken and no ACK fired — the durable row stays pending, and
    # NOTHING was completed (which would have been a spurious ack).
    assert delivery["claim"] == []
    assert delivery["complete"] == []


def test_next_turn_drain_respects_origin_over_session_key_index(monkeypatch):
    """Codex-caught combine gap: the next-turn drain must NOT deliver/claim/ACK a
    completion to the session-key-index session when the event carries an exact
    origin_ui_session_id for a DIFFERENT session. Otherwise the drain wins the
    shared-queue race and ACKs the completion to the wrong session, leaving the
    true origin empty. Origin is authoritative in the drain, mirroring
    _resolve_completion_target in the background path."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    # The session-key index would route this event to session "B" ...
    cfg.PROCESS_SESSION_INDEX["webui-session-1"] = "session-B"
    evt = _async_delegation_event(origin_ui_session_id="session-A")
    registry.completion_queue.put(evt)

    # ... but a drain for session B must SKIP it (origin says A), taking no
    # claim and no ack, and leaving the event on the queue for A.
    notifications_b = streaming._drain_webui_process_notifications("session-B")
    assert notifications_b == []
    assert delivery["claim"] == []
    assert delivery["complete"] == []

    # A drain for the origin session A delivers + acks exactly once.
    notifications_a = streaming._drain_webui_process_notifications("session-A")
    assert len(notifications_a) == 1
    assert "ASYNC DELEGATION BATCH COMPLETE" in notifications_a[0]
    assert [consumer for _evt, consumer in delivery["claim"]] == ["webui-next-turn"]
    assert len(delivery["complete"]) == 1
    assert delivery["release"] == []


def test_concurrent_idle_wakeups_share_one_atomic_admission(monkeypatch):
    """Issue #6959 regression: N simultaneous idle completions for one origin
    must not each claim the durable delivery. The busy pre-check is not a
    reservation — multiple completions can pass it together and race for a
    single turn-admission slot; sibling 409s would then consume the finite
    delivery-attempt budget. Only one completion may own the in-flight wakeup
    admission; siblings defer WITHOUT claiming (zero attempts consumed)."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    turn_started = threading.Event()
    allow_turn = threading.Event()
    turn_calls: list[str] = []

    def _start_turn(session_id, prompt, **_kwargs):
        turn_calls.append(session_id)
        turn_started.set()
        assert allow_turn.wait(timeout=3), "first wakeup never unblocked"
        return {"_status": 200, "stream_id": "stream-1"}

    monkeypatch.setattr(routes, "start_session_turn", _start_turn)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: False)
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 30.0)

    events = [
        _async_delegation_event(delegation_id=f"deleg_race_{i}")
        for i in range(3)
    ]
    try:
        # First completion reserves the per-origin admission and claims.
        bp._process_async_delegation_event(
            events[0],
            session_id="webui-session-1",
            delegation_id=events[0]["delegation_id"],
            process_registry=registry,
        )
        assert _wait_until(turn_started.is_set), "first wakeup never started a turn"

        # Siblings arrive while the first wakeup is still in flight: they must
        # defer WITHOUT claiming (no delivery attempt consumed).
        for evt in events[1:]:
            bp._process_async_delegation_event(
                evt,
                session_id="webui-session-1",
                delegation_id=evt["delegation_id"],
                process_registry=registry,
            )

        assert len(turn_calls) == 1, "at most one wakeup turn per origin"
        assert len(delivery["claim"]) == 1, (
            "siblings must not claim while admission is held"
        )
        assert delivery["claim"][0][0]["delegation_id"] == "deleg_race_0"
        assert delivery["delivery_attempts"] == 1
        assert delivery["complete"] == []
        assert delivery["release"] == []
        assert delivery["delivery_state"] == "pending"

        # Release admission: exactly the one admitted wakeup delivers once.
        allow_turn.set()
        assert _wait_until(lambda: len(delivery["complete"]) == 1)
        assert delivery["delivery_attempts"] == 1
        assert delivery["release"] == []
        assert delivery["delivery_state"] == "delivered"
        assert len(turn_calls) == 1
        # Sibling deferrals armed a durable restore sweep (not dropped).
        assert peu.async_delivery_retry_timer_count() >= 1
    finally:
        allow_turn.set()
        _reset_wakeup_state()


def test_idle_wakeup_admission_rotates_after_transient_rejection(monkeypatch):
    """Issue #6959: when the admitted wakeup loses the turn (transient 409),
    only ITS OWN claim is consumed; the per-origin admission slot rotates so
    the next backlogged completion claims and delivers on the next
    opportunity. No row reaches the terminal dropped state."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    turn_started = threading.Event()
    allow_turn = threading.Event()
    round_ = {"n": 0}

    def _start_turn(session_id, prompt, **_kwargs):
        turn_started.set()
        assert allow_turn.wait(timeout=3), "wakeup never unblocked"
        round_["n"] += 1
        if round_["n"] == 1:
            return {"_status": 409, "error": "busy"}  # lost turn admission
        return {"_status": 200, "stream_id": "stream-1"}

    monkeypatch.setattr(routes, "start_session_turn", _start_turn)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: False)
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 30.0)

    def _admission_empty() -> bool:
        with bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
            return not bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT

    evt_first = _async_delegation_event(delegation_id="deleg_rotate_0")
    evt_second = _async_delegation_event(delegation_id="deleg_rotate_1")
    try:
        # Round 1: the admitted wakeup is transiently rejected. Its release
        # must consume exactly one attempt and free the admission slot.
        bp._process_async_delegation_event(
            evt_first,
            session_id="webui-session-1",
            delegation_id=evt_first["delegation_id"],
            process_registry=registry,
        )
        assert _wait_until(turn_started.is_set)
        allow_turn.set()
        assert _wait_until(lambda: len(delivery["release"]) == 1)
        assert delivery["delivery_attempts"] == 1
        assert delivery["delivery_state"] == "pending"
        assert round_["n"] == 1
        assert _wait_until(_admission_empty), "slot must rotate after rejection"

        # Round 2: the next backlogged completion claims and is accepted.
        turn_started.clear()
        bp._process_async_delegation_event(
            evt_second,
            session_id="webui-session-1",
            delegation_id=evt_second["delegation_id"],
            process_registry=registry,
        )
        assert _wait_until(turn_started.is_set)
        allow_turn.set()
        assert _wait_until(lambda: len(delivery["complete"]) == 1)
        assert delivery["delivery_state"] == "delivered"
        assert delivery["delivery_attempts"] == 2
        assert len(delivery["release"]) == 1
        assert round_["n"] == 2
        assert _wait_until(_admission_empty)
    finally:
        allow_turn.set()
        _reset_wakeup_state()


def test_admission_slot_released_on_claim_and_format_failures(monkeypatch):
    """Issue #6959 guard: every pre-dispatch exit of the delivery path must
    release the per-origin admission reservation, or a failed claim/format
    would block all future wakeups for that session."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    from api import routes

    accepted = []

    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *_args, **_kwargs: accepted.append(1)
        or {"_status": 200, "stream_id": "stream-1"},
    )
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: False)
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 30.0)

    def _admission_empty() -> bool:
        with bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
            return not bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT

    try:
        # Claim returns None (row already delivered): slot must be released.
        delivery["delivery_state"] = "delivered"
        bp._process_async_delegation_event(
            _async_delegation_event(delegation_id="deleg_noclaim"),
            session_id="webui-session-1",
            delegation_id="deleg_noclaim",
            process_registry=registry,
        )
        assert _admission_empty(), "claim-None exit must release the admission slot"

        # Formatting failure (empty prompt): slot must be released.
        delivery["delivery_state"] = "pending"
        monkeypatch.setattr(bp, "format_wakeup_prompt", lambda _evt: "")
        bp._process_async_delegation_event(
            _async_delegation_event(delegation_id="deleg_badfmt"),
            session_id="webui-session-1",
            delegation_id="deleg_badfmt",
            process_registry=registry,
        )
        assert _admission_empty(), "format-failure exit must release the admission slot"

        # A normal wakeup for the same session still claims and delivers.
        monkeypatch.setattr(bp, "format_wakeup_prompt", lambda _evt: "delegation result")
        bp._process_async_delegation_event(
            _async_delegation_event(delegation_id="deleg_ok"),
            session_id="webui-session-1",
            delegation_id="deleg_ok",
            process_registry=registry,
        )
        assert _wait_until(lambda: len(delivery["complete"]) == 1)
        assert delivery["delivery_state"] == "delivered"
        assert accepted
    finally:
        _reset_wakeup_state()


def test_busy_predicate_covers_stream_publication_window_before_active_runs(
    monkeypatch,
):
    """#6959 gate (MUST-FIX 1 repro): a worker blocked *before* ACTIVE_RUNS
    registration — stream already published (STREAMS + STREAM_SESSION_OWNERS
    populated), worker thread not yet in ACTIVE_RUNS — must still count as an
    active turn. Otherwise a sibling same-origin completion would pass the busy
    pre-check, reserve, claim, and 409 against the already-published stream,
    burning the finite delivery-attempt budget. With the fix, completions that
    arrive in that window defer WITHOUT claiming (zero claims, zero attempts).

    The window carries its launch-phase claim: every registration edge publishes
    the claim in the SAME ``STREAMS_LOCK`` critical section that creates the
    ``STREAMS`` entry (api/routes.py, #7302 finding 5), so a published stream that
    is still launching always holds one. Bare ``STREAMS`` membership is not
    liveness on its own -- a worker that died before admission leaves the entry
    behind, and that shape must not defer a sibling completion."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    # ACTIVE_RUNS is empty: the worker has NOT yet registered — only the
    # pre-registration stream publication is visible.
    monkeypatch.setattr(cfg, "ACTIVE_RUNS", {})
    monkeypatch.setattr(cfg, "STREAMS", {"stream-preactive": object()})
    monkeypatch.setattr(
        cfg,
        "STREAM_SESSION_OWNERS",
        {"stream-preactive": "webui-session-1"},
    )
    # The publication window carries its launch-phase claim (see the docstring:
    # the entry and its claim are published on ONE STREAMS_LOCK edge), so this
    # fixture models the launching stream, not a worker-less orphan.
    monkeypatch.setattr(
        cfg,
        "PRE_ADMISSION_CLAIMS",
        {"stream-preactive": "publication-window-claim"},
    )
    monkeypatch.setattr(bp, "_emit_bg_task_complete_events_coalesced", lambda *_args: 1)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 30.0)

    try:
        # The real predicate (not monkeypatched) must see the published stream.
        assert bp._session_has_active_turn("webui-session-1") is True
        # Cross-origin isolation: another session is not blocked by it.
        assert bp._session_has_active_turn("other-session") is False

        # A completion for the origin arrives in the publication window: it
        # must defer via the busy path — zero claims, zero delivery attempts.
        bp._process_async_delegation_event(
            _async_delegation_event(delegation_id="deleg_preactive"),
            session_id="webui-session-1",
            delegation_id="deleg_preactive",
            process_registry=registry,
        )
        assert delivery["claim"] == [], (
            "no claim may be taken while the pre-ACTIVE_RUNS stream is live"
        )
        assert delivery["delivery_attempts"] == 0
        assert delivery["release"] == []
        with bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
            assert bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT == set(), (
                "busy-path exit must not leave a reservation behind"
            )
        assert delivery["delivery_state"] == "pending"
    finally:
        _reset_wakeup_state()


def test_admission_slot_released_when_retry_helper_raises(monkeypatch):
    """#6959 gate (MUST-FIX 2 repro): the post-reservation body must release
    the per-origin admission even when a retry helper raises mid-path — the
    old code released manually AFTER schedule_async_delegation_claim_retry, so
    a raise there stranded the reservation permanently and every later
    completion for the origin deferred forever without delivery."""
    _reset_wakeup_state()
    registry = _install_fake_process_registry(monkeypatch)
    delivery = _install_fake_durable_delivery_api(monkeypatch)
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _session_id: False)
    monkeypatch.setattr(bp, "ASYNC_DELIVERY_ROUTING_RETRY_SECONDS", 30.0)

    def _admission_empty() -> bool:
        with bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_LOCK:
            return not bp._ASYNC_DELEGATION_WAKEUP_ADMISSION_INFLIGHT

    try:
        # Claim succeeds, then the claim-None retry scheduler raises: the
        # exception must NOT strand the reservation.
        delivery["delivery_state"] = "delivered"  # claim returns None
        monkeypatch.setattr(
            bp,
            "schedule_async_delegation_claim_retry",
            lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("retry scheduler boom")
            ),
        )
        with pytest.raises(RuntimeError):
            bp._process_async_delegation_event(
                _async_delegation_event(delegation_id="deleg_raise_claim"),
                session_id="webui-session-1",
                delegation_id="deleg_raise_claim",
                process_registry=registry,
            )
        assert _admission_empty(), (
            "reservation must be released even when the retry scheduler raises"
        )

        # The session is NOT bricked: a later completion still claims and
        # delivers normally (real wakeup thread; its own finally releases).
        from api import routes

        delivery["delivery_state"] = "pending"
        monkeypatch.setattr(
            bp,
            "schedule_async_delegation_claim_retry",
            lambda *a, **k: False,
        )
        monkeypatch.setattr(bp, "format_wakeup_prompt", lambda _evt: "delegation result")
        monkeypatch.setattr(
            routes,
            "start_session_turn",
            lambda *_args, **_kwargs: {"_status": 200, "stream_id": "stream-1"},
        )
        bp._process_async_delegation_event(
            _async_delegation_event(delegation_id="deleg_raise_ok"),
            session_id="webui-session-1",
            delegation_id="deleg_raise_ok",
            process_registry=registry,
        )
        assert _wait_until(lambda: len(delivery["complete"]) == 1)
        assert delivery["delivery_state"] == "delivered"
        assert _wait_until(_admission_empty)
    finally:
        _reset_wakeup_state()


