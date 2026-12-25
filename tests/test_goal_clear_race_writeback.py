"""Greptile 4891679977: an unlocked goal write-back must never resurrect a cleared
goal or pause/overwrite a replacement goal.

evaluate_goal_after_turn loads its manager outside the per-session lock that
/goal clear|pause|resume hold, then writes back cached state: the adopted
over-budget pause and the post-judge save of a fresh evaluation. Both must
re-read the live goal under that lock and write only over the same active goal.
"""

from __future__ import annotations

import json
import sys
import time
import types
from dataclasses import asdict, dataclass, field

import pytest

from api import goals as webui_goals

SID = "sid-race"


@dataclass
class _FakeGoalState:
    goal: str = "ship it"
    status: str = "active"
    turns_used: int = 0
    max_turns: int = 20
    created_at: float = 1000.0
    last_turn_at: float = 0.0
    last_verdict: str = ""
    last_reason: str = ""
    paused_reason: str | None = None
    gates: list = field(default_factory=list)
    contract: object = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "_FakeGoalState":
        return cls(**json.loads(raw))


class _FakeDB:
    def __init__(self):
        self.meta = {}

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value


@pytest.fixture
def legacy_env(monkeypatch, tmp_path):
    db = _FakeDB()
    monkeypatch.setattr(webui_goals, "GoalState", _FakeGoalState)
    monkeypatch.setattr(webui_goals, "_profile_db", lambda _home: db)
    built = []

    def _mgr(sid, *, profile_home=None):
        m = webui_goals._LegacyProfileGoalManager(sid, profile_home=tmp_path)
        built.append(m)
        return m

    monkeypatch.setattr(webui_goals, "_manager", _mgr)
    monkeypatch.setattr(webui_goals, "_hold_while_delegations_run", lambda d, *a, **k: d)
    return db, built


def _put(db, state):
    db.meta[webui_goals._meta_key(SID)] = state.to_json()


def _row(db):
    raw = db.meta.get(webui_goals._meta_key(SID))
    return None if raw is None else _FakeGoalState.from_json(raw)


def _concurrent_change(db, change):
    if change == "clear":
        cur = _row(db)
        cur.status = "cleared"
        _put(db, cur)
    else:  # replacement goal set by /goal <text>
        _put(db, _FakeGoalState(goal="new goal", created_at=2000.0))


@pytest.mark.parametrize("change", ["clear", "replace"])
def test_adopted_over_budget_pause_never_touches_a_cleared_or_replaced_goal(legacy_env, change):
    db, built = legacy_env
    now = time.time()
    _put(db, _FakeGoalState(turns_used=25, max_turns=20, last_turn_at=now, last_verdict="wait"))
    real_manager = webui_goals._manager

    def _manager_then_change(sid, *, profile_home=None):
        m = real_manager(sid, profile_home=profile_home)
        if len(built) == 1:  # the change lands right after the unlocked load
            _concurrent_change(db, change)
        return m

    webui_goals._manager = _manager_then_change
    try:
        decision = webui_goals.evaluate_goal_after_turn(
            SID, "r", profile_home="/x", min_evaluated_at=now - 1, owner="s1"
        )
    finally:
        webui_goals._manager = real_manager
    row = _row(db)
    if change == "clear":
        assert row.status == "cleared", "stale budget pause resurrected a cleared goal"
    else:
        assert (row.goal, row.status) == ("new goal", "active"), "paused the replacement goal"
    assert decision["should_continue"] is False
    assert decision["status"] != "paused"


def test_adopted_over_budget_pause_still_pauses_the_same_goal(legacy_env):
    db, _built = legacy_env
    now = time.time()
    _put(db, _FakeGoalState(turns_used=25, max_turns=20, last_turn_at=now, last_verdict="wait"))
    decision = webui_goals.evaluate_goal_after_turn(SID, "r", profile_home="/x", min_evaluated_at=now - 1)
    assert decision["status"] == "paused" and decision["should_continue"] is False
    assert _row(db).paused_reason == "turn budget exhausted (25/20)"


@pytest.mark.parametrize("change", ["clear", "replace"])
def test_legacy_judge_writeback_never_resurrects_cleared_or_overwrites_replacement(
    legacy_env, monkeypatch, change
):
    db, _built = legacy_env
    _put(db, _FakeGoalState())

    def _judge(goal, response, **_kw):
        _concurrent_change(db, change)  # /goal clear or /goal <text> lands mid-judge
        return "continue", "more"

    monkeypatch.setattr(webui_goals, "judge_goal", _judge)
    decision = webui_goals.evaluate_goal_after_turn(SID, "r", profile_home="/x", owner="s1")
    row = _row(db)
    if change == "clear":
        assert row.status == "cleared"
    else:
        assert (row.goal, row.status, row.turns_used) == ("new goal", "active", 0)
    assert decision["should_continue"] is False
    assert decision["continuation_prompt"] is None


