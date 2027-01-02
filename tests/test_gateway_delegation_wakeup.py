"""Gateway-backend async-delegation completions must wake the WebUI session.

The Gateway persists them as delivery rows in the profile state.db and starts
no turn; the WebUI poller reserves them and wakes with a fixed prompt; the
Gateway worker commits the lease only once the Gateway accepts the run. A fake SessionDB implements the Agent's
reserve/commit/release contract (hermes-agent#125451).
"""
import json
import sys
import types
from typing import Any

import pytest

import api.background_process as bp
import api.gateway_delegation_wakeup as gdw
from api.models import Session

_REAL = {
    "pending": gdw._pending_session_ids,
    "webui_sid": gdw._webui_session_id,
    "session_db_cls": gdw._session_db_cls,
}


class FakeDB:
    """In-memory model of the Agent's caller-history reservation contract."""

    rows: dict = {}
    clock = [1000.0]

    def __init__(self, _path=None):
        pass

    def close(self):
        pass

    @classmethod
    def add(cls, sid, deleg_id):
        rid = len(cls.rows) + 1
        cls.rows[rid] = {"id": rid, "session_id": sid, "content": f"[ASYNC DELEGATION COMPLETE — {deleg_id}]\nresult",
                         "consumed": False, "lease": None, "ts": cls.clock[0]}
        return rid

    def _pending(self, sid):
        now = self.clock[0]
        return [r for r in self.rows.values() if r["session_id"] == sid and not r["consumed"]
                and (r["lease"] is None or r["lease"]["until"] <= now)]

    def reserve_caller_history_deliveries(self, session_id, owner, ttl_seconds, limit=None):
        token = f"tok{self.clock[0]}-{sum(1 for r in self.rows.values() if r['lease'])}"
        out = []
        for r in self._pending(session_id)[:limit]:
            r["lease"] = {"token": token, "owner": owner, "until": self.clock[0] + ttl_seconds}
            out.append({"id": r["id"], "content": r["content"], "reservation_token": token})
        return out

    def _held(self, token_or_ids, owner):
        # A token settles its own lease even after expiry (a re-reserve replaces the token); ids need a live lease.
        if isinstance(token_or_ids, str):
            return [r for r in self.rows.values() if not r["consumed"] and r["lease"]
                    and r["lease"]["token"] == token_or_ids and r["lease"]["owner"] == owner]
        return [r for r in self.rows.values() if not r["consumed"] and r["lease"] and r["id"] in token_or_ids
                and r["lease"]["owner"] == owner and r["lease"]["until"] > self.clock[0]]

    def commit_caller_history_deliveries(self, token, owner):
        held = self._held(token, owner)
        for r in held:
            r["consumed"], r["lease"] = True, None
        return len(held)

    def release_caller_history_deliveries(self, session_id=None, row_ids=None, *, reservation_token=None, owner=None):
        held = self._held(reservation_token, owner)
        for r in held:
            r["lease"] = None
        return len(held)

    def claim_caller_history_deliveries(self, session_id):
        """The Agent's next-run fold: final consume of pending (unreserved) rows."""
        got = self._pending(session_id)
        for r in got:
            r["consumed"], r["lease"] = True, None
        return [{"id": r["id"], "content": r["content"]} for r in got]


@pytest.fixture
def env(tmp_path, monkeypatch):
    import api.config as config
    import api.models as models

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    db_path = tmp_path / "state.db"
    db_path.write_text("")
    FakeDB.rows = {}
    FakeDB.clock = [1000.0]
    monkeypatch.setattr(models, "SESSION_DIR", sessions)
    monkeypatch.setattr(config, "SESSION_DIR", sessions)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", sessions / "_index.json")
    models.SESSIONS.clear()
    Session(session_id="sid1", messages=[{"role": "user", "content": "go"},
                                         {"role": "assistant", "content": "spawned"}]).save()
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: FakeDB)
    monkeypatch.setattr(gdw, "_pending_session_ids",
                        lambda _p, _s: sorted({r["session_id"] for r in FakeDB.rows.values()}))
    monkeypatch.setattr(gdw, "_webui_session_id",
                        lambda _p, sid, prof: sid if (sessions / f"{sid}.json").is_file()
                        and gdw._sidecar_profile_matches(sessions / f"{sid}.json", prof) else None)
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db_path)])
    monkeypatch.setattr(gdw, "_row_timestamps", lambda _p, ids: {i: FakeDB.rows[i]["ts"] for i in ids}, raising=False)
    monkeypatch.setattr(gdw, "_profile_uses_gateway", lambda _p: True)
    gdw._BACKOFF.clear()
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: False)
    calls = []
    status = {"v": 200}

    def fake_start(sid, prompt, source="process_wakeup", on_admitted=None):
        # Records whether any row was committed before the wake turn was persisted.
        calls.append({"sid": sid, "prompt": prompt, "source": source,
                      "committed_before": any(r["consumed"] for r in FakeDB.rows.values())})
        if status["v"] >= 400:
            return {"_status": status["v"], "stream_id": None}
        _admit(sid, "s", on_admitted)
        if status.get("accept", True):
            gdw.settle_reservation(sid, "s", accepted=True)  # what the Gateway worker does on acceptance
        return {"_status": status["v"], "stream_id": "s"}

    monkeypatch.setattr("api.routes.start_session_turn", fake_start)
    yield calls, status
    models.SESSIONS.clear()


def _admit(sid, stream_id, on_admitted):
    """What _start_chat_stream_for_session does for an admitted turn: hook + save under the lock."""
    from api.config import _get_session_agent_lock
    from api.models import get_session

    with _get_session_agent_lock(sid):
        s = get_session(sid)
        if on_admitted is not None:
            on_admitted(s, stream_id)
        s.active_stream_id = stream_id
        s.save()


def _context(sid="sid1"):
    from api.models import SESSIONS
    SESSIONS.clear()
    return Session.load(sid).context_messages


def test_wake_uses_fixed_prompt_and_result_reaches_parent_once(env):
    calls, _ = env
    FakeDB.add("sid1", "deleg_a")
    assert gdw.poll_once(0) == 1
    assert calls[0]["prompt"] == gdw.WAKE_PROMPT and "deleg_a" not in calls[0]["prompt"]
    assert calls[0]["source"] == "process_wakeup"
    assert sum("deleg_a" in str(m.get("content")) for m in _context()) == 1
    # Committed: neither the next poll nor the Agent's next-run fold sees it again.
    assert gdw.poll_once(0) == 0 and len(calls) == 1
    assert FakeDB().claim_caller_history_deliveries("sid1") == []


