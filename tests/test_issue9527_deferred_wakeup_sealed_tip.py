"""Deferred wakeups stranded on a sealed compression ancestor recover on the tip (#9527)."""

from __future__ import annotations

import types

import pytest

from api import background_process as bp
from api import config as cfg
from api import models, profiles


class _FakeCompressionDB:
    """Read-only stand-in for open_compression_reads over a three-generation lineage."""

    def __init__(self, rows: dict[str, dict], tip_by_id: dict[str, str]):
        self._rows = rows
        self._tip = tip_by_id
        self.closed = False

    def get_session(self, session_id: str):
        return self._rows.get(session_id)

    def get_compression_tip(self, session_id: str):
        return self._tip.get(session_id)

    def close(self):
        self.closed = True


@pytest.fixture
def wakeup_env(tmp_path, monkeypatch):
    (tmp_path / "state.db").write_bytes(b"")
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        saved_wakeups = dict(cfg.DEFERRED_PROCESS_WAKEUPS)
        cfg.DEFERRED_PROCESS_WAKEUPS.clear()
    saved_pending = set(cfg.PENDING_BG_TASK_COMPLETIONS)
    cfg.PENDING_BG_TASK_COMPLETIONS.clear()

    started: list[dict] = []
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: False)
    monkeypatch.setattr(bp, "_deferred_entry_already_consumed", lambda _entry: False)
    monkeypatch.setattr(
        bp,
        "_start_server_side_wakeup_turn",
        lambda session_id, prompt, *, process_id="", retry_attempt=0, consumed_claimed_by_dispatch=False: started.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "process_id": process_id,
                "retry_attempt": retry_attempt,
                "consumed_claimed_by_dispatch": consumed_claimed_by_dispatch,
            }
        ),
    )
    monkeypatch.setattr(models, "get_session_profile_readonly", lambda _sid: "default")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", tmp_path)

    try:
        yield types.SimpleNamespace(tmp_path=tmp_path, started=started)
    finally:
        with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
            cfg.DEFERRED_PROCESS_WAKEUPS.clear()
            cfg.DEFERRED_PROCESS_WAKEUPS.update(saved_wakeups)
        cfg.PENDING_BG_TASK_COMPLETIONS.clear()
        cfg.PENDING_BG_TASK_COMPLETIONS.update(saved_pending)


def _install_lineage(monkeypatch, rows, chain):
    for i, sid in enumerate(chain):
        rows[sid].setdefault("source", "webui")
        rows[sid]["parent_session_id"] = chain[i - 1] if i else None
    tip = chain[-1]
    tip_by_id = {sid: tip for sid in chain}
    import api.compression_continuation as cc

    monkeypatch.setattr(
        cc,
        "open_compression_reads",
        lambda _path: _FakeCompressionDB(rows, tip_by_id),
    )


def _three_gen_rows(tip_end_reason=None, tip_ended_at=None):
    return {
        "sealedparent": {"id": "sealedparent", "profile_name": "default", "end_reason": "compression"},
        "childone": {"id": "childone", "profile_name": "default", "end_reason": "compression"},
        "childtwo": {"id": "childtwo", "profile_name": "default", "end_reason": "compression"},
        "childthree": {
            "id": "childthree",
            "profile_name": "default",
            "end_reason": tip_end_reason,
            "ended_at": tip_ended_at,
        },
    }


def test_tip_drain_recovers_survivor_parked_on_newly_sealed_ancestor(wakeup_env, monkeypatch):
    """Order 2 from #9527: survivor parked under childtwo after childtwo->childthree seal."""
    chain = ["sealedparent", "childone", "childtwo", "childthree"]
    _install_lineage(monkeypatch, _three_gen_rows(), chain)

    assert bp.record_deferred_wakeup("childtwo", "proc-2", "survivor wakeup")
    cfg.PENDING_BG_TASK_COMPLETIONS.add("childtwo")

    # Tip has no direct entry, so without bounded ancestor recovery this returns 0.
    assert bp.drain_deferred_wakeups_for_session("childthree") == 1
    assert len(wakeup_env.started) == 1
    assert wakeup_env.started[0]["session_id"] == "childthree"
    assert wakeup_env.started[0]["process_id"] == "proc-2"
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert "childtwo" not in cfg.DEFERRED_PROCESS_WAKEUPS
        assert "childthree" not in cfg.DEFERRED_PROCESS_WAKEUPS
    assert "childtwo" not in cfg.PENDING_BG_TASK_COMPLETIONS

    # Second drain finds nothing (exactly-once delivery).
    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert len(wakeup_env.started) == 1


