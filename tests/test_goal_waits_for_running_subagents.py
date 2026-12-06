"""A standing goal must not continue while the session's subagents are still running."""
import sqlite3

import pytest

from api import goals


def _db(home, rows):
    conn = sqlite3.connect(home / "state.db")
    conn.execute(
        "CREATE TABLE async_delegations (delegation_id TEXT PRIMARY KEY, origin_session TEXT,"
        " parent_session_id TEXT, origin_ui_session_id TEXT, state TEXT)"
    )
    conn.executemany("INSERT INTO async_delegations VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


CONTINUE = {"should_continue": True, "continuation_prompt": "go on", "status": "active", "verdict": "continue"}


@pytest.mark.parametrize("state", ["running", "stalling", "finalizing"])
def test_continuation_is_held_while_a_subagent_runs(tmp_path, state):
    _db(tmp_path, [("d1", "k", "sid", "sid", state)])
    out = goals._hold_while_delegations_run(dict(CONTINUE), "sid", tmp_path)
    assert out["should_continue"] is False
    assert out["continuation_prompt"] is None
    assert out["verdict"] == "wait"


def test_continuation_proceeds_once_subagents_finished(tmp_path):
    _db(tmp_path, [("d1", "k", "sid", "sid", "completed"), ("d2", "k", "other", "other", "running")])
    assert goals._hold_while_delegations_run(dict(CONTINUE), "sid", tmp_path) == CONTINUE


def test_missing_state_db_never_blocks(tmp_path):
    assert goals._hold_while_delegations_run(dict(CONTINUE), "sid", tmp_path) == CONTINUE


def test_evaluate_goal_after_turn_holds_with_live_delegation(tmp_path, monkeypatch):
    _db(tmp_path, [("d1", "k", "sid", "sid", "running")])

    seen = []

    class Mgr:
        state = None

        def is_active(self):
            return True

        def evaluate_after_turn(self, last_response, **kw):
            seen.append(kw.get("active_delegations", 0))
            return dict(CONTINUE)

    monkeypatch.setattr(goals, "_manager", lambda sid, profile_home=None: Mgr())
    out = goals.evaluate_goal_after_turn("sid", "status report", profile_home=tmp_path)
    # Asserted here, not in the evaluator: production swallows evaluator exceptions.
    assert seen and seen[0] >= 1
    assert out["verdict"] == "wait"
    assert out["should_continue"] is False


def test_gather_background_state_falls_through_to_state_db_without_agent_cli(tmp_path, monkeypatch):
    """No importable hermes_cli.goals must not hide delegations recorded in state.db."""
    import sys

    _db(tmp_path, [("d1", "k", "sid", "sid", "running")])
    monkeypatch.setitem(sys.modules, "hermes_cli.goals", None)  # forces ImportError
    bg, active = goals._gather_goal_turn_background_state("sid", profile_home=tmp_path)
    assert bg is None
    assert active == 1


@pytest.mark.parametrize(
    "row",
    [
        ("d1", "sid", None, None, "running"),  # origin_session only
        ("d1", None, None, "sid", "running"),  # origin_ui_session_id only
        ("d1", None, "sid", None, "running"),  # parent_session_id only
    ],
    ids=["origin_session", "origin_ui_session_id", "parent_session_id"],
)
def test_every_ledger_session_selector_holds_the_continuation(tmp_path, row):
    """Same selectors as api.delegation_status: any one matching column is a live subagent."""
    _db(tmp_path, [row])
    assert goals._state_db_live_delegations("sid", tmp_path) == 1
    assert goals._hold_while_delegations_run(dict(CONTINUE), "sid", tmp_path)["verdict"] == "wait"


def _real_schema_db(home, rows):
    """async_delegations with the Agent's real column names (persistence/sqlite/_schema_ddl.py)."""
    conn = sqlite3.connect(home / "state.db")
    conn.execute(
        "CREATE TABLE async_delegations (delegation_id TEXT PRIMARY KEY, origin_session TEXT NOT NULL,"
        " origin_ui_session_id TEXT NOT NULL DEFAULT '', parent_session_id TEXT, state TEXT NOT NULL,"
        " dispatched_at REAL NOT NULL, completed_at REAL, updated_at REAL NOT NULL,"
        " delivery_state TEXT NOT NULL DEFAULT 'pending', origin_session_id TEXT NOT NULL DEFAULT '')"
    )
    conn.executemany(
        "INSERT INTO async_delegations (delegation_id, origin_session, origin_ui_session_id,"
        " parent_session_id, state, dispatched_at, updated_at) VALUES (?,?,?,?,?,1,1)",
        rows,
    )
    conn.commit()
    conn.close()


def test_held_goal_resumes_when_last_completion_lands_inside_an_ordinary_turn(tmp_path, monkeypatch):
    """A held continuation is released by the next settled turn once no subagent is live."""
    sid = "sid-held-ordinary-turn"
    _real_schema_db(tmp_path, [("d1", sid, sid, sid, "running")])
    monkeypatch.setattr(goals, "_active_goal_identity", lambda *_a, **_kw: ("go", 1.0))
    held = goals._hold_while_delegations_run(
        dict(CONTINUE), sid, tmp_path, remember=True, owner="stream-judge"
    )
    assert held["verdict"] == "wait"
    started = []
    monkeypatch.setattr(goals, "has_active_goal", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )
    try:
        # Still running: an ordinary turn's teardown keeps the hold.
        goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False)
        assert started == [] and goals.peek_pending_goal_continuation_id(sid) is None
        # A Stop of another turn never releases it either.
        conn = sqlite3.connect(tmp_path / "state.db")
        conn.execute("UPDATE async_delegations SET state='completed'")
        conn.commit()
        conn.close()
        goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=True)
        assert started == []
        # The ordinary turn that folded the last completion releases it exactly once.
        goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False)
        cid = goals.peek_pending_goal_continuation_id(sid)
        assert cid and started == [(sid, "go on", cid)]
        # Later teardowns only retry that same record (admission consumes it once).
        goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False)
        assert {a[2] for a in started} == {cid}
        assert sid not in goals._HELD_GOAL_CONTINUATIONS
    finally:
        goals.clear_pending_goal_continuation(sid)