# --- one neutral wake prompt: owner death is never inferred from the delivered text -------------------------
# These drive the Agent's own ``_format_async_delegation`` (the producer whose text lands in the row) through
# the real poller, so the delivered content is exactly what a Gateway delivery carries.

def _producer_text(evt):
    from api.agent_compat import agent_attr
    # Agent v0.23.6 moved the formatter to agent.completion_notices.rendering, with no compat name.
    fmt = agent_attr("tools.process_registry_notifications", "_format_async_delegation",
                     "agent.completion_notices.rendering", None)
    if fmt is None:
        pytest.skip("the installed Agent has no async-delegation notice formatter")
    return fmt(evt)


def _batch(*results, **extra):
    return {"delegation_id": "deleg_r", "is_batch": True, "goals": [f"task {i + 1}" for i in range(len(results))],
            "results": [dict(r, task_index=i) for i, r in enumerate(results)], **extra}


def _wake_with(calls, text):
    """Deliver *text* as one pending row through ``poll_once()``; return the wake prompt the parent gets."""
    calls.clear()
    FakeDB.rows[FakeDB.add("sid1", "deleg_r")]["content"] = text
    assert gdw.poll_once(0) == 1
    return calls[0]["prompt"]


@pytest.mark.parametrize("marker", ["outcome unknown", "Unrecorded outcomes remain unknown", "status=interrupted"])
def test_completed_summary_quoting_a_marker_keeps_the_neutral_prompt(env, marker):
    """A successful child may write any of these words; that says nothing about its owner."""
    calls, _ = env
    text = _producer_text(_batch({"status": "completed", "duration_seconds": 4,
                                  "summary": f"The provider documents the response as {marker}; review is complete."}))
    assert marker in text  # the literal really is in the delivered text, as a completed summary wrote it
    assert _wake_with(calls, text) == gdw.WAKE_PROMPT


def test_ordinary_interrupted_batch_keeps_the_neutral_prompt(env):
    """The normal batch formatter emits ``status=interrupted`` for an interrupted child, with no owner recovery."""
    calls, _ = env
    text = _producer_text(_batch({"status": "completed", "summary": "done"},
                                 {"status": "interrupted", "error": "owner restart", "summary": "partial work"}))
    assert "status=interrupted" in text and "last_known_status" not in text and "Last persisted unit status" not in text
    assert _wake_with(calls, text) == gdw.WAKE_PROMPT


def test_claim_and_wake_never_derives_an_owner_exit_from_result_prose(env, tmp_path):
    """Same invariant through ``_claim_and_wake()`` itself: the row's wording selects nothing."""
    calls, _ = env
    FakeDB.rows[FakeDB.add("sid1", "deleg_r")]["content"] = _producer_text(
        _batch({"status": "completed", "summary": "The provider documents the response as outcome unknown."}))
    assert gdw._claim_and_wake(tmp_path / "state.db", "sid1", "sid1") == 1
    assert calls[0]["prompt"] == gdw.WAKE_PROMPT


def test_recovered_mixed_batch_wakes_with_conditional_recovery_guidance(env):
    """A real owner-recovery delivery: the producer's evidence reaches the model unchanged and the prompt points at it.

    The event is the shape ``recover_abandoned_delegations`` records (one recorded child, one unknown child,
    ``last_known_status`` and transcript diagnostics); the text is whatever the installed Agent's formatter makes of it.
    """
    calls, _ = env
    text = _producer_text(_batch(
        {"status": "completed", "summary": "the review landed"},
        {"status": "unknown", "summary": None,
         "error": "Delegation owner exited before recording a terminal result; outcome unknown."},
        status="unknown",
        error="Delegation owner exited before the unit finished; 1/2 child results were recorded and are "
              "included below, the rest are unknown.",
        last_known_status="running",
        task_transcripts={1: "/tmp/deleg_r/task_1.jsonl"}, transcript_tails={1: "tail-marker: wrote half of the file"}))
    # What the real formatter emits for this shape (not asserted against any marker it does not produce).
    assert "Last persisted unit status: running" in text and "the review landed" in text
    assert "inspect evidence before retrying side effects" in text
    assert "/tmp/deleg_r/task_1.jsonl" in text and "tail-marker: wrote half of the file" in text

    prompt = _wake_with(calls, text)
    # The producer's content is delivered to the parent's context verbatim, once.
    delivered = [str(m.get("content")) for m in _context()]
    assert delivered.count(text) == 1
    # The wake instruction is conditional and scopes the resume to what the evidence shows unfinished.
    assert prompt == gdw.WAKE_PROMPT
    assert "If that result carries recovery evidence" in prompt
    assert "resume only the work it lists as unfinished" in prompt
    assert "do not retry a side effect whose outcome is unrecorded" in prompt
    assert "was cut off" not in prompt and "owner process exited" not in prompt


def test_commit_only_after_wake_turn_persisted(env):
    calls, _ = env
    FakeDB.add("sid1", "deleg_b")
    assert gdw.poll_once(0) == 1
    assert calls[0]["committed_before"] is False
    assert FakeDB.rows[1]["consumed"] is True
    assert Session.load("sid1").delegation_reservation is None


def test_launched_but_unaccepted_wake_keeps_lease_until_worker_settles(env):
    """start_session_turn returning a stream only means the local worker launched."""
    calls, status = env
    status["accept"] = False
    FakeDB.add("sid1", "deleg_h")
    assert gdw.poll_once(0) == 1
    assert FakeDB.rows[1]["consumed"] is False and FakeDB.rows[1]["lease"] is not None
    assert Session.load("sid1").delegation_reservation["owner"] == gdw.RESERVATION_OWNER
    gdw.settle_reservation("sid1", "other-stream", accepted=True)  # a different turn's worker: no-op
    assert FakeDB.rows[1]["consumed"] is False and FakeDB.rows[1]["lease"] is not None
    gdw.settle_reservation("sid1", "s", accepted=False)  # the worker's teardown: Gateway never accepted
    assert FakeDB.rows[1]["consumed"] is False and FakeDB.rows[1]["lease"] is None
    status["accept"] = True
    gdw._BACKOFF.clear()
    assert gdw.poll_once(0) == 1 and FakeDB.rows[1]["consumed"] is True


