"""#9365: a claimed Desktop/TUI/CLI state.db row reads as open while the WebUI continues it.

With Agent support, the first real WebUI turn reopens an ended foreign row (as the Agent's TUI submit and CLI
resume paths do), and the WebUI's LRU agent eviction ends the rows it reopened again.
WebUI-owned rows, compression seals and deliberate boundaries are never reopened.
"""

import types
from pathlib import Path

import pytest

from api import state_sync
from tests._agent_state_store import open_agent_store
from tests.test_steer_worker_boundaries import worker_scene as worker_scene

STREAMING_SRC = (Path(__file__).resolve().parents[1] / "api" / "streaming.py").read_text(encoding="utf-8")


class _FakeDB:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    def get_session(self, session_id):
        row = self.rows.get(session_id)
        return dict(row) if row else None

    def reopen_session_if_unchanged(self, session_id, observed, *, allowed_end_reasons, require_no_continuation):
        if self.rows.get(session_id) != observed or observed["end_reason"] not in allowed_end_reasons:
            return False
        if require_no_continuation and any(row.get("parent_session_id") == session_id for row in self.rows.values()):
            return False
        self.calls.append(("reopen", session_id))
        self.rows[session_id].update(ended_at=None, end_reason=None)
        return True

    def end_session(self, session_id, end_reason):
        self.calls.append(("end", session_id, end_reason))
        self.rows[session_id].update(ended_at=2.0, end_reason=end_reason)

    def close(self):
        self.calls.append(("close",))


@pytest.fixture
def fake_store(monkeypatch):
    rows, calls, profiles = {}, [], []

    def _get_state_db(profile=None):
        profiles.append(profile)
        return _FakeDB(rows, calls)

    monkeypatch.setattr(state_sync, "_get_state_db", _get_state_db)
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})
    return rows, calls, profiles


def _row(source, ended_at=1.0, end_reason="tui_shutdown"):
    return {"source": source, "ended_at": ended_at, "end_reason": end_reason}


@pytest.mark.parametrize("source,reason", [
    ("local", "tui_shutdown"), ("tui", "ws_disconnect"), ("cli", "cli_close"), ("local", "lru_evict"),
])
def test_first_turn_reopens_an_ended_claimed_row_and_eviction_ends_it(fake_store, source, reason):
    rows, calls, profiles = fake_store
    rows["sid"] = _row(source, end_reason=reason)

    assert state_sync.reopen_claimed_session("sid", profile="work") is True
    assert rows["sid"]["ended_at"] is None and ("reopen", "sid") in calls
    # Later turns of the same continuation find the row open and do nothing.
    assert state_sync.reopen_claimed_session("sid", profile="work") is False

    assert state_sync.end_reopened_session("sid") is True
    assert rows["sid"]["end_reason"] == "lru_evict" and ("end", "sid", "lru_evict") in calls
    assert set(profiles) == {"work"}  # the row's own profile, also at eviction
    # Ended once per reopen: a second eviction of the same id writes nothing.
    assert state_sync.end_reopened_session("sid") is False
    assert calls.count(("end", "sid", "lru_evict")) == 1


@pytest.mark.parametrize("row", [
    _row("webui"),                                    # WebUI-owned row: not managed here
    _row("local", ended_at=None, end_reason=None),    # already open
    _row("local", end_reason="compression"),          # sealed compression parent
    _row("local", end_reason="session_reset"),        # deliberate boundary
    _row("cli", end_reason="new_session"),
    _row("local", end_reason="adopted_by_profile"),
    _row("local", end_reason=None),                   # unknown end
])
def test_non_reopenable_rows_are_left_untouched(fake_store, row):
    rows, calls, _ = fake_store
    rows["sid"] = dict(row)
    assert state_sync.reopen_claimed_session("sid") is False
    assert rows["sid"] == row
    assert not [c for c in calls if c[0] in {"reopen", "end"}]
    assert state_sync.end_reopened_session("sid") is False


def test_missing_row_and_unreopened_eviction_write_nothing(fake_store):
    _, calls, _ = fake_store
    assert state_sync.reopen_claimed_session("missing") is False
    assert state_sync.end_reopened_session("never-reopened") is False
    assert not [c for c in calls if c[0] in {"reopen", "end"}]