def test_legacy_judge_writeback_still_saves_the_same_goal(legacy_env, monkeypatch):
    db, _built = legacy_env
    _put(db, _FakeGoalState())
    monkeypatch.setattr(webui_goals, "judge_goal", lambda *a, **k: ("continue", "more"))
    decision = webui_goals.evaluate_goal_after_turn(SID, "r", profile_home="/x")
    assert decision["should_continue"] is True
    assert _row(db).turns_used == 1


class _NativeLike:
    """Native-shaped manager: caches state at load, writes it back whole in ``_save``."""

    holder: dict = {}
    on_judge = None

    def __init__(self, session_id, default_max_turns=20):
        self.session_id = session_id
        raw = self.holder.get("row")
        self._state = None if raw is None else _FakeGoalState.from_json(raw)

    @property
    def state(self):
        return self._state

    def is_active(self):
        return self._state is not None and self._state.status == "active"

    def _save(self):
        self.holder["row"] = self._state.to_json()
        return self._state

    def evaluate_after_turn(self, last_response, *, user_initiated=True):
        self._state.turns_used += 1
        type(self).on_judge()
        self._save()
        return {"status": "active", "should_continue": True, "continuation_prompt": "go",
                "verdict": "continue", "reason": "more", "message": "m"}


@pytest.mark.parametrize("change", ["clear", "replace"])
def test_native_judge_writeback_never_resurrects_cleared_or_overwrites_replacement(
    monkeypatch, change
):
    holder = {"row": _FakeGoalState().to_json()}
    _NativeLike.holder = holder

    def _on_judge():
        if change == "clear":
            st = _FakeGoalState.from_json(holder["row"])
            st.status = "cleared"
        else:
            st = _FakeGoalState(goal="new goal", created_at=2000.0)
        holder["row"] = st.to_json()

    _NativeLike.on_judge = staticmethod(_on_judge)
    fake_mod = types.ModuleType("hermes_cli.goals")
    fake_mod.load_goal = lambda sid: _FakeGoalState.from_json(holder["row"]) if holder.get("row") else None
    monkeypatch.setitem(sys.modules, "hermes_cli.goals", fake_mod)
    monkeypatch.setattr(webui_goals, "_manager", lambda sid, profile_home=None: _NativeLike(sid))
    monkeypatch.setattr(webui_goals, "_hold_while_delegations_run", lambda d, *a, **k: d)
    decision = webui_goals.evaluate_goal_after_turn(SID, "r")
    row = _FakeGoalState.from_json(holder["row"])
    if change == "clear":
        assert row.status == "cleared"
    else:
        assert (row.goal, row.turns_used) == ("new goal", 0)
    assert decision["should_continue"] is False
    assert "_save" not in vars(_NativeLike(SID))


def test_native_judge_writeback_still_saves_the_same_goal(monkeypatch):
    holder = {"row": _FakeGoalState().to_json()}
    _NativeLike.holder = holder
    _NativeLike.on_judge = staticmethod(lambda: None)
    fake_mod = types.ModuleType("hermes_cli.goals")
    fake_mod.load_goal = lambda sid: _FakeGoalState.from_json(holder["row"])
    monkeypatch.setitem(sys.modules, "hermes_cli.goals", fake_mod)
    monkeypatch.setattr(webui_goals, "_manager", lambda sid, profile_home=None: _NativeLike(sid))
    monkeypatch.setattr(webui_goals, "_hold_while_delegations_run", lambda d, *a, **k: d)
    decision = webui_goals.evaluate_goal_after_turn(SID, "r")
    assert decision["should_continue"] is True
    assert _FakeGoalState.from_json(holder["row"]).turns_used == 1


@pytest.mark.parametrize("change", ["clear", "replace"])
def test_real_native_goal_manager_judge_writeback_respects_clear_and_replace(
    monkeypatch, tmp_path, change
):
    """Same race against the real Agent GoalManager (skipped without hermes-agent)."""
    native = pytest.importorskip("hermes_cli.goals")
    pytest.importorskip("hermes_state")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sid = f"sid-real-{change}"
    native.GoalManager(sid).set("ship it")

    def _judge(*_a, **_k):
        if change == "clear":
            native.clear_goal(sid)
        else:
            native.GoalManager(sid).set("new goal")
        return "continue", "more", False, None, False

    monkeypatch.setattr(native, "judge_goal", _judge)
    monkeypatch.setattr(webui_goals, "_manager", lambda s, profile_home=None: native.GoalManager(s))
    monkeypatch.setattr(webui_goals, "_hold_while_delegations_run", lambda d, *a, **k: d)
    decision = webui_goals.evaluate_goal_after_turn(sid, "r")
    row = native.load_goal(sid)
    if change == "clear":
        assert row is None or row.status == "cleared", "judge write-back resurrected a cleared goal"
    else:
        assert (row.goal, row.status, row.turns_used) == ("new goal", "active", 0)
    assert decision["should_continue"] is False
