"""Regression tests: the display.background_process_notifications=off gate.

Pins the review repairs on the WebUI off-gate:
  1. the setting resolves for the profile that OWNS the completed job's
     session — the owning profile's own config file decides, the ambient
     config never wins for an owned session (2026-12-05 review),
  2. a named profile's ``${VAR}`` binding resolves under THAT profile's
     ``.env`` (api.profiles.load_profile_config / profile_env_binding). The
     completion-drain thread never carries a named profile's env, so the
     ambient resolver's view — an unresolved literal, or worse a conflicting
     process value — is not the profile's answer (2026-12-08 review). These
     cases are file-backed on purpose: resolver stubs cannot catch them,
  3. an ``off`` drop never loses the SSE completion card: the next-turn
     (A) drain emits the display half before consuming, and the card is
     emitted at most once per (session, process_id) across the A/B pair.
"""
from __future__ import annotations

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
# 1 + 2: the gate reads the OWNING profile's own file, and a named
# profile's ${VAR} references resolve under that profile's .env binding.
#
# File-backed on purpose (tmp root home + real named-profile layout, the
# repo's isolation pattern). The .env-binding repair was missed exactly
# because the previous tests stubbed the config reader — a stub returns
# whatever shape the test wrote, so it can never show a ${VAR} resolving to
# the wrong owner. Only the session -> profile lookup stays stubbed; every
# config byte comes from disk through the real readers.
# --------------------------------------------------------------------------

@pytest.fixture
def owned_profile(tmp_path, monkeypatch):
    """A real root home with one real named profile under it."""
    root = tmp_path / ".hermes"
    root.mkdir()
    home = root / "profiles" / "worker9"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.delenv("HERMES_CONFIG_PATH", raising=False)
    return home


def _write_profile_config(home, config_text: str, env_text: str | None = None):
    (home / "config.yaml").write_text(config_text, encoding="utf-8")
    if env_text is not None:
        (home / ".env").write_text(env_text, encoding="utf-8")


def _stub_session_owner(monkeypatch, home):
    """Stub ONLY the session -> profile lookup the gate routes through."""
    from api import models as models_mod
    from api import profiles as profiles_mod

    def fake_get_session(sid, metadata_only=False, **kw):
        return types.SimpleNamespace(profile="worker9")

    monkeypatch.setattr(models_mod, "get_session", fake_get_session)
    monkeypatch.setattr(
        profiles_mod, "get_hermes_home_for_profile", lambda name: home
    )


def test_gate_reads_the_owning_profiles_own_file(monkeypatch, bp, owned_profile):
    """The root home sets nothing; the OWNING profile opted out => off."""
    _write_profile_config(
        owned_profile, "display:\n  background_process_notifications: off\n"
    )
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is True


def test_literal_false_in_the_owning_profile_file_counts(monkeypatch, bp, owned_profile):
    _write_profile_config(
        owned_profile, "display:\n  background_process_notifications: false\n"
    )
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is True


def test_non_off_values_in_the_owning_profile_file_stay_on(monkeypatch, bp, owned_profile):
    _write_profile_config(
        owned_profile, "display:\n  background_process_notifications: concise\n"
    )
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is False


def test_profile_dotenv_only_variable_beats_conflicting_process_value(
    monkeypatch, bp, owned_profile
):
    """#9540 review: ${VAR} resolves under the OWNING profile's .env, never
    this thread's environment — the drain thread has no named-profile env."""
    _write_profile_config(
        owned_profile,
        "display:\n  background_process_notifications: ${BG_NOTIFICATIONS}\n",
        env_text="BG_NOTIFICATIONS=off\n",
    )
    monkeypatch.setenv("BG_NOTIFICATIONS", "on")  # conflicting process value
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is True


def test_profile_dotenv_on_beats_conflicting_process_off(
    monkeypatch, bp, owned_profile
):
    """Reverse control: the owning profile keeps the final say both ways."""
    _write_profile_config(
        owned_profile,
        "display:\n  background_process_notifications: ${BG_NOTIFICATIONS}\n",
        env_text="BG_NOTIFICATIONS=on\n",
    )
    monkeypatch.setenv("BG_NOTIFICATIONS", "off")
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is False