def test_eviction_leaves_a_row_its_origin_ended_again(fake_store):
    rows, calls, _ = fake_store
    rows["sid"] = _row("local")
    assert state_sync.reopen_claimed_session("sid") is True
    rows["sid"].update(ended_at=3.0, end_reason="tui_shutdown")  # Desktop took it back and closed it
    assert state_sync.end_reopened_session("sid") is False
    assert rows["sid"]["end_reason"] == "tui_shutdown"


def test_store_failures_never_raise(monkeypatch):
    class _Broken(_FakeDB):
        def get_session(self, session_id):
            raise RuntimeError("locked")

    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {"sid": ("default", None)})
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: _Broken({}, []))
    assert state_sync.reopen_claimed_session("sid") is False
    assert state_sync.end_reopened_session("sid") is False


def test_unconditional_only_store_never_reopens_or_claims(monkeypatch):
    calls = []
    db = types.SimpleNamespace(
        get_session=lambda sid: _row("local"),
        reopen_session=lambda sid: calls.append(sid),
        close=lambda: None,
    )
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: db)
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})
    assert not state_sync.reopen_claimed_session("sid")
    assert not calls and not state_sync._REOPENED_CLAIMS


@pytest.mark.parametrize("intervening", [None, "child", "compression", "session_reset", "tui_shutdown"])
def test_agent_decides_continuation_and_generation_at_reopen(monkeypatch, intervening):
    rows = {"parent": _row("local")}
    calls = []
    store = _FakeDB(rows, calls)
    observed = dict(rows["parent"])

    def reopen(sid, snapshot, **conditions):
        calls.append((sid, snapshot, conditions))
        if intervening == "child":
            rows["child"] = dict(_row("local", None, None), parent_session_id=sid)
        elif intervening:
            rows[sid].update(ended_at=3.0, end_reason=intervening)
        return store.reopen_session_if_unchanged(sid, snapshot, **conditions)

    sessions = types.SimpleNamespace(
        get=lambda sid: types.SimpleNamespace(as_session_row=lambda: dict(rows[sid])),
        reopen_if_unchanged=reopen,
    )
    bridge = state_sync._StoreStateDB(types.SimpleNamespace(sessions=sessions, close=store.close))
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: bridge)
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})
    assert state_sync.reopen_claimed_session("parent") is (intervening is None)
    assert calls[0] == ("parent", observed, {
        "allowed_end_reasons": state_sync._REOPENABLE_END_REASONS,
        "require_no_continuation": True,
    })
    assert ("parent" in state_sync._REOPENED_CLAIMS) is (intervening is None)
    if intervening == "child":
        assert rows["parent"] == observed
    elif intervening:
        assert rows["parent"] == _row("local", 3.0, intervening)


def test_real_agent_continuation_prevents_reopening_parent(tmp_path, monkeypatch):
    state = pytest.importorskip("hermes_state")
    path = tmp_path / "state.db"
    origin = state.SessionDB(path)
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: open_agent_store(path))
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})
    try:
        origin.create_session("parent", source="local")
        origin.end_session("parent", "tui_shutdown")
        origin.create_session("child", source="local", parent_session_id="parent")
        parent = origin.get_session("parent")
        child = origin.get_session("child")
        assert child["parent_session_id"] == "parent"
        assert state_sync.reopen_claimed_session("parent") is False
        assert origin.get_session("parent") == parent
        assert origin.get_session("child") == child
        assert not state_sync._REOPENED_CLAIMS
    finally:
        origin.close()


def test_real_agent_store_requires_native_conditional_reopen(tmp_path, monkeypatch):
    state = pytest.importorskip("hermes_state")
    monkeypatch.syspath_prepend(str(Path(state.__file__).parent))
    seed = state.SessionDB(tmp_path / "state.db")
    try:
        seed.create_session("claimed", source="local")
        seed.create_session("native", source="webui")
        seed.append_message("claimed", "user", "from desktop")
        seed.end_session("claimed", "tui_shutdown")
        seed.end_session("native", "tui_shutdown")
    finally:
        seed.close()
    bridge = open_agent_store(tmp_path / "state.db")
    supported = callable(getattr(bridge, "reopen_session_if_unchanged", None))
    bridge.close()
    monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: state_sync._open_state_db(tmp_path / "state.db"))
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})

    assert state_sync.reopen_claimed_session("native") is False
    if not supported:
        assert state_sync.reopen_claimed_session("claimed") is False
        assert not state_sync._REOPENED_CLAIMS
        db = open_agent_store(tmp_path / "state.db")
        try:
            row = db.get_session("claimed")
            assert row["ended_at"] is not None and row["end_reason"] == "tui_shutdown"
        finally:
            db.close()
        return

    assert state_sync.reopen_claimed_session("claimed") is True
    db = state_sync._open_state_db(tmp_path / "state.db")
    try:
        assert db.get_session("claimed")["ended_at"] is None
        assert db.get_session("native")["ended_at"] is not None
    finally:
        db.close()

    assert state_sync.end_reopened_session("claimed") is True
    db = state_sync._open_state_db(tmp_path / "state.db")
    try:
        row = db.get_session("claimed")
        assert row["ended_at"] is not None and row["end_reason"] == "lru_evict"
    finally:
        db.close()