def test_stored_result_is_tagged_as_a_wakeup_notice(env):
    FakeDB.add("sid1", "deleg_t")
    gdw.poll_once(0)
    stored = [m for m in _context() if m.get("_delegation_delivery_id")]
    assert stored and stored[0]["_source"] == "process_wakeup"


def test_refused_wake_backs_off(env, monkeypatch):
    calls, status = env
    status["v"] = 409
    FakeDB.add("sid1", "deleg_k")
    clock = [5000.0]
    monkeypatch.setattr(gdw.time, "time", lambda: clock[0])
    assert gdw.poll_once(0) == 0 and len(calls) == 1
    assert gdw.poll_once(0) == 0 and len(calls) == 1  # backing off: no re-reserve, no re-wake
    clock[0] += gdw.POLL_INTERVAL_S * 2 + 1
    assert gdw.poll_once(0) == 0 and len(calls) == 2
    status["v"] = 200
    clock[0] += gdw.BACKOFF_MAX_S + 1
    assert gdw.poll_once(0) == 1 and FakeDB.rows[1]["consumed"] is True


def test_blank_delivery_is_not_left_reserved(env):
    calls, _ = env
    rid = FakeDB.add("sid1", "deleg_blank")
    FakeDB.rows[rid]["content"] = "   "
    assert gdw.poll_once(0) == 0 and calls == []
    assert FakeDB.rows[rid]["lease"] is None and FakeDB.rows[rid]["consumed"] is True


def test_profile_without_gateway_backend_is_skipped(env, monkeypatch):
    calls, _ = env
    monkeypatch.setattr(gdw, "_profile_uses_gateway", lambda p: p == "work")
    FakeDB.add("sid1", "deleg_p")
    assert gdw.poll_once(0) == 0 and calls == [] and FakeDB.rows[1]["lease"] is None


def test_poller_starts_when_only_a_named_profile_uses_the_gateway(monkeypatch):
    monkeypatch.setattr("api.gateway_chat.webui_gateway_chat_enabled", lambda *_a, **_k: False)
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: FakeDB)
    for name in gdw._LEASE_API:
        assert callable(getattr(FakeDB, name))
    monkeypatch.setattr(gdw, "_loop", lambda: gdw._STOP.wait(5))
    try:
        assert gdw.start_gateway_delegation_poller() is True
    finally:
        gdw.stop_gateway_delegation_poller()


@pytest.mark.parametrize("failure", ["409", "500", "raise"])
def test_failed_wake_releases_reservation(env, monkeypatch, failure):
    _calls, status = env
    FakeDB.add("sid1", "deleg_c")
    if failure == "raise":
        def boom(*_a, **_k):
            raise RuntimeError("gateway unreachable")
        monkeypatch.setattr("api.routes.start_session_turn", boom)
    else:
        status["v"] = int(failure)
    assert gdw.poll_once(0) == 0
    assert FakeDB.rows[1]["consumed"] is False and FakeDB.rows[1]["lease"] is None
    assert Session.load("sid1").delegation_reservation is None
    # Released rows are retried (after the back-off), and the stored copy is not duplicated.
    monkeypatch.setattr("api.routes.start_session_turn",
                        lambda sid, *_a, on_admitted=None, **_k: _admit(sid, "s", on_admitted)
                        or gdw.settle_reservation(sid, "s", True) or {"_status": 200, "stream_id": "s"})
    gdw._BACKOFF.clear()
    assert gdw.poll_once(0) == 1
    assert FakeDB.rows[1]["consumed"] is True
    assert sum("deleg_c" in str(m.get("content")) for m in _context()) == 1


def test_expired_reservation_is_retried(env):
    calls, _ = env
    FakeDB.add("sid1", "deleg_d")
    # A WebUI crash after reserving: the lease is held but never committed or released.
    FakeDB().reserve_caller_history_deliveries("sid1", gdw.RESERVATION_OWNER, gdw.RESERVATION_TTL_S)
    assert gdw.poll_once(0) == 0 and calls == []
    FakeDB.clock[0] += gdw.RESERVATION_TTL_S + 1
    assert gdw.poll_once(0) == 1
    assert FakeDB.rows[1]["consumed"] is True


def test_busy_session_leaves_row_pending(env, monkeypatch):
    calls, _ = env
    FakeDB.add("sid1", "deleg_e")
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: True)
    assert gdw.poll_once(0) == 0 and calls == []
    assert FakeDB.rows[1]["lease"] is None
    monkeypatch.setattr(bp, "_session_has_active_turn", lambda _sid: False)
    assert gdw.poll_once(0) == 1


def test_sidecar_of_another_profile_is_not_woken(env, tmp_path):
    calls, _ = env
    path = tmp_path / "sessions" / "sid1.json"
    data = json.loads(path.read_text())
    data["profile"] = "work"
    path.write_text(json.dumps(data))
    FakeDB.add("sid1", "deleg_f")
    assert gdw.poll_once(0) == 0 and calls == []
    assert FakeDB.rows[1]["lease"] is None


def test_sidecar_holding_another_sessions_body_is_retried_quietly(env, tmp_path, caplog):
    """#9019: a sidecar whose body names another session is neither woken nor recorded as
    unowned, and the poll logs no warning (it would repeat on every poll)."""
    import logging

    import api.models as models

    calls, _ = env
    path = tmp_path / "sessions" / "sid1.json"
    own = path.read_text()
    victim = json.loads(own)
    victim["session_id"] = "victim-9019"
    victim["messages"] = victim["messages"] + [{"role": "user", "content": "the other conversation"}]
    path.write_text(json.dumps(victim))
    models.SESSIONS.clear()
    FakeDB.add("sid1", "deleg_swap")
    with caplog.at_level(logging.DEBUG, logger=gdw.logger.name):
        assert gdw.poll_once(0) == 0 and gdw.poll_once(0) == 0
    assert calls == [] and FakeDB.rows[1]["lease"] is None and FakeDB.rows[1]["consumed"] is False
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "sid1" not in gdw._UNOWNED.get(str(tmp_path / "state.db"), set())
    path.write_text(own)  # the file is repaired: the pending row is delivered on the next poll
    models.SESSIONS.clear()
    assert gdw.poll_once(0) == 1 and len(calls) == 1 and calls[0]["sid"] == "sid1"


def test_non_webui_session_is_ignored(env):
    calls, _ = env
    FakeDB.add("other", "deleg_g")
    assert gdw.poll_once(0) == 0 and calls == []
    assert FakeDB.rows[1]["lease"] is None


