"""Regression tests: the display.background_process_notifications=off gate.

Pins the three review repairs on the WebUI off-gate (2026-12-05):
  1. the setting resolves for the profile that OWNS the completed job's
     session, not the process-launch profile (api.config.
     get_config_for_profile_home with the session's profile home),
  2. the read goes through that resolved-config reader, so a value produced
     by ``${VAR}`` expansion / HERMES_CONFIG_PATH resolution is what the gate
     sees — not raw disk YAML,
  3. an ``off`` drop never loses the SSE completion card: the next-turn
     (A) drain emits the display half before consuming, and the card is
     emitted at most once per (session, process_id) across the A/B pair.
"""
from __future__ import annotations

import queue
import time
import types
from pathlib import Path

import pytest

from tests._wakeup_helpers import FakeProcessRegistry, install_fake_registry


def _reset_cfg_state():
    from api import config as _cfg

    with _cfg.PROCESS_SESSION_INDEX_LOCK:
        _cfg.PROCESS_SESSION_INDEX.clear()
    _cfg.PENDING_BG_TASK_COMPLETIONS.clear()
    _cfg.BG_TASK_COMPLETE_EVENTS_SEEN.clear()
    with _cfg.STREAMS_LOCK:
        _cfg.STREAMS.clear()


def _make_event(process_id: str, session_key: str, *, completed_at: float | None = None):
    return {
        "type": "completion",
        "session_id": process_id,
        "session_key": session_key,
        "command": f"cmd-{process_id}",
        "exit_code": 0,
        "output": f"out-{process_id}",
        **({"completed_at": completed_at} if completed_at is not None else {}),
    }


@pytest.fixture
def bp():
    import api.background_process as background_process

    return background_process


# --------------------------------------------------------------------------
# 1 + 2: the gate resolves the session's owning profile through the
# resolved-config reader
# --------------------------------------------------------------------------

def _install_gate_stubs(monkeypatch, *, resolved_cfg, captured):
    """Stub the resolver + session lookup the gate must route through."""
    from api import config as cfg_mod
    from api import models as models_mod
    from api import profiles as profiles_mod

    def fake_get_config_for_profile_home(profile_home, *, isolate_config_override=False):
        captured["profile_home"] = profile_home
        captured["isolate_config_override"] = isolate_config_override
        return resolved_cfg

    def fake_get_session(sid, metadata_only=False, **kw):
        captured["session_id"] = sid
        return types.SimpleNamespace(profile="worker9")

    def fake_home_for_profile(name):
        captured["profile"] = name
        return Path("/homes/worker9/.hermes")

    monkeypatch.setattr(cfg_mod, "get_config_for_profile_home", fake_get_config_for_profile_home)
    monkeypatch.setattr(models_mod, "get_session", fake_get_session)
    monkeypatch.setattr(profiles_mod, "get_hermes_home_for_profile", fake_home_for_profile)


def test_gate_resolves_the_sessions_owning_profile(monkeypatch, bp):
    captured: dict = {}
    _install_gate_stubs(monkeypatch, resolved_cfg={}, captured=captured)

    assert bp._background_notifications_off("sess-1") is False
    assert captured["session_id"] == "sess-1"
    assert captured["profile"] == "worker9", (
        "the gate must read the OWNING profile, not the process-launch profile"
    )
    assert captured["profile_home"] == Path("/homes/worker9/.hermes")
    assert captured["isolate_config_override"] is True


def test_gate_reads_resolved_values_not_raw_yaml(monkeypatch, bp):
    """The resolver returns the expanded value; off via that path counts."""
    captured: dict = {}
    _install_gate_stubs(
        monkeypatch,
        resolved_cfg={"display": {"background_process_notifications": "off"}},
        captured=captured,
    )
    assert bp._background_notifications_off("sess-1") is True

    _install_gate_stubs(
        monkeypatch,
        resolved_cfg={"display": {"background_process_notifications": False}},
        captured=captured,
    )
    assert bp._background_notifications_off("sess-1") is True

    _install_gate_stubs(
        monkeypatch,
        resolved_cfg={"display": {"background_process_notifications": "concise"}},
        captured=captured,
    )
    assert bp._background_notifications_off("sess-1") is False


def test_gate_without_session_stays_ambient(monkeypatch, bp):
    captured: dict = {}
    _install_gate_stubs(monkeypatch, resolved_cfg={}, captured=captured)

    assert bp._background_notifications_off() is False
    assert "profile_home" in captured and captured["profile_home"] is None, (
        "no session => ambient/process profile via the same reader"
    )