def test_streaming_reopens_before_the_agent_writes_the_turn():
    reopen = STREAMING_SRC.index("reopen_claimed_session(session_id, profile=getattr(s, 'profile', None), agent=agent)")
    first_run = STREAMING_SRC.index("result = agent.run_conversation(**_run_conversation_kwargs)")
    assert reopen < first_run
    gate = STREAMING_SRC.rfind("if str(getattr(s, 'raw_source', None)", 0, reopen)
    assert 0 < gate and "not in ('', 'webui')" in STREAMING_SRC[gate:reopen]


def test_lru_cache_eviction_ends_a_reopened_row():
    assert STREAMING_SRC.count("end_reopened_session(") == 1
    lru_close = STREAMING_SRC.index("_close_evicted_agent_at_session_boundary(_evicted_sid, _evicted_agent)")
    end = STREAMING_SRC.index("end_reopened_session(_evicted_sid, agent=_evicted_agent)")
    assert 0 < end - lru_close < 400


@pytest.mark.parametrize("failure", ["open", "read", "write"])
def test_a_failed_end_keeps_the_claim_for_the_next_release(fake_store, monkeypatch, failure):
    rows, calls, _ = fake_store
    rows["sid"] = _row("local")
    assert state_sync.reopen_claimed_session("sid") is True
    healthy = state_sync._get_state_db

    class _Failing(_FakeDB):
        def get_session(self, session_id):
            if failure == "read":
                raise RuntimeError("database is locked")
            return super().get_session(session_id)

        def end_session(self, session_id, end_reason):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(
        state_sync, "_get_state_db",
        lambda profile=None: None if failure == "open" else _Failing(rows, calls),
    )
    assert state_sync.end_reopened_session("sid") is False
    assert rows["sid"]["ended_at"] is None and "sid" in state_sync._REOPENED_CLAIMS

    monkeypatch.setattr(state_sync, "_get_state_db", healthy)
    assert state_sync.end_reopened_session("sid") is True
    assert rows["sid"]["end_reason"] == "lru_evict" and "sid" not in state_sync._REOPENED_CLAIMS


def test_a_deleted_row_settles_the_claim(fake_store):
    rows, _, _ = fake_store
    rows["sid"] = _row("local")
    assert state_sync.reopen_claimed_session("sid") is True
    del rows["sid"]
    assert state_sync.end_reopened_session("sid") is False
    assert "sid" not in state_sync._REOPENED_CLAIMS


class _EvictAgent:
    def __init__(self):
        self._session_db = types.SimpleNamespace(close=lambda: None)


@pytest.fixture
def evict_env(monkeypatch):
    import api.config as config
    import api.session_lifecycle as lifecycle

    ended = []
    monkeypatch.setattr(state_sync, "end_reopened_session", lambda sid, agent=None: ended.append(sid) or True)
    monkeypatch.setattr(lifecycle, "has_uncommitted_work", lambda sid: False)
    with config.ACTIVE_RUNS_LOCK:
        saved_runs = dict(config.ACTIVE_RUNS)
        config.ACTIVE_RUNS.clear()
    yield config, ended
    with config.ACTIVE_RUNS_LOCK:
        config.ACTIVE_RUNS.clear()
        config.ACTIVE_RUNS.update(saved_runs)
    with config.SESSION_AGENT_CACHE_LOCK:
        config.SESSION_AGENT_CACHE.pop("claimed-evict", None)