class _OldAgentDB:
    """Upstream hermes-agent main: delivery rows and a writer, but no reserve/commit/release API."""

    def append_delegation_delivery(self, *_a, **_k):
        raise AssertionError("the poller never writes deliveries")

    def _execute_write(self, fn, **_k):
        raise AssertionError("must not lease rows without the Agent's lease API")


def test_poller_uses_sidecar_mode_on_agent_without_reserve_commit(monkeypatch):
    monkeypatch.setattr("api.gateway_chat.webui_gateway_chat_enabled", lambda _cfg: True)
    monkeypatch.setattr(gdw, "_session_db_cls", lambda: _OldAgentDB)
    monkeypatch.setattr(gdw, "_loop", lambda: gdw._STOP.wait(5))
    assert gdw._claim_api_available() is False
    assert gdw._delivery_rows_api_available() is True
    try:
        assert gdw.start_gateway_delegation_poller() is True
    finally:
        gdw.stop_gateway_delegation_poller()


def _install_fake_storage_interface(monkeypatch, *, with_lease_api, open_persistence=None, profile_scope=None):
    pkg: Any = types.ModuleType("persistence")
    conv: Any = types.ModuleType("persistence.conversation")
    msgs: Any = types.ModuleType("persistence.conversation.messages")
    assembly: Any = types.ModuleType("persistence_assembly")

    class _MessageRepository:
        if with_lease_api:
            def reserve_caller_history_deliveries(self, *a, **k): ...
            def commit_caller_history_deliveries(self, *a, **k): ...
            def release_caller_history_deliveries(self, *a, **k): ...

    msgs.MessageRepository = _MessageRepository
    conv.messages = msgs
    pkg.conversation = conv
    assembly.open_persistence = open_persistence or (lambda *_a, **_k: None)
    assembly.profile_scope = profile_scope or (lambda **_k: None)
    monkeypatch.setitem(sys.modules, "persistence", pkg)
    monkeypatch.setitem(sys.modules, "persistence.conversation", conv)
    monkeypatch.setitem(sys.modules, "persistence.conversation.messages", msgs)
    monkeypatch.setitem(sys.modules, "persistence_assembly", assembly)


def test_poller_inert_without_hermes_state(monkeypatch):
    monkeypatch.setattr("api.gateway_chat.webui_gateway_chat_enabled", lambda _cfg: True)
    monkeypatch.setitem(sys.modules, "persistence_assembly", None)

    def missing():
        raise ImportError("hermes_state")

    monkeypatch.setattr(gdw, "_session_db_cls", missing)
    assert gdw._claim_api_available() is False
    assert gdw.start_gateway_delegation_poller() is False


@pytest.mark.parametrize("mode", ["standin", "removed"])
def test_poller_inert_on_storage_interface_without_lease_api(monkeypatch, mode):
    if mode == "standin":
        stand_in_mod: Any = types.ModuleType("hermes_state")

        class _StandInSessionDB:
            pass

        _StandInSessionDB.__module__ = "hermes_state"
        stand_in_mod.SessionDB = _StandInSessionDB
        monkeypatch.setitem(sys.modules, "hermes_state", stand_in_mod)
    else:
        monkeypatch.setitem(sys.modules, "hermes_state", None)
    monkeypatch.setattr(gdw, "_session_db_cls", _REAL["session_db_cls"])
    _install_fake_storage_interface(monkeypatch, with_lease_api=False)
    assert gdw._claim_api_available() is False
    assert gdw.start_gateway_delegation_poller() is False


@pytest.mark.parametrize("mode", ["standin", "removed"])
def test_storage_interface_leases_and_settles_with_standin_or_removed_hermes_state(
    env, tmp_path, monkeypatch, mode
):
    calls, status = env
    if mode == "standin":
        stand_in_mod: Any = types.ModuleType("hermes_state")

        class _StandInSessionDB:
            pass

        _StandInSessionDB.__module__ = "hermes_state"
        stand_in_mod.SessionDB = _StandInSessionDB
        monkeypatch.setitem(sys.modules, "hermes_state", stand_in_mod)
    else:
        monkeypatch.setitem(sys.modules, "hermes_state", None)
    monkeypatch.setattr(gdw, "_session_db_cls", _REAL["session_db_cls"])

    scopes = []
    opened = []

    class _FakeHandle:
        def __init__(self, scope, eager):
            self.scope = scope
            self.eager = eager
            self.messages = FakeDB()
            self.closed = False

        def close(self):
            self.closed = True

    def fake_profile_scope(*, home=None):
        scopes.append(home)
        return ("scope", home)

    def fake_open_persistence(scope, *, eager=False):
        handle = _FakeHandle(scope, eager)
        opened.append(handle)
        return handle

    _install_fake_storage_interface(
        monkeypatch,
        with_lease_api=True,
        open_persistence=fake_open_persistence,
        profile_scope=fake_profile_scope,
    )
    assert gdw._claim_api_available() is True
    monkeypatch.setattr(gdw, "_loop", lambda: gdw._STOP.wait(5))
    try:
        assert gdw.start_gateway_delegation_poller() is True
    finally:
        gdw.stop_gateway_delegation_poller()

    FakeDB.add("sid1", "deleg_si_ok")
    assert gdw.poll_once(0) == 1
    assert calls[0]["prompt"] == gdw.WAKE_PROMPT
    assert sum("deleg_si_ok" in str(m.get("content")) for m in _context()) == 1
    assert FakeDB.rows[1]["consumed"] is True and FakeDB.rows[1]["lease"] is None
    assert len(opened) == 2
    assert scopes and all(h == tmp_path for h in scopes)
    assert all(h.eager and h.closed for h in opened)

    status["v"] = 409
    rid2 = FakeDB.add("sid1", "deleg_si_retry")
    assert gdw.poll_once(0) == 0
    assert FakeDB.rows[rid2]["consumed"] is False and FakeDB.rows[rid2]["lease"] is None
    assert len(opened) == 3 and all(h.closed for h in opened)

    # Also cover settle_reservation(..., accepted=False) through the storage interface.
    status["v"] = 200
    gdw._BACKOFF.clear()
    deferred = []

    def defer_start(sid, prompt, source=None, on_admitted=None, **_kw):
        import api.models as models

        s = models.get_session(sid)
        assert on_admitted is not None
        on_admitted(s, "stream-defer")
        s.save(touch_updated_at=False)
        deferred.append(sid)
        return {"stream_id": "stream-defer"}

    monkeypatch.setattr("api.routes.start_session_turn", defer_start)
    assert gdw.poll_once(0) == 1 and deferred == ["sid1"]
    assert FakeDB.rows[rid2]["lease"] is not None
    gdw.settle_reservation("sid1", "stream-defer", accepted=False)
    assert FakeDB.rows[rid2]["consumed"] is False and FakeDB.rows[rid2]["lease"] is None
    assert len(opened) == 5 and all(h.closed for h in opened)