def test_named_profile_never_borrows_the_process_env(monkeypatch, bp, owned_profile):
    """profile_env_binding gives a named profile its own .env only (#3961).
    With the variable defined ONLY in the process environment the reference
    stays an unresolved literal and must read as "not off"."""
    _write_profile_config(
        owned_profile,
        "display:\n  background_process_notifications: ${BG_NOTIFICATIONS}\n",
    )
    monkeypatch.setenv("BG_NOTIFICATIONS", "off")
    _stub_session_owner(monkeypatch, owned_profile)

    assert bp._background_notifications_off("sess-1") is False


# --------------------------------------------------------------------------
# ambient path: with no owning profile the gate reads the ambient /
# in-memory resolved config AS-IS — its ${VAR} references were already
# resolved for the process, and re-expanding under another binding would
# move that other owner's value into this one.
# --------------------------------------------------------------------------

def _install_reader_stub(monkeypatch, *, resolved_cfg, captured):
    from api import config as cfg_mod

    def fake_get_config_for_profile_home(profile_home, *, isolate_config_override=False):
        captured["profile_home"] = profile_home
        captured["isolate_config_override"] = isolate_config_override
        return resolved_cfg

    monkeypatch.setattr(
        cfg_mod, "get_config_for_profile_home", fake_get_config_for_profile_home
    )


def test_gate_without_session_stays_ambient(monkeypatch, bp):
    captured: dict = {}
    _install_reader_stub(
        monkeypatch,
        resolved_cfg={"display": {"background_process_notifications": "off"}},
        captured=captured,
    )

    assert bp._background_notifications_off() is True, (
        "an ambient opt-out still works through the ambient reader"
    )
    assert captured["profile_home"] is None, (
        "no session => ambient/process profile via the same reader"
    )
    assert captured["isolate_config_override"] is True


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


def test_missing_session_row_stays_ambient(monkeypatch, bp):
    """No row at all (``get_session`` -> ``None``) is an unknown owner: the
    ambient profile decides. A row that exists with an empty ``profile`` is a
    root-owned row instead (tests/test_issue9540_root_session_notifications.py)."""
    from api import models as models_mod
    from api import profiles as profiles_mod

    captured: dict = {}
    _install_reader_stub(
        monkeypatch,
        resolved_cfg={"display": {"background_process_notifications": "off"}},
        captured=captured,
    )
    monkeypatch.setattr(models_mod, "get_session", lambda sid, metadata_only=False, **kw: None)
    monkeypatch.setattr(
        profiles_mod,
        "get_hermes_home_for_profile",
        lambda name: pytest.fail("an unknown session must not pick a profile home"),
    )

    assert bp._background_notifications_off("sess-missing") is True
    assert captured["profile_home"] is None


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


def test_a_drain_off_cards_a_completion_without_a_type(monkeypatch, bp):
    """An older producer's completion carries no ``type``; it is still a
    completion (background_process.format_wakeup_prompt defaults it), so
    the off branch owes it the card."""
    from api import streaming

    _reset_cfg_state()
    evt = _make_event("p1t", "sess-1t", completed_at=time.time())
    evt.pop("type")
    fake = FakeProcessRegistry()
    fake.register("p1t", "sess-1t")
    fake.completion_queue.put(evt)
    install_fake_registry(monkeypatch, fake)
    bp.register_process_session("sess-1t", "websess-1t")

    cards: list = []
    monkeypatch.setattr(bp, "_background_notifications_off", lambda session_id=None: True)
    monkeypatch.setattr(
        bp, "emit_completion_card_for_dropped_wakeup",
        lambda session_id, event: cards.append((session_id, event)),
    )

    out = streaming._drain_webui_process_notifications("websess-1t")

    assert not out
    assert "p1t" in fake._completion_consumed
    assert cards == [("websess-1t", evt)]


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