class _AdoptedState:
    goal = "go"
    created_at = 1.0
    status = "active"
    turns_used = 1
    max_turns = 20
    last_verdict = "continue"
    last_reason = "more"
    paused_reason = None
    last_turn_at = 50.0
    gates: list = []


class _AdoptedMgr:
    state = _AdoptedState()

    def is_active(self):
        return True

    def is_waiting(self):
        return False

    def next_continuation_prompt(self):
        return "go on"

    def evaluate_after_turn(self, *_a, **_kw):
        raise AssertionError("an adopted in-turn decision must not be re-judged")


@pytest.mark.parametrize("webui_owns", [True, False], ids=["webui_owned", "native_owned"])
def test_adopted_gateway_wait_saves_a_hold_only_when_webui_owns_the_turn(tmp_path, monkeypatch, webui_owns):
    """An adopted CONTINUE held for subagents keeps a turn-owned hold; a native-owned turn saves none."""
    sid = f"sid-adopted-{webui_owns}"
    _real_schema_db(tmp_path, [("d1", sid, sid, sid, "running")])
    monkeypatch.setattr(goals, "_manager", lambda *_a, **_kw: _AdoptedMgr())
    try:
        out = goals.evaluate_goal_after_turn(
            sid, "status", profile_home=tmp_path, min_evaluated_at=10.0,
            owner="stream-adopt", webui_owns_continuation=webui_owns,
        )
        assert out["verdict"] == "wait" and out["should_continue"] is False
        held = goals._HELD_GOAL_CONTINUATIONS.get(sid)
        if not webui_owns:
            assert held is None, "a native-owned turn must not gain a second dispatcher"
            return
        assert held and held["owner"] == "stream-adopt" and held["goal_identity"] == ("go", 1.0)
        started = []
        monkeypatch.setattr(goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a))
        conn = sqlite3.connect(tmp_path / "state.db")
        conn.execute("UPDATE async_delegations SET state='completed'")
        conn.commit()
        conn.close()
        # The ordinary turn that folds the last completion releases it once.
        goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False)
        cid = goals.peek_pending_goal_continuation_id(sid)
        assert cid and started == [(sid, "go on", cid)]
    finally:
        goals._HELD_GOAL_CONTINUATIONS.pop(sid, None)
        goals.clear_pending_goal_continuation(sid)