def test_real_agent_session_db_round_trip(env, tmp_path, monkeypatch):
    try:
        import hermes_state
    except ImportError:
        hermes_state = None
    try:
        from persistence.conversation.messages import DelegationDelivery, MessageRepository
        from persistence.conversation.sessions import NewSession
        from persistence.core.identity import SessionId
        from persistence_assembly import open_persistence, profile_scope
    except ImportError:
        DelegationDelivery = MessageRepository = NewSession = SessionId = open_persistence = profile_scope = None

    legacy_has_api = hermes_state is not None and all(
        callable(getattr(hermes_state.SessionDB, name, None)) for name in gdw._LEASE_API
    )
    storage_has_api = MessageRepository is not None and all(
        callable(getattr(MessageRepository, name, None)) for name in gdw._LEASE_API
    )
    if not legacy_has_api and not storage_has_api:
        pytest.skip("installed Hermes Agent predates the reservation API")

    calls, status = env
    monkeypatch.setattr(gdw, "_session_db_cls", _REAL["session_db_cls"])
    monkeypatch.setattr(gdw, "_pending_session_ids", _REAL["pending"])
    monkeypatch.setattr(gdw, "_webui_session_id", _REAL["webui_sid"])
    db_path = tmp_path / "state.db"
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db_path)])
    assert gdw._claim_api_available() is True

    if legacy_has_api:
        assert hermes_state is not None
        seed = hermes_state.SessionDB(db_path)
        try:
            seed.create_session("sid1", source="api_server")
            seed.append_delegation_delivery(
                "sid1", "[ASYNC DELEGATION COMPLETE — deleg_r]\nresult", {"delegation_id": "deleg_r"}
            )
        finally:
            seed.close()
    else:
        assert open_persistence is not None and profile_scope is not None
        assert NewSession is not None and DelegationDelivery is not None and SessionId is not None
        seed = open_persistence(profile_scope(home=tmp_path), eager=True)
        try:
            seed.sessions.create(NewSession(session_id=SessionId("sid1"), source="api_server"))
            seed.messages.append_delegation_delivery(
                SessionId("sid1"),
                DelegationDelivery("[ASYNC DELEGATION COMPLETE — deleg_r]\nresult", {"delegation_id": "deleg_r"}),
            )
        finally:
            seed.close()

    status["v"] = 409
    assert gdw.poll_once(0) == 0
    assert not [m for m in _context() if m.get("_delegation_delivery_id")]

    status["v"] = 200
    gdw._BACKOFF.clear()
    assert gdw.poll_once(0) == 1
    assert calls[0]["prompt"] == gdw.WAKE_PROMPT
    assert sum("deleg_r" in str(m.get("content")) for m in _context()) == 1
    if legacy_has_api:
        assert hermes_state is not None
        check = hermes_state.SessionDB(db_path)
        try:
            assert check.claim_caller_history_deliveries("sid1") == []
        finally:
            check.close()
    else:
        assert open_persistence is not None and profile_scope is not None and SessionId is not None
        check = open_persistence(profile_scope(home=tmp_path), eager=True)
        try:
            assert check.messages.claim_caller_history_deliveries(SessionId("sid1")) == []
        finally:
            check.close()
    assert gdw.poll_once(0) == 0