@pytest.mark.parametrize("cached", [True, False])
def test_explicit_drop_ends_the_reopened_row(evict_env, cached):
    """Delete, clear and model switch release the session via _evict_session_agent."""
    config, ended = evict_env
    if cached:
        with config.SESSION_AGENT_CACHE_LOCK:
            config.SESSION_AGENT_CACHE["claimed-evict"] = (_EvictAgent(), "sig")
    config._evict_session_agent("claimed-evict")
    assert ended == ["claimed-evict"]


def test_explicit_drop_during_a_live_run_keeps_the_row_open(evict_env):
    config, ended = evict_env
    with config.SESSION_AGENT_CACHE_LOCK:
        config.SESSION_AGENT_CACHE["claimed-evict"] = (_EvictAgent(), "sig")
    config.register_active_run("stream-9365", session_id="claimed-evict")
    config._evict_session_agent("claimed-evict")
    assert ended == []


@pytest.mark.parametrize("reason", ["compression", "session_reset", "tui_shutdown"])
def test_intervening_end_is_preserved_and_never_claimed(tmp_path, monkeypatch, reason):
    state = pytest.importorskip("hermes_state")
    path = tmp_path / "state.db"
    origin = state.SessionDB(path)
    bridge = open_agent_store(path)
    read = bridge.get_session
    monkeypatch.setattr(state_sync, "_REOPENED_CLAIMS", {})
    try:
        origin.create_session("claimed", source="local")
        origin.end_session("claimed", "tui_shutdown")

        def read_then_replace_end(sid):
            observed = read(sid)
            origin.reopen_session(sid)
            origin.end_session(sid, reason)
            assert origin.get_session(sid)["ended_at"] != observed["ended_at"]
            return observed

        monkeypatch.setattr(bridge, "get_session", read_then_replace_end)
        monkeypatch.setattr(state_sync, "_get_state_db", lambda profile=None: bridge)
        assert state_sync.reopen_claimed_session("claimed") is False
        row = origin.get_session("claimed")
        assert row["ended_at"] is not None and row["end_reason"] == reason
        assert state_sync.end_reopened_session("claimed") is False
    finally:
        origin.close()


def test_delayed_eviction_cannot_end_a_replacement_agents_turn(fake_store):
    rows, calls, _ = fake_store
    rows["sid"] = _row("local")
    old, new = _EvictAgent(), _EvictAgent()
    assert state_sync.reopen_claimed_session("sid", agent=old)
    # During the old agent's memory commit a new turn finds the row open.
    assert not state_sync.reopen_claimed_session("sid", agent=new)
    assert not state_sync.end_reopened_session("sid", agent=old)
    assert rows["sid"]["ended_at"] is None
    assert state_sync.end_reopened_session("sid", agent=new)
    assert calls.count(("end", "sid", "lru_evict")) == 1


def test_registered_turn_blocks_eviction_before_reopen(fake_store, monkeypatch):
    import api.config as config

    rows, _, _ = fake_store
    rows["sid"] = _row("local")
    old = _EvictAgent()
    assert state_sync.reopen_claimed_session("sid", agent=old)
    monkeypatch.setitem(config.ACTIVE_RUNS, "next-turn", {"session_id": "sid"})
    assert not state_sync.end_reopened_session("sid", agent=old)
    assert rows["sid"]["ended_at"] is None


@pytest.mark.parametrize("failure", ["exception", "returned"])
def test_retry_transfers_the_claim_to_the_published_agent(worker_scene, fake_store, monkeypatch, failure):
    from api import config, streaming

    rows, calls, _ = fake_store
    rows["original"] = _row("local")
    scene = worker_scene
    scene.session.raw_source = "local"
    created = []
    scene.on_init = lambda: created.append(scene.agent)

    def run():
        if len(created) == 1:
            if failure == "exception":
                raise RuntimeError("401 unauthorized")
            scene.result = {"error": "401 unauthorized", "messages": []}
        else:
            scene.result = None

    scene.on_run = run
    monkeypatch.setattr(streaming, "_attempt_credential_self_heal", lambda *args, **kwargs: {
        "provider": "openai", "api_key": "synthetic-self-heal-fixture",
        "base_url": "http://127.0.0.1:1/v1",
    })
    scene.run()
    assert len(created) == 2 and config.SESSION_AGENT_CACHE["original"][0] is created[1]
    assert calls.count(("reopen", "original")) == 1
    assert not state_sync.end_reopened_session("original", agent=created[0])
    config._evict_session_agent("original")
    assert rows["original"]["end_reason"] == "lru_evict"