def test_tip_drain_dedupes_across_ancestors_and_upgrades_provenance(wakeup_env, monkeypatch):
    chain = ["sealedparent", "childone", "childtwo", "childthree"]
    _install_lineage(monkeypatch, _three_gen_rows(), chain)

    bp.record_deferred_wakeup("sealedparent", "proc-1", "first", consumed_claimed_by_dispatch=False)
    bp.record_deferred_wakeup("sealedparent", "proc-2", "second", consumed_claimed_by_dispatch=True)
    bp.record_deferred_wakeup("childtwo", "proc-1", "first", consumed_claimed_by_dispatch=True)
    bp.record_deferred_wakeup("childtwo", "proc-3", "third", consumed_claimed_by_dispatch=False)

    assert bp.drain_deferred_wakeups_for_session("childthree") == 1
    assert len(wakeup_env.started) == 1
    assert wakeup_env.started[0]["session_id"] == "childthree"
    assert wakeup_env.started[0]["process_id"] == "proc-1"
    assert wakeup_env.started[0]["consumed_claimed_by_dispatch"] is True

    # Remaining survivors are parked under the live tip, not the sealed ancestors.
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert "sealedparent" not in cfg.DEFERRED_PROCESS_WAKEUPS
        assert "childtwo" not in cfg.DEFERRED_PROCESS_WAKEUPS
        parked = list(cfg.DEFERRED_PROCESS_WAKEUPS.get("childthree", []))
    assert [(e["process_id"], bool(e.get("consumed_claimed_by_dispatch"))) for e in parked] == [
        ("proc-3", False),
        ("proc-2", True),
    ]


def test_tip_drain_refuses_explicitly_closed_tip(wakeup_env, monkeypatch):
    chain = ["sealedparent", "childone", "childtwo", "childthree"]
    _install_lineage(
        monkeypatch,
        _three_gen_rows(tip_end_reason="user_exit", tip_ended_at=1700000000.0),
        chain,
    )
    bp.record_deferred_wakeup("childtwo", "proc-2", "survivor wakeup")

    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert wakeup_env.started == []
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert [e["process_id"] for e in cfg.DEFERRED_PROCESS_WAKEUPS.get("childtwo", [])] == ["proc-2"]


def test_tip_drain_refuses_unsafe_parent_id(wakeup_env, monkeypatch):
    rows = _three_gen_rows()
    rows["../unsafe"] = rows.pop("childtwo")
    rows["../unsafe"]["id"] = "../unsafe"
    _install_lineage(monkeypatch, rows, ["../unsafe", "childthree"])
    assert bp.record_deferred_wakeup("../unsafe", "proc-1", "done")
    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert wakeup_env.started == []


def test_tip_drain_respects_ancestor_hop_bound(wakeup_env, monkeypatch):
    # 21 sealed ancestors before tip -> oldest ancestor is past the 20-hop bound.
    chain = [f"gen-{i}" for i in range(22)]
    rows = {
        sid: {
            "id": sid,
            "profile_name": "default",
            "end_reason": "compression" if i < len(chain) - 1 else None,
        }
        for i, sid in enumerate(chain)
    }
    _install_lineage(monkeypatch, rows, chain)
    bp.record_deferred_wakeup("gen-0", "proc-old", "beyond bound")

    assert bp.drain_deferred_wakeups_for_session("gen-21") == 0
    assert wakeup_env.started == []
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert [e["process_id"] for e in cfg.DEFERRED_PROCESS_WAKEUPS.get("gen-0", [])] == ["proc-old"]