@pytest.mark.parametrize("gateway_up", [True, False])
def test_gateway_worker_settles_lease_on_profile_gateway(env, tmp_path, monkeypatch, gateway_up):
    """The real worker commits only once the session profile's Gateway answers, else releases."""
    import io
    import urllib.error

    import api.gateway_chat as gateway_chat
    import api.streaming as streaming
    from api import profiles
    from api.config import STREAMS, create_stream_channel

    root = tmp_path / "hermes"
    for name, home in (("default", root), ("work", root / "profiles" / "work")):
        home.mkdir(parents=True, exist_ok=True)
        (home / ".env").write_text(f"HERMES_WEBUI_GATEWAY_BASE_URL=http://{name}-gateway:8642\n"
                                   f"HERMES_WEBUI_GATEWAY_API_KEY={name}-key\n")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://default-gateway:8642")
    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_API_KEY", "default-key")
    monkeypatch.delenv("HERMES_WEBUI_GATEWAY_USE_RUNS_API", raising=False)
    monkeypatch.setattr(gateway_chat, "_gateway_reasoning_effort_for_request", lambda *a, **k: None)
    monkeypatch.setattr(streaming, "_load_webui_prefill_context", lambda cfg: {
        "status": "not_configured", "source": "none", "label": "", "message_count": 0, "messages": []})
    monkeypatch.setattr(streaming, "_prefill_messages_with_webui_context", lambda ctx, cfg: [])
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/v1/capabilities"):
            raise urllib.error.URLError("no runs api")
        seen.append((req.full_url, req.get_header("Authorization"), FakeDB.rows[1]["consumed"]))
        if not gateway_up:
            raise urllib.error.URLError("connection refused")
        return Resp(b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

    monkeypatch.setattr(gateway_chat.urllib.request, "urlopen", fake_urlopen)
    s = Session.load("sid1")
    s.profile = "work"
    s.active_stream_id, s.pending_user_message, s.pending_user_source = "st1", gdw.WAKE_PROMPT, "process_wakeup"
    s.pending_attachments, s.pending_started_at = [], 1.0
    s.save()
    FakeDB.add("sid1", "deleg_w")
    token = FakeDB().reserve_caller_history_deliveries("sid1", gdw.RESERVATION_OWNER, 60)[0]["reservation_token"]
    s = Session.load("sid1")
    gdw._publish_results(s, [{"id": 1, "content": "r"}],
                         {"db": "x", "sid": "sid1", "token": token, "owner": gdw.RESERVATION_OWNER,
                          "stream_id": "st1"})
    s.save()
    STREAMS["st1"] = create_stream_channel()
    gateway_chat._run_gateway_chat_streaming("sid1", gdw.WAKE_PROMPT, "m", str(tmp_path), "st1", [])

    assert [(u, a) for u, a, _ in seen] == [("http://work-gateway:8642/v1/chat/completions", "Bearer work-key")]
    assert seen[0][2] is False  # not committed before the Gateway answered
    assert FakeDB.rows[1]["consumed"] is gateway_up
    assert (FakeDB.rows[1]["lease"] is None) and Session.load("sid1").delegation_reservation is None


def test_concurrent_human_turn_cannot_consume_the_wake_lease(env, monkeypatch):
    """Review 5443897300 CORE: a human send admitted before the wake turn must not commit its rows."""
    calls, _ = env
    FakeDB.add("sid1", "deleg_race")
    human_settles = []

    def human_wins(sid, prompt, source="process_wakeup", on_admitted=None):
        # The human turn took the session first: chat-start answers 409 and never calls the hook.
        calls.append(prompt)
        gdw.settle_reservation(sid, "human-stream", accepted=True)  # human run accepted by the Gateway
        human_settles.append(sid)
        return {"_status": 409, "stream_id": None}

    monkeypatch.setattr("api.routes.start_session_turn", human_wins)
    assert gdw.poll_once(0) == 0 and human_settles == ["sid1"]
    assert FakeDB.rows[1]["consumed"] is False and FakeDB.rows[1]["lease"] is None
    assert not [m for m in _context() if m.get("_delegation_delivery_id")]  # nothing published
    assert Session.load("sid1").delegation_reservation is None
    # The Agent's next-run fold (or a later wake) still delivers the result exactly once.
    assert [r["id"] for r in FakeDB().claim_caller_history_deliveries("sid1")] == [1]


def test_unaccepted_launched_wake_backs_off(env, monkeypatch):
    """Review 5443897300 SHOULD-FIX A: a wake the Gateway never accepts must not re-wake every poll."""
    calls, status = env
    status["accept"] = False
    clock = [5000.0]
    monkeypatch.setattr(gdw.time, "time", lambda: clock[0])
    FakeDB.add("sid1", "deleg_down")
    for _ in range(4):
        gdw.poll_once(0)
        if Session.load("sid1").delegation_reservation:
            gdw.settle_reservation("sid1", "s", accepted=False)  # worker teardown: Gateway down
        clock[0] += gdw.POLL_INTERVAL_S
    assert len(calls) == 2  # attempt 1, then one retry after the 10 s back-off; not 4
    assert gdw._BACKOFF[(str(gdw._profile_state_dbs()[0][1]), "sid1")][0] == 2


def test_failed_commit_keeps_lease_and_is_retried(env, monkeypatch):
    """Greptile 4206021139: the sidecar lease survives a failed commit; the next poll re-commits it."""
    calls, _ = env
    FakeDB.add("sid1", "deleg_flaky")
    real_commit = FakeDB.commit_caller_history_deliveries
    fail = {"n": 1}

    def flaky(self, token, owner):
        if fail["n"]:
            fail["n"] -= 1
            raise RuntimeError("database is locked")
        return real_commit(self, token, owner)

    monkeypatch.setattr(FakeDB, "commit_caller_history_deliveries", flaky)
    assert gdw.poll_once(0) == 1 and FakeDB.rows[1]["consumed"] is False
    res = Session.load("sid1").delegation_reservation
    assert res and res["accepted"] is True
    FakeDB.clock[0] += gdw.RESERVATION_TTL_S + 1  # even after the lease expired
    assert gdw.poll_once(0) == 0 and len(calls) == 1  # re-committed, not re-woken
    assert FakeDB.rows[1]["consumed"] is True and Session.load("sid1").delegation_reservation is None


def test_in_process_profile_state_db_is_not_scanned(env, monkeypatch):
    """Review 5443897300 SHOULD-FIX B: no state.db query for profiles not on the Gateway backend."""
    monkeypatch.setattr(gdw, "_profile_uses_gateway", lambda _p: False)
    monkeypatch.setattr(gdw, "_pending_session_ids", lambda *_a: pytest.fail("scanned"))
    FakeDB.add("sid1", "deleg_np")
    assert gdw.poll_once(0) == 0


def test_pending_scan_uses_rowid_high_water_mark(tmp_path):
    import sqlite3

    db = tmp_path / "s.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, display_kind TEXT,"
                 " display_metadata TEXT, timestamp REAL, active INTEGER NOT NULL DEFAULT 1)")
    meta = json.dumps({"delegation_id": "d"})
    conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,1)",
                     [(i, "plain", "user", None, None, 1.0) for i in range(1, 50)]
                     + [(50, "sidA", "user", "async_delegation_complete", meta, 1.0)])
    conn.commit()
    gdw._FLOOR.pop(str(db), None)
    assert gdw._pending_session_ids(db, 0) == ["sidA"] and gdw._FLOOR[str(db)] == 50
    conn.execute("UPDATE messages SET display_metadata = json_set(display_metadata, '$.caller_history_consumed', 1)")
    conn.commit()
    assert gdw._pending_session_ids(db, 0) == [] and gdw._FLOOR[str(db)] == 51
    conn.execute("INSERT INTO messages VALUES (51, 'sidB', 'user', 'hidden', ?, 1.0, 1)", (meta,))
    conn.commit()
    conn.close()
    assert gdw._pending_session_ids(db, 0) == ["sidB"]


def test_chat_start_runs_on_admitted_only_for_the_admitted_turn(env, monkeypatch):
    """The real chat-start: a session already streaming answers 409 without publishing the hook."""
    import api.routes as routes
    from api.config import STREAMS, create_stream_channel

    hook = []
    s = Session.load("sid1")
    s.active_stream_id = "human"
    s.save()
    STREAMS["human"] = create_stream_channel()
    monkeypatch.setattr(routes, "_active_stream_blocks_chat_start", lambda *_a, **_k: True)
    try:
        resp = routes._start_chat_stream_for_session(
            s, msg=gdw.WAKE_PROMPT, workspace="/w", model="m", external_runtime_owned=True,
            source="process_wakeup", on_admitted=lambda *a: hook.append(a))
    finally:
        STREAMS.pop("human", None)
    assert resp["_status"] == 409 and hook == []