def test_gate_is_fail_open(monkeypatch, bp):
    from api import config as cfg_mod

    def boom(*a, **k):
        raise RuntimeError("resolver down")

    monkeypatch.setattr(cfg_mod, "get_config_for_profile_home", boom)
    assert bp._background_notifications_off("sess-x") is False

    # A session whose row is broken must degrade to ambient, not raise.
    from api import models as models_mod

    def broken_get_session(sid, metadata_only=False, **kw):
        raise KeyError(sid)

    def passthrough_home_for_profile(name):
        return Path("/never/reached")

    from api import profiles as profiles_mod

    def fake_config_for_home(profile_home, *, isolate_config_override=False):
        return {} if profile_home is None else {"display": {"background_process_notifications": "off"}}

    monkeypatch.setattr(models_mod, "get_session", broken_get_session)
    monkeypatch.setattr(profiles_mod, "get_hermes_home_for_profile", passthrough_home_for_profile)
    monkeypatch.setattr(cfg_mod, "get_config_for_profile_home", fake_config_for_home)
    assert bp._background_notifications_off("sess-broken") is False, (
        "an unresolvable session falls back to the ambient profile"
    )


# --------------------------------------------------------------------------
# 3a: the A (next-turn) drain: off = emit the card, consume, do NOT wake
# --------------------------------------------------------------------------

def test_a_drain_off_emits_card_consumes_and_stays_silent(monkeypatch, bp):
    from api import streaming

    _reset_cfg_state()
    evt = _make_event("p1", "sess-1", completed_at=time.time())
    fake = FakeProcessRegistry()
    fake.register("p1", "sess-1")
    fake.completion_queue.put(evt)
    install_fake_registry(monkeypatch, fake)
    bp.register_process_session("sess-1", "websess-1")

    gate_calls: list = []

    def fake_gate(session_id=None):
        gate_calls.append(session_id)
        return True

    cards: list = []

    def fake_card(session_id, event):
        cards.append((session_id, event))

    monkeypatch.setattr(bp, "_background_notifications_off", fake_gate)
    monkeypatch.setattr(bp, "emit_completion_card_for_dropped_wakeup", fake_card)

    out = streaming._drain_webui_process_notifications("websess-1")

    assert gate_calls == ["websess-1"], (
        "the A-drain must evaluate the gate for the session being drained"
    )
    assert not out, "off must not inject a next-turn notification"
    assert "p1" in fake._completion_consumed, "the dropped completion is consumed"
    assert fake.completion_queue.empty()
    assert cards == [("websess-1", evt)], (
        "the result card is the whole delivery under off — the A-drain took "
        "the event from the shared queue, so it owes the display half"
    )


def test_a_drain_on_delivers_normally(monkeypatch, bp):
    """Control: with the gate off=False the notification path is unchanged."""
    from api import streaming

    _reset_cfg_state()
    evt = _make_event("p2", "sess-2", completed_at=time.time())
    fake = FakeProcessRegistry()
    fake.register("p2", "sess-2")
    fake.completion_queue.put(evt)
    install_fake_registry(monkeypatch, fake)
    bp.register_process_session("sess-2", "websess-2")

    monkeypatch.setattr(bp, "_background_notifications_off", lambda session_id=None: False)
    cards: list = []
    monkeypatch.setattr(
        bp, "emit_completion_card_for_dropped_wakeup",
        lambda session_id, event: cards.append((session_id, event)),
    )

    out = streaming._drain_webui_process_notifications("websess-2")

    assert any("p2" in n for n in out), "on = normal next-turn delivery"
    assert not cards, "the suppressed-card helper is only for the off branch"


# --------------------------------------------------------------------------
# 3b: the B (_process_one) drain: card first, then the off-gate; plus the
# cross-drain card idempotency the shared seen-set must guarantee
# --------------------------------------------------------------------------

def test_b_drain_off_emits_card_marks_consumed_and_never_wakes(monkeypatch, bp):
    from api import config as _cfg

    _reset_cfg_state()
    fake = FakeProcessRegistry()
    fake.register("p3", "pkey-3")
    install_fake_registry(monkeypatch, fake)
    bp.register_process_session("pkey-3", "websess-3")

    gate_calls: list = []

    def fake_gate(session_id=None):
        gate_calls.append(session_id)
        return True

    monkeypatch.setattr(bp, "_background_notifications_off", fake_gate)

    emitted: list = []
    monkeypatch.setattr(
        bp, "_emit_bg_task_complete_events_coalesced",
        lambda session_id, payload: emitted.append((session_id, payload)) or 1,
    )
    monkeypatch.setattr(bp, "_build_payload", lambda evt, session_id: {"session_id": session_id})
    wakeups: list = []
    monkeypatch.setattr(
        bp, "_start_server_side_wakeup_turn",
        lambda *a, **k: wakeups.append(a),
    )

    evt = _make_event("p3", "pkey-3")
    bp._process_one(evt)

    assert gate_calls == ["websess-3"], "B must gate on the resolved owning session"
    assert emitted == [("websess-3", {"session_id": "websess-3"})], (
        "the SSE card precedes the off-gate: off never hides the result"
    )
    assert "p3" in fake._completion_consumed
    assert "websess-3" not in _cfg.PENDING_BG_TASK_COMPLETIONS
    assert not wakeups, "off must not start a server-side wakeup turn"

    # The A-drain consuming the SAME completion afterwards must not re-emit.
    bp.emit_completion_card_for_dropped_wakeup("websess-3", evt)
    assert len(emitted) == 1, "the shared seen-set keeps the card at-most-once"