def test_tip_drain_stops_at_non_compression_ancestor(wakeup_env, monkeypatch):
    chain = ["sealedparent", "childone", "childtwo", "childthree"]
    rows = _three_gen_rows()
    rows["childone"]["end_reason"] = "manual_fork"
    _install_lineage(monkeypatch, rows, chain)
    bp.record_deferred_wakeup("sealedparent", "proc-old", "across non-compression parent")

    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert wakeup_env.started == []
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert [e["process_id"] for e in cfg.DEFERRED_PROCESS_WAKEUPS.get("sealedparent", [])] == ["proc-old"]


@pytest.mark.parametrize("tip_profile,ancestor_profile", [
    (None, "work"),
    ("", "work"),
    ("default", None),
    ("default", "work"),
])
def test_tip_drain_fails_closed_on_unknown_or_mismatched_profile(
    wakeup_env, monkeypatch, tip_profile, ancestor_profile
):
    chain = ["sealedparent", "childone", "childtwo", "childthree"]
    rows = _three_gen_rows()
    rows["childthree"]["profile_name"] = tip_profile
    rows["childtwo"]["profile_name"] = ancestor_profile
    _install_lineage(monkeypatch, rows, chain)
    bp.record_deferred_wakeup("childtwo", "proc-cross", "cross profile wakeup")

    assert bp.drain_deferred_wakeups_for_session("childthree") == 0
    assert wakeup_env.started == []
    with cfg.DEFERRED_PROCESS_WAKEUPS_LOCK:
        assert [e["process_id"] for e in cfg.DEFERRED_PROCESS_WAKEUPS.get("childtwo", [])] == ["proc-cross"]


def test_streaming_teardown_drains_live_session_id_after_compression(monkeypatch):
    """Execute _run_agent_streaming teardown after s.session_id rotates to childthree."""
    import queue

    from api import streaming

    stream_id = "stream-9527-rotate"
    drained: list[str] = []
    fake_session = types.SimpleNamespace(
        session_id="childtwo",
        profile="default",
        pending_user_source="webui",
        workspace="",
    )
    fake_meter = types.SimpleNamespace(
        begin_session=lambda _sid: None,
        end_session=lambda _sid: None,
        get_interval=lambda: 1.0,
    )

    monkeypatch.setitem(streaming.STREAMS, stream_id, queue.Queue())
    monkeypatch.setattr(streaming, "meter", lambda: fake_meter)
    monkeypatch.setattr(streaming, "get_session", lambda _sid: fake_session)

    def _rotate_and_exit(_s, _stream_id, _msg_text):
        fake_session.session_id = "childthree"
        raise RuntimeError("stop-to-verify-teardown")

    monkeypatch.setattr(streaming, "_active_turn_authority", _rotate_and_exit)
    monkeypatch.setattr(bp, "drain_deferred_wakeups_for_session", drained.append)

    try:
        streaming._run_agent_streaming("childtwo", "hi", "model-x", ".", stream_id)
    except RuntimeError as exc:
        assert "stop-to-verify-teardown" in str(exc)

    assert drained == ["childthree"]


def test_streaming_teardown_falls_back_to_original_session_id_if_load_fails(monkeypatch):
    """When get_session raises before s is assigned, teardown drains the original session_id."""
    import queue

    from api import streaming

    stream_id = "stream-9527-load-fail"
    drained: list[str] = []
    fake_meter = types.SimpleNamespace(
        begin_session=lambda _sid: None,
        end_session=lambda _sid: None,
        get_interval=lambda: 1.0,
    )

    monkeypatch.setitem(streaming.STREAMS, stream_id, queue.Queue())
    monkeypatch.setattr(streaming, "meter", lambda: fake_meter)

    def _missing_session(_sid):
        raise KeyError("missing")

    monkeypatch.setattr(streaming, "get_session", _missing_session)
    monkeypatch.setattr(bp, "drain_deferred_wakeups_for_session", drained.append)

    try:
        streaming._run_agent_streaming("childtwo", "hi", "model-x", ".", stream_id)
    except KeyError:
        pass

    assert drained == ["childtwo"]