def test_gateway_worker_config_is_the_session_profile(tmp_path, monkeypatch):
    """Review 5443897300 Low: runs-API/reasoning/service-tier settings come from the session profile."""
    import api.gateway_chat as gateway_chat
    from api import profiles

    root = tmp_path / "hermes"
    (root / "profiles" / "work").mkdir(parents=True)
    (root / "profiles" / "work" / "config.yaml").write_text("agent:\n  reasoning_effort: high\n")
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", root)
    assert gateway_chat._gateway_config_for_profile("default") is None
    assert gateway_chat._gateway_config_for_profile("") is None
    assert gateway_chat._gateway_config_for_profile("work")["agent"]["reasoning_effort"] == "high"


def test_teardown_after_failed_accepted_commit_does_not_rewake(env, monkeypatch):
    """Review 5487133536 MUST-FIX 1: the worker's teardown settle (accepted=False) after a failed accepted
    commit must not release the lease; the next poll re-commits it and the result wakes exactly once."""
    calls, _ = env
    FakeDB.add("sid1", "deleg_teardown")
    real_commit = FakeDB.commit_caller_history_deliveries
    fail = {"n": 1}

    def flaky(self, token, owner):
        if fail["n"]:
            fail["n"] -= 1
            raise RuntimeError("database is locked")
        return real_commit(self, token, owner)

    monkeypatch.setattr(FakeDB, "commit_caller_history_deliveries", flaky)
    assert gdw.poll_once(0) == 1
    gdw.settle_reservation("sid1", "s", accepted=False)  # gateway worker teardown
    _admit("sid1", None, None)  # the wake turn ended
    assert FakeDB.rows[1]["consumed"] is True and FakeDB.rows[1]["lease"] is None
    assert Session.load("sid1").delegation_reservation is None
    FakeDB.clock[0] += gdw.RESERVATION_TTL_S + 1
    assert gdw.poll_once(0) == 0 and len(calls) == 1


def _agent_schema_db(path):
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                 " display_kind TEXT, display_metadata TEXT, timestamp REAL, active INTEGER NOT NULL DEFAULT 1)")
    conn.execute("CREATE INDEX idx_messages_session ON messages(session_id, timestamp)")
    conn.execute("CREATE INDEX idx_messages_session_id ON messages(session_id, id)")
    return conn


def test_pending_scan_is_a_rowid_range_on_the_agent_schema(tmp_path):
    """Review 5487133536 SHOULD-FIX 2: with the Agent's (session_id, id) index the scan must still be bounded by rowid."""
    conn = _agent_schema_db(tmp_path / "s.db")
    plan = " ".join(r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + gdw._PENDING_SQL, (10, 0.0)))
    conn.close()
    assert "INTEGER PRIMARY KEY" in plan and "SCAN" not in plan, plan


def test_unowned_session_row_does_not_pin_the_floor(env, tmp_path, monkeypatch):
    """Review 5487133536 SHOULD-FIX 2: a pending row of a session with no sidecar of this profile is skipped by the floor."""
    db = tmp_path / "agent.db"
    conn = _agent_schema_db(db)
    meta = json.dumps({"delegation_id": "d"})
    conn.execute("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp) VALUES (5, 'ghost', 'user', 'async_delegation_complete', ?, 1.0)", (meta,))
    conn.executemany("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp)"
                     " VALUES (?, 'plain', 'user', NULL, NULL, 1.0)", [(i,) for i in range(6, 20)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(gdw, "_pending_session_ids", _REAL["pending"])
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db)])
    monkeypatch.setattr(gdw, "_UNOWNED", {})
    monkeypatch.setattr(gdw, "_FLOOR", {})
    assert gdw.poll_once(0) == 0 and gdw._FLOOR[str(db)] == 5
    assert gdw.poll_once(0) == 0 and gdw._FLOOR[str(db)] == 20


def _profile_home(tmp_path, monkeypatch, env_text, cfg_text=""):
    import api.profiles as profiles

    home = tmp_path / "profiles" / "work"
    home.mkdir(parents=True)
    (home / ".env").write_text(env_text)
    (home / "config.yaml").write_text(cfg_text)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _n: home)
    monkeypatch.delenv("HERMES_WEBUI_CHAT_BACKEND", raising=False)
    monkeypatch.delenv("HERMES_WEBUI_RUNTIME_ADAPTER", raising=False)
    return home


def test_profile_env_selects_gateway_for_the_scan(tmp_path, monkeypatch):
    """Review 5487133536 SHOULD-FIX 3: a backend chosen in the profile's own .env counts, as in the wake routing."""
    _profile_home(tmp_path, monkeypatch, "HERMES_WEBUI_CHAT_BACKEND=gateway\n")
    assert gdw._profile_uses_gateway("work") is True


def test_profile_without_gateway_env_or_config_is_not_scanned(tmp_path, monkeypatch):
    _profile_home(tmp_path, monkeypatch, "")
    assert gdw._profile_uses_gateway("work") is False


def test_runner_local_adapter_is_not_woken(tmp_path, monkeypatch):
    """Greptile 4237671348: runner-owned turns never reach the Gateway worker that settles the lease."""
    _profile_home(tmp_path, monkeypatch, "", "webui_chat_backend: gateway\n")
    assert gdw._profile_uses_gateway("work") is True
    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", "runner-local")
    assert gdw._profile_uses_gateway("work") is False


def test_wake_never_reopens_a_sealed_parent(env, monkeypatch):
    """Greptile 4291967495: a compressed parent is woken on its continuation, or not at all."""
    import api.compression_continuation as cc

    calls, _ = env
    Session(session_id="tip1", messages=[{"role": "user", "content": "go"}]).save()
    tips = {"sid1": "tip1"}
    monkeypatch.setattr(cc, "durable_compression_continuation",
                        lambda s: (s.session_id in tips, tips.get(s.session_id)))
    FakeDB.add("sid1", "deleg_s")
    assert gdw.poll_once(0) == 1 and calls[0]["sid"] == "tip1"
    assert not any(m.get("_source") == "process_wakeup" for m in _context("sid1"))
    tips["sid1"] = None  # sealed without a resumable continuation: leave the row pending
    FakeDB.add("sid1", "deleg_t")
    assert gdw.poll_once(0) == 0 and len(calls) == 1
    assert FakeDB.rows[2]["lease"] is None and not FakeDB.rows[2]["consumed"]


def test_unreadable_sidecar_is_retried_not_marked_unowned(env, tmp_path, monkeypatch):
    """Greptile 4291967503: a transient sidecar read failure must not hide the row behind the floor."""
    db = tmp_path / "agent.db"
    conn = _agent_schema_db(db)
    meta = json.dumps({"delegation_id": "d"})
    conn.execute("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp) VALUES (5, 'sid1', 'user', 'async_delegation_complete', ?, 1.0)", (meta,))
    conn.executemany("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp)"
                     " VALUES (?, 'plain', 'user', NULL, NULL, 1.0)", [(i,) for i in range(6, 20)])
    conn.commit()
    conn.close()
    sidecar = tmp_path / "sessions" / "sid1.json"
    good = sidecar.read_text()
    sidecar.write_text("{truncated")
    monkeypatch.setattr(gdw, "_pending_session_ids", _REAL["pending"])
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db)])
    monkeypatch.setattr(gdw, "_UNOWNED", {})
    monkeypatch.setattr(gdw, "_FLOOR", {})
    assert gdw.poll_once(0) == 0 and "sid1" not in gdw._UNOWNED.get(str(db), set())
    assert gdw.poll_once(0) == 0 and gdw._FLOOR[str(db)] == 5
    sidecar.write_text(good)
    FakeDB.add("sid1", "d")
    assert gdw.poll_once(0) == 1


def _clear(sid="sid1"):
    """What /api/session/clear does: truncate_session_at_keep(s, 0) + save, under the session lock."""
    from api.config import _get_session_agent_lock
    from api.models import get_session
    from api.session_ops import truncate_session_at_keep

    with _get_session_agent_lock(sid):
        s = get_session(sid)
        truncate_session_at_keep(s, 0)
        s.save()


def test_result_cleared_before_the_poll_is_retired_not_woken(env):
    """Review MUST-FIX 2: a WebUI clear drops the delegation results that were already pending."""
    import time as _t

    calls, _ = env
    FakeDB.rows.clear()
    rid = FakeDB.add("sid1", "OLD_RESULT_F2")
    FakeDB.rows[rid]["ts"] = _t.time() - 5
    _clear()
    assert gdw.poll_once(0) == 0 and calls == []
    assert FakeDB.rows[rid]["consumed"] and not _context()
    new = FakeDB.add("sid1", "NEW_RESULT")  # a result delivered after the clear still wakes
    FakeDB.rows[new]["ts"] = _t.time() + 5
    assert gdw.poll_once(0) == 1
    assert [m["_delegation_delivery_id"] for m in _context() if m.get("_source") == "process_wakeup"] == [new]


def test_clear_between_reserve_and_admission_publishes_nothing(env, monkeypatch):
    """Review MUST-FIX 2.3: on_admitted re-checks the clear cutoff under the session lock."""
    import time as _t

    calls, _ = env
    FakeDB.rows.clear()
    rid = FakeDB.add("sid1", "OLD_RESULT_F2")
    FakeDB.rows[rid]["ts"] = _t.time() - 5
    real_reserve = FakeDB.reserve_caller_history_deliveries

    def reserve_then_clear(self, *a, **k):
        out = real_reserve(self, *a, **k)
        _clear()
        return out

    monkeypatch.setattr(FakeDB, "reserve_caller_history_deliveries", reserve_then_clear)

    def admit_raises(sid, prompt, source="process_wakeup", on_admitted=None):
        calls.append(sid)
        _admit(sid, "s", on_admitted)
        return {"stream_id": "s"}

    monkeypatch.setattr("api.routes.start_session_turn", admit_raises)
    assert gdw.poll_once(0) == 0 and calls == ["sid1"]
    assert not _context() and Session.load("sid1").delegation_reservation is None
    assert FakeDB.rows[rid]["consumed"] and FakeDB.rows[rid]["lease"] is None
    assert (str(gdw._profile_state_dbs()[0][1]), "sid1") not in gdw._BACKOFF


def test_rewound_delivery_row_is_not_scanned(tmp_path):
    """Review MUST-FIX 2: an Agent rewind soft-deletes the row (active = 0); it is no longer pending."""
    db = tmp_path / "agent.db"
    conn = _agent_schema_db(db)
    meta = json.dumps({"delegation_id": "d"})
    conn.execute("INSERT INTO messages VALUES (5, 'sid1', 'user', 'async_delegation_complete', ?, 1.0, 0)", (meta,))
    conn.execute("INSERT INTO messages VALUES (6, 'sid2', 'user', 'async_delegation_complete', ?, 1.0, 1)", (meta,))
    conn.commit()
    conn.close()
    gdw._FLOOR.pop(str(db), None)
    assert gdw._pending_session_ids(db, 0) == ["sid2"]


def test_session_that_gains_a_sidecar_is_not_left_behind_the_floor(env, tmp_path, monkeypatch):
    """Review MUST-FIX 3: a session cached as unowned and then imported must still be woken."""
    import sqlite3

    calls, _ = env
    db = tmp_path / "agent.db"
    conn = _agent_schema_db(db)
    meta = json.dumps({"delegation_id": "d"})
    conn.execute("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp)"
                 " VALUES (5, 'late', 'user', 'async_delegation_complete', ?, 1.0)", (meta,))
    conn.executemany("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp)"
                     " VALUES (?, 'plain', 'user', NULL, NULL, 1.0)", [(i,) for i in range(6, 20)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(gdw, "_pending_session_ids", _REAL["pending"])
    monkeypatch.setattr(gdw, "_profile_state_dbs", lambda: [("default", db)])
    monkeypatch.setattr(gdw, "_UNOWNED", {})
    monkeypatch.setattr(gdw, "_FLOOR", {})
    assert gdw.poll_once(0) == 0 and "late" in gdw._UNOWNED[str(db)]
    assert gdw.poll_once(0) == 0 and gdw._FLOOR[str(db)] == 20  # floor moved past the unowned row
    Session(session_id="late", messages=[{"role": "user", "content": "go"}]).save()  # imported
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO messages (id, session_id, role, display_kind, display_metadata, timestamp)"
                 " VALUES (20, 'late', 'user', 'async_delegation_complete', ?, 1.0)", (meta,))
    conn.commit()
    conn.close()
    FakeDB.add("late", "d")
    assert gdw.poll_once(0) == 1 and calls[-1]["sid"] == "late"
    assert "late" not in gdw._UNOWNED[str(db)]
    # The rescan reaches the row the floor had already skipped (row 5 is still pending in state.db).
    assert gdw._pending_session_ids(db, 0) == ["late"] and gdw._FLOOR[str(db)] == 5
