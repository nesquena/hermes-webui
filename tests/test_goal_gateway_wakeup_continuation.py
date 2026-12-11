"""Regression tests for /goal continuation across Gateway turns, subagent wakeups, and resume."""

from __future__ import annotations

from collections import OrderedDict
from types import SimpleNamespace

import pytest

from api import gateway_chat, goals as webui_goals, models, routes
from api.config import PENDING_GOAL_CONTINUATION, STREAMS, create_stream_channel
from api.models import new_session


@pytest.fixture(autouse=True)
def _clean_continuation_state():
    """No test may leak a pending record or a grace timer into the next."""
    yield
    from api.config import PENDING_GOAL_CONTINUATION_PROMPTS

    for sid in set(PENDING_GOAL_CONTINUATION) | set(PENDING_GOAL_CONTINUATION_PROMPTS):
        webui_goals.clear_pending_goal_continuation(sid)


@pytest.mark.parametrize("wakeup_source", ["process_wakeup", "delegation_wakeup"])
def test_start_session_turn_marks_wakeup_goal_related_when_goal_active(
    monkeypatch, tmp_path, wakeup_source
):
    """A subagent/process wakeup on a session with an active goal must run with goal_related=True."""
    session = SimpleNamespace(
        session_id="sid-wakeup-goal",
        profile="deepseek",
        workspace=str(tmp_path),
        model="gpt-5.5",
        model_provider="openai-codex",
        process_wakeup_pause=None,
        save=lambda **_kw: None,
    )
    PENDING_GOAL_CONTINUATION.discard(session.session_id)

    monkeypatch.setattr(routes, "get_session", lambda _sid: session)
    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", lambda _s, _w: str(tmp_path))
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda _s, _p: ("openai-codex", "gpt-5.5", {}))
    monkeypatch.setattr(
        routes,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **_kw: (model, provider, False),
    )
    monkeypatch.setattr(routes, "clear_process_wakeup_pause_if_model_changed", lambda *_a, **_kw: False)
    monkeypatch.setattr(routes, "process_wakeup_pause_matches", lambda *_a, **_kw: False)
    monkeypatch.setattr(routes, "suppress_process_wakeup_for_provider_pause", lambda *_a, **_kw: None)
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda sid, **_kw: sid == "sid-wakeup-goal")

    captured = {}

    def fake_start_run(s, **kwargs):
        captured.update(kwargs)
        return {"stream_id": "wakeup-stream", "session_id": s.session_id, "_status": 200}

    monkeypatch.setattr(routes, "_start_run", fake_start_run)

    resp = routes.start_session_turn(
        session.session_id,
        "[IMPORTANT: A delegated subagent finished.]",
        source=wakeup_source,
    )
    assert resp["_status"] == 200
    assert captured["source"] == wakeup_source
    assert captured["goal_related"] is True


def _goal_command_env(monkeypatch, tmp_path, session_id):
    class FakeState:
        goal = "replace helpers with native code"
        status = "active"
        turns_used = 0
        max_turns = 100
        last_verdict = None
        last_reason = None
        paused_reason = None

    holder = {"state": FakeState()}

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id

        @property
        def state(self):
            return holder["state"]

        def is_active(self):
            return holder["state"] is not None and holder["state"].status == "active"

        def has_goal(self):
            return holder["state"] is not None

        def resume(self, reset_budget=True):
            holder["state"].status = "active"
            return holder["state"]

        def pause(self, reason="user-paused"):
            holder["state"].status = "paused"
            holder["state"].paused_reason = reason
            return holder["state"]

        def clear(self):
            holder["state"] = None

        def next_continuation_prompt(self):
            st = holder["state"]
            if st is None or st.status != "active":
                return None
            return f"[Continuing toward your standing goal]\nGoal: {st.goal}"

    session = SimpleNamespace(
        session_id=session_id,
        profile="deepseek",
        workspace=str(tmp_path),
        model="gpt-5.5",
        model_provider="openai-codex",
        active_stream_id=None,
    )
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda _sid: session)
    monkeypatch.setattr(routes, "j", lambda _h, payload, status=200, **_kw: {"status": status, "payload": payload})
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda ws, **_kw: ws)
    monkeypatch.setattr(routes, "_read_profile_model_config", lambda _s, _p: ("openai-codex", "gpt-5.5", {}))
    monkeypatch.setattr(
        routes,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **_kw: (model, provider, False),
    )
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    kickoffs = []

    def fake_start_run(s, **kwargs):
        kickoffs.append(kwargs)
        return {"stream_id": "resume-kickoff", "session_id": s.session_id, "_status": 200}

    monkeypatch.setattr(routes, "_start_run", fake_start_run)
    return session, holder, kickoffs


def test_goal_pause_resume_keep_record_and_clear_retires_it(monkeypatch, tmp_path):
    """Pause keeps the pending record, resume keeps it, clear retires it."""
    session, _holder, kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-goal-resume")
    webui_goals.clear_pending_goal_continuation(session.session_id)
    cid = webui_goals.register_pending_goal_continuation(session.session_id, "continue the goal")
    assert routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "pause"})["status"] == 200
    assert webui_goals.peek_pending_goal_continuation_id(session.session_id) == cid
    assert routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "resume"})["status"] == 200
    assert webui_goals.peek_pending_goal_continuation_id(session.session_id) == cid
    assert kickoffs == [], "resume must not double-arm when a record is pending"
    receipt = webui_goals.consume_pending_goal_continuation(session.session_id, cid)
    assert isinstance(receipt, dict) and receipt["continuation_id"] == cid
    assert webui_goals.restore_pending_goal_continuation(session.session_id, receipt)
    assert routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "clear"})["status"] == 200
    assert webui_goals.peek_pending_goal_continuation_id(session.session_id) is None
    assert session.session_id not in PENDING_GOAL_CONTINUATION


def test_goal_resume_without_pending_record_kicks_off_goal_related_turn(monkeypatch, tmp_path):
    """Resume with no pending record re-arms the loop with a goal-related kickoff."""
    session, holder, kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-goal-resume-kick")
    webui_goals.clear_pending_goal_continuation(session.session_id)
    holder["state"].status = "paused"
    res = routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "resume"})
    assert res["status"] == 200
    assert res["payload"]["stream_id"] == "resume-kickoff"
    assert len(kickoffs) == 1
    assert kickoffs[0]["goal_related"] is True
    assert "replace helpers with native code" in kickoffs[0]["msg"]
    # The kickoff is a registered goal_wakeup record that admission consumes.
    assert kickoffs[0]["source"] == "goal_wakeup"
    assert kickoffs[0]["goal_continuation_id"] == webui_goals.peek_pending_goal_continuation_id(
        session.session_id
    )


def test_evaluate_goal_after_turn_forwards_background_processes_and_active_delegations(
    monkeypatch, tmp_path
):
    """evaluate_goal_after_turn passes live background_processes and active_delegations to the manager."""
    captured = {}

    class FakeState:
        goal = "ship all waves"
        status = "active"
        turns_used = 1
        max_turns = 20
        last_turn_at = 0.0

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.state = FakeState()

        def is_active(self):
            return True

        def evaluate_after_turn(
            self,
            last_response,
            *,
            user_initiated=True,
            background_processes=None,
            active_delegations=0,
        ):
            captured["last_response"] = last_response
            captured["user_initiated"] = user_initiated
            captured["background_processes"] = background_processes
            captured["active_delegations"] = active_delegations
            return {
                "status": "active",
                "should_continue": False,
                "continuation_prompt": None,
                "verdict": "wait",
                "reason": "waiting on 16 subagents",
                "message": "⏳ Goal parked (judge) — waiting on 300s: waiting on 16 subagents",
            }

    monkeypatch.setattr(webui_goals, "_manager", lambda _sid, **_kw: FakeGoalManager(_sid))
    monkeypatch.setattr(
        webui_goals,
        "_gather_goal_turn_background_state",
        lambda _sid, **_kw: ([{"session_id": "proc_1", "status": "running"}], 16),
    )

    decision = webui_goals.evaluate_goal_after_turn(
        "sid-deleg",
        "Spawned 16 subagents; ending turn.",
        user_initiated=True,
        profile_home=tmp_path,
    )
    assert captured == {
        "last_response": "Spawned 16 subagents; ending turn.",
        "user_initiated": True,
        "background_processes": [{"session_id": "proc_1", "status": "running"}],
        "active_delegations": 16,
    }
    assert decision["verdict"] == "wait"
    assert decision["should_continue"] is False


def _isolated_sessions(tmp_path, monkeypatch):
    """Point the session store at *tmp_path* so tests cannot share state."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())


def _gateway_response(monkeypatch):
    """Fake Gateway SSE response for one turn."""

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"turn done"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://gateway.local")
    monkeypatch.setattr(
        gateway_chat.urllib.request, "urlopen", lambda req, timeout=0: FakeResponse()
    )


def _gateway_in_turn_goal_env(tmp_path, monkeypatch, *, stream_id):
    """Session with a fake native manager that already evaluated this turn's goal."""
    _isolated_sessions(tmp_path, monkeypatch)
    _gateway_response(monkeypatch)

    import time as _time

    eval_calls = []

    class FakeState:
        goal = "remove all replaceable helpers"
        status = "active"
        turns_used = 1
        max_turns = 100
        last_verdict = "continue"
        last_reason = "Go fell only 2.4%; another wave is needed."
        paused_reason = None
        last_turn_at = _time.time() + 60.0

    class FakeMgr:
        def __init__(self):
            self.state = FakeState()

        def is_active(self):
            return True

        def is_waiting(self):
            return False

        def next_continuation_prompt(self):
            return f"[Continuing toward your standing goal]\nGoal: {self.state.goal}"

        def evaluate_after_turn(self, *_a, **_kw):
            eval_calls.append(True)
            raise AssertionError("mgr.evaluate_after_turn must not be called a second time")

    fake_mgr = FakeMgr()
    (tmp_path / "state.db").write_bytes(b"sqlite")
    monkeypatch.setattr(webui_goals, "_NativeGoalManager", FakeMgr)
    monkeypatch.setattr(webui_goals, "GoalManager", FakeMgr)
    monkeypatch.setattr(webui_goals, "_manager", lambda _sid, **_kw: fake_mgr)
    monkeypatch.setattr("api.profiles.get_hermes_home_for_profile", lambda _p: tmp_path)

    s = new_session()
    s.active_stream_id = stream_id
    s.pending_user_message = "continue - subagents have finished"
    s.pending_attachments = []
    s.pending_started_at = 123
    s.save()
    channel = create_stream_channel()
    STREAMS[stream_id] = channel
    PENDING_GOAL_CONTINUATION.discard(s.session_id)
    return s, channel, fake_mgr, eval_calls


def test_gateway_worker_adopts_in_turn_gateway_goal_evaluation_without_double_judging(
    tmp_path, monkeypatch
):
    """An in-turn Gateway evaluation is adopted once, without a second judge call."""
    stream_id = "stream-gateway-in-turn-goal"
    s, channel, fake_mgr, eval_calls = _gateway_in_turn_goal_env(
        tmp_path, monkeypatch, stream_id=stream_id
    )
    subscriber = channel.subscribe()

    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "continue - subagents have finished",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=False,
    )

    events = []
    while not subscriber.empty():
        events.append(subscriber.get_nowait())
    event_names = [item[0] for item in events]
    assert eval_calls == []
    assert fake_mgr.state.turns_used == 1
    assert "goal" in event_names
    # The Agent's own hook dispatched it; a WebUI dispatch would be a second.
    assert "goal_continue" not in event_names
    assert s.session_id not in PENDING_GOAL_CONTINUATION
    goal_messages = [
        str(item[1].get("message") or "") for item in events if item[0] == "goal"
    ]
    assert any("1/100" in memo for memo in goal_messages), goal_messages


def test_reattached_gateway_run_adopts_goal_evaluated_before_the_restart(
    tmp_path, monkeypatch
):
    """A run reattached after a WebUI restart keeps its original turn start, so the
    Gateway's pre-restart in-turn evaluation is adopted, not judged (and counted) again."""
    stream_id = "stream-gateway-reattach-goal"
    s, channel, fake_mgr, eval_calls = _gateway_in_turn_goal_env(
        tmp_path, monkeypatch, stream_id=stream_id
    )
    import time as _time

    original_start = _time.time() - 600.0
    fake_mgr.state.last_turn_at = original_start + 30.0  # evaluated while WebUI was down
    monkeypatch.setattr(
        gateway_chat, "_await_gateway_run_result", lambda *_a, **_kw: ("turn done", {})
    )
    monkeypatch.setattr(gateway_chat, "_restore_relayed_gateway_state", lambda *_a: 0)
    subscriber = channel.subscribe()

    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "continue - subagents have finished",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
        reattach_run={"run_id": "run-1", "stream_id": stream_id, "turn_started_at": original_start},
        reattach_endpoint=("http://gateway.local", "key"),
    )

    events = []
    while not subscriber.empty():
        events.append(subscriber.get_nowait())
    assert eval_calls == []
    assert fake_mgr.state.turns_used == 1
    assert "goal" in [item[0] for item in events]


def test_reattached_turn_start_falls_back_to_pending_started_at():
    assert gateway_chat._reattached_turn_started_at(None) is None
    assert gateway_chat._reattached_turn_started_at({"run_id": "r"}) is None
    assert gateway_chat._reattached_turn_started_at({"pending_started_at": 123}) == 123.0
    assert gateway_chat._reattached_turn_started_at(
        {"turn_started_at": 456.5, "pending_started_at": 123}
    ) == 456.5


def test_gateway_turn_with_native_hook_and_goal_related_false_launches_nothing(
    tmp_path, monkeypatch
):
    """An Agent-owned in-turn decision launches nothing from the WebUI."""
    stream_id = "stream-gateway-native-owned"
    s, channel, fake_mgr, eval_calls = _gateway_in_turn_goal_env(
        tmp_path, monkeypatch, stream_id=stream_id
    )

    launches = []
    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *a, **kw: launches.append(("detached", a, kw)) or {"_status": 200},
    )
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda *a, **kw: launches.append(("handoff", a, kw)),
    )

    # No SSE subscriber: the detached branch is the only WebUI dispatcher.
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "continue - subagents have finished",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=False,
    )
    assert launches == []
    assert eval_calls == []
    assert fake_mgr.state.turns_used == 1
    assert s.session_id not in PENDING_GOAL_CONTINUATION
    late = channel.subscribe()
    replayed = []
    while not late.empty():
        replayed.append(late.get_nowait()[0])
    assert "goal_continue" not in replayed


def test_gateway_worker_starts_detached_goal_continuation_when_no_sse_subscriber(
    tmp_path, monkeypatch
):
    """When goal_continue fires on a stream with 0 SSE subscribers, teardown starts the next turn server-side."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"wakeup handled"}}]}\n\n'
            yield b"data: [DONE]\n\n"

    monkeypatch.setenv("HERMES_WEBUI_GATEWAY_BASE_URL", "http://gateway.local")
    monkeypatch.setattr(gateway_chat.urllib.request, "urlopen", lambda req, timeout=0: FakeResponse())
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        webui_goals,
        "evaluate_goal_after_turn",
        lambda *_a, **_kw: {
            "status": "active",
            "should_continue": True,
            "continuation_prompt": "[Continuing toward your standing goal]\nGoal: finish wave 4",
            "message": "↻ Continuing toward goal (2/100): spawn wave 4",
            "message_key": "goal_continuing",
            "message_args": [2, 100, "spawn wave 4"],
        },
    )

    import threading as _threading

    detached_done = _threading.Event()
    detached_calls = []

    def fake_start_session_turn(sid, prompt, *, source="process_wakeup", goal_continuation_id="", **_kw):
        detached_calls.append((sid, prompt, source, goal_continuation_id))
        detached_done.set()
        return {"_status": 200, "stream_id": "next-goal-stream", "session_id": sid}

    monkeypatch.setattr(routes, "start_session_turn", fake_start_session_turn)

    s = new_session()
    stream_id = "stream-gateway-detached-goal"
    s.active_stream_id = stream_id
    s.pending_user_message = "[IMPORTANT: A delegated subagent finished.]"
    s.pending_user_source = "process_wakeup"
    s.pending_attachments = []
    s.pending_started_at = 123
    s.save()
    # Channel has NO subscriber attached (closed tab / background session wakeup).
    channel = create_stream_channel()
    STREAMS[stream_id] = channel
    PENDING_GOAL_CONTINUATION.discard(s.session_id)

    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "[IMPORTANT: A delegated subagent finished.]",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
    )
    assert detached_done.wait(timeout=3.0), "detached goal continuation did not fire start_session_turn"
    cid = webui_goals.peek_pending_goal_continuation_id(s.session_id)
    assert cid
    assert detached_calls == [
        (s.session_id, "[Continuing toward your standing goal]\nGoal: finish wave 4", "goal_wakeup", cid)
    ]
    # Must fix 2: one dispatcher. The detached path never publishes (or
    # buffers for replay) goal_continue, so a late-attaching browser
    # cannot dispatch the same record a second time.
    late = channel.subscribe()
    replayed = []
    while not late.empty():
        replayed.append(late.get_nowait()[0])
    assert "goal_continue" not in replayed


# ── Review 5578589772: teardown must survive error/cancel exits ─────────────


@pytest.mark.parametrize("exit_kind", ["error", "cancel"])
def test_run_agent_streaming_error_or_cancel_exit_does_not_unbound_continuation(
    monkeypatch, exit_kind
):
    """An exit before the goal hook must not raise UnboundLocalError in teardown."""
    from api import streaming

    sid = f"sid-teardown-{exit_kind}"
    stream_id = f"stream-teardown-{exit_kind}"
    STREAMS[stream_id] = create_stream_channel()
    started = []
    monkeypatch.setattr(
        webui_goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )

    def _boom(*_a, **_kw):
        if exit_kind == "cancel":
            ev = streaming.CANCEL_FLAGS.get(stream_id)
            if ev is not None:
                ev.set()
            raise InterruptedError("cancelled before goal hook")
        raise RuntimeError("turn failed before goal hook")

    monkeypatch.setattr(streaming, "get_session", _boom)
    try:
        streaming._run_agent_streaming(
            session_id=sid, msg_text="hi", model="m", workspace="/tmp", stream_id=stream_id
        )
    except UnboundLocalError as exc:  # pragma: no cover - the regression
        pytest.fail(f"teardown leaked UnboundLocalError: {exc}")
    finally:
        STREAMS.pop(stream_id, None)
    assert started == []


# ── Detached continuation invariants (cancel / queued turn / profile) ───────


def _detached_env(monkeypatch, session, *, active_turn=False, isolated=False, active_profile="default"):
    from api import background_process, profiles

    webui_goals.clear_pending_goal_continuation(session.session_id)
    session.cid = webui_goals.register_pending_goal_continuation(session.session_id, "continue")
    monkeypatch.setattr(models, "get_session", lambda _sid, *a, **k: session)
    monkeypatch.setattr(background_process, "_session_has_active_turn", lambda _sid: active_turn)
    monkeypatch.setattr(profiles, "_is_isolated_profile_mode", lambda: isolated)
    monkeypatch.setattr(profiles, "get_active_profile_name", lambda: active_profile)
    homes = []
    monkeypatch.setattr(
        profiles, "get_hermes_home_for_profile", lambda name: homes.append(name) or f"/homes/{name}"
    )
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda _sid, **kw: kw.get("profile_home") is not None)
    return homes


def _sess(**kw):
    base = dict(session_id="sid-detached", profile="alice", messages=[], pending_user_message=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_detached_continuation_allowed_resolves_owning_profile(monkeypatch):
    s = _sess()
    homes = _detached_env(monkeypatch, s)
    assert webui_goals.detached_goal_continuation_skip_reason(s.session_id, s.cid) == ""
    assert homes == ["alice"]
    assert webui_goals.detached_goal_continuation_skip_reason(s.session_id, "0" * 32) == "not_pending"


@pytest.mark.parametrize(
    "case, expected",
    [
        ("not_pending", "not_pending"),
        ("cancel_marker", "cancelled"),
        ("queued_message", "turn_pending"),
        ("active_turn", "turn_active"),
        ("foreign_profile", "foreign_profile"),
        ("goal_inactive", "goal_inactive"),
    ],
)


def test_detached_continuation_skip_reasons(monkeypatch, case, expected):
    s = _sess()
    kw = {}
    if case == "cancel_marker":
        s.messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "*Task cancelled.*"},
        ]
    elif case == "queued_message":
        s.pending_user_message = "user typed next"
    elif case == "active_turn":
        kw["active_turn"] = True
    elif case == "foreign_profile":
        kw.update(isolated=True, active_profile="bob")
    _detached_env(monkeypatch, s, **kw)
    if case == "not_pending":
        webui_goals.clear_pending_goal_continuation(s.session_id)
    if case == "goal_inactive":
        monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: False)
    assert webui_goals.detached_goal_continuation_skip_reason(s.session_id, s.cid) == expected


def test_detached_continuation_on_sealed_parent_starts_no_turn_and_drops_record(monkeypatch):
    import threading

    from api import compression_continuation

    s = _sess()
    _detached_env(monkeypatch, s)
    monkeypatch.setattr(compression_continuation, "durable_compression_continuation", lambda _s: (True, "tip-sid"))
    assert webui_goals.detached_goal_continuation_skip_reason(s.session_id, s.cid) == "sealed_parent"
    started = []
    monkeypatch.setattr(routes, "start_session_turn", lambda *a, **k: started.append(a))
    threads = []
    real_thread = threading.Thread

    def _thread(*a, **k):
        t = real_thread(*a, **k)
        threads.append(t)
        return t

    monkeypatch.setattr(webui_goals.threading, "Thread", _thread)
    webui_goals.start_detached_goal_continuation(s.session_id, "continue", s.cid)
    for t in threads:
        t.join(5)
    assert started == []
    assert not webui_goals.pending_goal_continuation_matches(s.session_id, s.cid)


def test_start_detached_goal_continuation_does_not_start_when_skipped(monkeypatch):
    import threading

    started = []
    monkeypatch.setattr(routes, "start_session_turn", lambda *a, **k: started.append(a))
    monkeypatch.setattr(webui_goals, "detached_goal_continuation_skip_reason", lambda _sid, _cid, **_kw: "cancelled")
    threads = []
    real_thread = threading.Thread

    def _thread(*a, **k):
        t = real_thread(*a, **k)
        threads.append(t)
        return t

    monkeypatch.setattr(webui_goals.threading, "Thread", _thread)
    cid = "a" * 32
    webui_goals.start_detached_goal_continuation("sid-x", "continue", cid)
    for t in threads:
        t.join(5)
    assert started == []

    monkeypatch.setattr(routes, "start_session_turn", lambda *a, **k: started.append((a, k)))
    monkeypatch.setattr(webui_goals, "detached_goal_continuation_skip_reason", lambda _sid, _cid, **_kw: "")
    webui_goals.start_detached_goal_continuation("sid-x", "continue", cid)
    for t in threads:
        t.join(5)
    assert started == [(("sid-x", "continue"), {"source": "goal_wakeup", "goal_continuation_id": cid, "goal_explicit_resume": False})]


# ── Review 5593825504: regression table ─────────────────────────────────────


class _EvalState:
    goal = "ship the feature"
    status = "active"
    turns_used = 2
    max_turns = 20
    last_verdict = "continue"
    last_reason = "more work"
    paused_reason = None
    gates: list = []


class _EvalMgr:
    def __init__(self, state, *, waiting=False):
        self.state = state
        self._waiting = waiting

    def is_active(self):
        return self.state is not None and self.state.status == "active"

    def is_waiting(self):
        return self._waiting

    def _waiting_decision(self, _state):
        return {"status": "active", "should_continue": False, "continuation_prompt": None,
                "verdict": "waiting", "reason": "r", "message": "⏳ parked"}

    def next_continuation_prompt(self):
        return f"[Continuing toward your standing goal]\nGoal: {self.state.goal}" if self.is_active() else None

    def pause(self, reason="user-paused"):
        self.state.status = "paused"
        self.state.paused_reason = reason
        return self.state


@pytest.mark.parametrize("verdict", ["wait", "continue"])
def test_in_turn_adoption_pauses_a_goal_past_its_turn_budget(verdict):
    """A native WAIT parks without a budget check, so the adopted decision must pause at max_turns."""
    st = _EvalState()
    st.turns_used, st.max_turns, st.last_verdict = 156, 100, verdict
    decision = webui_goals._decision_from_evaluated_state(_EvalMgr(st, waiting=False), st)
    assert decision is not None
    assert decision["should_continue"] is False
    assert decision["continuation_prompt"] is None
    assert decision["status"] == "paused"
    assert st.status == "paused"
    assert st.paused_reason == "turn budget exhausted (156/100)"
    under = _EvalState()
    under.turns_used, under.max_turns, under.last_verdict = 99, 100, verdict
    under_decision = webui_goals._decision_from_evaluated_state(_EvalMgr(under), under)
    assert under_decision is not None and under_decision["should_continue"] is True


@pytest.mark.parametrize("status", ["cleared", "", "bogus"])
def test_in_turn_adoption_never_continues_a_cleared_or_unknown_goal(status):
    """A cleared or unknown goal status never continues the loop."""
    st = _EvalState()
    st.status = status
    decision = webui_goals._decision_from_evaluated_state(_EvalMgr(st), st)
    assert decision is not None
    assert decision["should_continue"] is False
    assert decision["continuation_prompt"] is None


def test_in_turn_adoption_uses_live_wait_state_not_stale_wait_verdict():
    """A lifted wait barrier uses the live state, not the stale wait verdict."""
    st = _EvalState()
    st.last_verdict = "wait"
    decision = webui_goals._decision_from_evaluated_state(_EvalMgr(st, waiting=False), st)
    assert decision["should_continue"] is True
    parked = webui_goals._decision_from_evaluated_state(_EvalMgr(st, waiting=True), st)
    assert parked["should_continue"] is False


def test_in_turn_adoption_rebuilds_failed_quality_gate_after_resume(monkeypatch):
    """A gate failure is rebuilt into a continuation after resume."""
    monkeypatch.setattr(
        webui_goals,
        "CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE",
        "GATE {goal} $ {command} exit {exit_code} {attempt}/{max_retries}\n{output}",
    )
    st = _EvalState()
    st.last_verdict = "wait"
    st.gates = [
        SimpleNamespace(command="true", attempts=0, last_exit_code=0, max_retries=5, last_output_tail=""),
        SimpleNamespace(command="pytest -q", attempts=2, last_exit_code=1, max_retries=5,
                        last_output_tail="1 failed"),
    ]
    decision = webui_goals._decision_from_evaluated_state(_EvalMgr(st), st)
    assert decision["verdict"] == "gate_failed"
    assert decision["should_continue"] is True
    assert decision["continuation_prompt"] == "GATE ship the feature $ pytest -q exit 1 2/5\n1 failed"
    assert "attempt 2/5" in decision["message"]


def test_in_turn_adoption_declines_gate_failure_it_cannot_rebuild(monkeypatch):
    monkeypatch.setattr(webui_goals, "CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE", "")
    st = _EvalState()
    st.gates = [SimpleNamespace(command="x", attempts=1, last_exit_code=2, max_retries=5, last_output_tail="")]
    assert webui_goals._decision_from_evaluated_state(_EvalMgr(st), st) is None


@pytest.fixture
def _admission_env(tmp_path, monkeypatch):
    import api.config as config

    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", session_dir / "_index.json")
    monkeypatch.setattr(config, "SESSION_INDEX_FILE", session_dir / "_index.json", raising=False)
    monkeypatch.setattr(models, "SESSIONS", OrderedDict())
    monkeypatch.setattr(routes, "set_last_workspace", lambda *_a, **_kw: None)
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *_a, **_kw: None)
    monkeypatch.setattr(routes, "_agent_runtime_barrier_response", lambda **_kw: None)
    monkeypatch.setattr(routes, "_active_run_stream_for_session", lambda _sid: None)
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *_a, **_kw: None)
    monkeypatch.setattr(routes, "_run_gateway_chat_streaming", lambda *_a, **_kw: None)
    goal_active = {"value": True}
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: goal_active["value"])
    s = new_session(workspace=str(tmp_path), profile="default")
    webui_goals.clear_pending_goal_continuation(s.session_id)
    yield s, goal_active
    webui_goals.clear_pending_goal_continuation(s.session_id)
    if s.active_stream_id:
        STREAMS.pop(s.active_stream_id, None)
        config.STREAM_GOAL_RELATED.pop(s.active_stream_id, None)


def _admit(s, tmp_path, cid, source="goal_wakeup"):
    return routes._start_chat_stream_for_session(
        s, msg="continue the goal", attachments=[], workspace=str(tmp_path),
        model=s.model, model_provider=s.model_provider, external_runtime_owned=False,
        source=source, goal_continuation_id=cid,
    )


def test_one_record_admits_exactly_one_goal_related_launch(_admission_env, tmp_path):
    """One record admits exactly one goal-related launch."""
    import api.config as config

    s, _ = _admission_env
    cid = webui_goals.register_pending_goal_continuation(s.session_id, "continue the goal")
    resp = _admit(s, tmp_path, cid)
    assert resp.get("_status", 200) == 200, resp
    assert config.STREAM_GOAL_RELATED.get(resp["stream_id"]) is True
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None
    assert webui_goals.consume_pending_goal_continuation(s.session_id, cid) is False


@pytest.mark.parametrize("change", ["pause", "clear"])
def test_goal_wakeup_after_pause_or_clear_is_rejected_not_downgraded(_admission_env, tmp_path, change):
    """A pause or clear after the pre-flight check rejects the wakeup with 409, never downgrading it."""
    s, goal_active = _admission_env
    cid = webui_goals.register_pending_goal_continuation(s.session_id, "continue the goal")
    goal_active["value"] = False
    if change == "clear":
        webui_goals.clear_pending_goal_continuation(s.session_id)
    resp = _admit(s, tmp_path, cid)
    assert resp["_status"] == 409
    assert resp["error"] == "goal_continuation_rejected"
    assert not getattr(s, "active_stream_id", None)
    if change == "pause":
        # Pause keeps the record for the user's /goal resume (#7855).
        assert webui_goals.peek_pending_goal_continuation_id(s.session_id) == cid


def test_goal_wakeup_without_its_record_id_is_rejected(_admission_env, tmp_path):
    s, _ = _admission_env
    webui_goals.register_pending_goal_continuation(s.session_id, "continue the goal")
    resp = _admit(s, tmp_path, "b" * 32)
    assert resp["_status"] == 409
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id)


def test_rejected_goal_wakeup_start_restores_record(_admission_env, tmp_path, monkeypatch):
    """A start rejected after admission restores the record via master's receipt."""
    s, _ = _admission_env
    cid = webui_goals.register_pending_goal_continuation(s.session_id, "continue the goal")
    monkeypatch.setattr(
        routes, "create_stream_channel", lambda: (_ for _ in ()).throw(RuntimeError("rejected"))
    )
    with pytest.raises(RuntimeError):
        _admit(s, tmp_path, cid)
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) == cid


@pytest.mark.parametrize("action", ["pause", "clear"])
def test_goal_pause_and_clear_run_under_the_session_lock(monkeypatch, tmp_path, action):
    """Must fix 3: pause/clear serialize with goal_wakeup admission (same lock)."""
    from api.config import _get_session_agent_lock

    session, _holder, _k = _goal_command_env(monkeypatch, tmp_path, f"sid-lock-{action}")
    held = []
    real = webui_goals.goal_command_payload

    def spy(sid, text, **kw):
        held.append(_get_session_agent_lock(sid).locked())
        return real(sid, text, **kw)

    monkeypatch.setattr(webui_goals, "goal_command_payload", spy)
    assert routes._handle_goal_command(object(), {"session_id": session.session_id, "args": action})["status"] == 200
    assert held == [True]


# ── Review 5603344218 Must fix 2: a detached record keeps its dispatcher ────


def _capture_goal_threads(monkeypatch):
    """Capture (and join) the detached runner threads spawned by api.goals."""
    import threading as _threading

    threads = []
    real_thread = _threading.Thread

    def _thread(*a, **k):
        t = real_thread(*a, **k)
        threads.append(t)
        return t

    monkeypatch.setattr(webui_goals.threading, "Thread", _thread)

    def join_all(timeout=5.0):
        for t in list(threads):
            t.join(timeout)

    return join_all


def test_pause_after_detached_preflight_then_resume_dispatches_once(
    monkeypatch, tmp_path
):
    """A pause between preflight and admission, then resume, dispatches exactly once."""
    session, holder, kickoffs = _goal_command_env(
        monkeypatch, tmp_path, "sid-detached-paused-resume"
    )
    webui_goals.clear_pending_goal_continuation(session.session_id)
    cid = webui_goals.register_pending_goal_continuation(
        session.session_id, "continue the goal"
    )
    assert webui_goals.mark_detached_goal_continuation(session.session_id, cid)

    admitted = []

    def fake_start_session_turn(
        sid, prompt, *, source="process_wakeup", goal_continuation_id="", **_kw
    ):
        """Consume the record by ID, or reject while the goal is paused."""
        if holder["state"].status != "active":
            return {
                "_status": 409,
                "error": "goal_continuation_rejected",
                "reason": "goal_inactive",
            }
        receipt = webui_goals.consume_pending_goal_continuation(sid, goal_continuation_id)
        if not receipt:
            return {
                "_status": 409,
                "error": "goal_continuation_rejected",
                "reason": "goal_continuation_stale",
            }
        admitted.append((sid, prompt, source, goal_continuation_id))
        return {"_status": 200, "stream_id": "goal-wakeup-stream", "session_id": sid}

    monkeypatch.setattr(routes, "start_session_turn", fake_start_session_turn)
    # Real preflight with session/model/profile seams stubbed.
    from api import background_process, profiles

    monkeypatch.setattr(models, "get_session", lambda _sid, *a, **k: session)
    monkeypatch.setattr(background_process, "_session_has_active_turn", lambda _sid: False)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: str(tmp_path))
    monkeypatch.setattr(
        webui_goals,
        "has_active_goal",
        lambda _sid, **_kw: holder["state"].status == "active",
    )
    join_all = _capture_goal_threads(monkeypatch)
    try:
        # The pause lands after preflight, before admission: the wakeup is rejected.
        assert (
            routes._handle_goal_command(
                object(), {"session_id": session.session_id, "args": "pause"}
            )["status"]
            == 200
        )
        assert webui_goals.peek_pending_goal_continuation_id(session.session_id) == cid

        res = routes._handle_goal_command(
            object(), {"session_id": session.session_id, "args": "resume"}
        )
        assert res["status"] == 200
        join_all()
        assert kickoffs == [], "resume must retry the record, not start a second dispatcher"
        assert admitted == [
            (session.session_id, "continue the goal", "goal_wakeup", cid)
        ], "exactly one recoverable goal-related dispatch"
        assert webui_goals.peek_pending_goal_continuation_id(session.session_id) is None
    finally:
        join_all()
        webui_goals.clear_pending_goal_continuation(session.session_id)


@pytest.mark.parametrize("detached_owned, expected", [(True, 1), (False, 0)])
def test_gateway_teardown_retries_only_webui_owned_records(
    tmp_path, monkeypatch, detached_owned, expected
):
    """Teardown retries only WebUI-owned records, never browser-held ones."""
    stream_id = f"stream-gateway-idle-retry-{detached_owned}"
    s, channel, _fake_mgr, _eval_calls = _gateway_in_turn_goal_env(
        tmp_path, monkeypatch, stream_id=stream_id
    )
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: False)
    cid = webui_goals.register_pending_goal_continuation(
        s.session_id, "leftover continuation"
    )
    if detached_owned:
        assert webui_goals.mark_detached_goal_continuation(s.session_id, cid)

    retried = []
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda sid, prompt, cont_id, **_kw: retried.append((sid, prompt, cont_id)),
    )
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "continue - subagents have finished",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
    )
    assert len(retried) == expected
    if expected:
        assert retried == [(s.session_id, "leftover continuation", cid)]


def test_retry_detached_goal_continuation_binds_ownership_to_the_id(monkeypatch):
    """Ownership is bound to the ID, and retries reuse it so admission stays the single arbiter."""
    sid = "sid-detached-ownership"
    webui_goals.clear_pending_goal_continuation(sid)
    started = []
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda s, prompt, cont_id, **_kw: started.append((s, prompt, cont_id)),
    )
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    # Browser-owned: the browser holds that dispatch, so nothing is retried.
    assert webui_goals.retry_detached_goal_continuation(sid) is False
    assert started == []
    # A mark for another ID (consumed/replaced record) is ignored.
    assert webui_goals.mark_detached_goal_continuation(sid, "0" * 32) is False
    assert webui_goals.retry_detached_goal_continuation(sid) is False
    assert started == []
    # WebUI-owned: retried with its EXISTING ID.
    assert webui_goals.mark_detached_goal_continuation(sid, cid) is True
    assert webui_goals.retry_detached_goal_continuation(sid) is True
    assert started == [(sid, "continue the goal", cid)]
    webui_goals.clear_pending_goal_continuation(sid)
    assert webui_goals.retry_detached_goal_continuation(sid) is False


# ── Browser hand-off is a lease: the server dispatches at the deadline ─────

_LEASE_DECISION = {
    "status": "active",
    "should_continue": True,
    "continuation_prompt": "[Continuing toward your standing goal]\nGoal: remove helpers",
    "message": "Continuing toward goal (73/100)",
    "message_key": "goal_continuing",
    "message_args": [],
}


def _browser_lease_env(tmp_path, monkeypatch, *, stream_id, grace):
    """Gateway turn whose goal_continue is handed to a subscriber that never posts it back."""
    import threading as _threading

    _isolated_sessions(tmp_path, monkeypatch)
    _gateway_response(monkeypatch)
    monkeypatch.setattr(
        webui_goals, "GOAL_CONTINUATION_BROWSER_GRACE_SECONDS", grace, raising=False
    )
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        webui_goals, "evaluate_goal_after_turn", lambda *_a, **_kw: dict(_LEASE_DECISION)
    )
    from api import background_process, profiles

    monkeypatch.setattr(
        background_process, "_session_has_active_turn", lambda _sid: False
    )
    monkeypatch.setattr(
        profiles, "get_hermes_home_for_profile", lambda _name: str(tmp_path)
    )

    admitted = []
    started = _threading.Event()

    def fake_start_session_turn(
        sid, prompt, *, source="process_wakeup", goal_continuation_id="", **_kw
    ):
        """Real admission contract: consume the record by ID or reject."""
        receipt = webui_goals.consume_pending_goal_continuation(
            sid, goal_continuation_id
        )
        if not receipt:
            return {
                "_status": 409,
                "error": "goal_continuation_rejected",
                "reason": "goal_continuation_stale",
            }
        admitted.append((sid, prompt, source, goal_continuation_id))
        started.set()
        return {"_status": 200, "stream_id": "lease-fallback-stream", "session_id": sid}

    monkeypatch.setattr(routes, "start_session_turn", fake_start_session_turn)

    s = new_session()
    s.active_stream_id = stream_id
    s.pending_user_message = "[Continuing toward your standing goal]"
    s.pending_user_source = "goal_wakeup"
    s.pending_attachments = []
    s.pending_started_at = 123
    s.save()
    channel = create_stream_channel()
    STREAMS[stream_id] = channel
    PENDING_GOAL_CONTINUATION.discard(s.session_id)
    return s, channel, admitted, started


def _run_lease_turn(s, channel, tmp_path, stream_id):
    sub = channel.subscribe()
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "[Continuing toward your standing goal]",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
    )
    events = []
    while not sub.empty():
        events.append(sub.get_nowait()[0])
    return events


def test_browser_owned_continuation_falls_back_after_grace(tmp_path, monkeypatch):
    """A subscriber that never posts the continuation back must not strand the goal."""
    stream_id = "stream-lease-fallback"
    s, channel, admitted, started = _browser_lease_env(
        tmp_path, monkeypatch, stream_id=stream_id, grace=0.2
    )
    events = _run_lease_turn(s, channel, tmp_path, stream_id)
    assert "goal_continue" in events
    cid = webui_goals.peek_pending_goal_continuation_id(s.session_id)
    assert cid
    assert (
        webui_goals.pending_detached_goal_continuation(s.session_id) is None
    ), "the browser holds the first attempt"
    assert started.wait(timeout=5.0), (
        "browser-owned continuation stranded — no turn started after the grace "
        f"(pending id={webui_goals.peek_pending_goal_continuation_id(s.session_id)!r})"
    )
    assert admitted == [
        (s.session_id, _LEASE_DECISION["continuation_prompt"], "goal_wakeup", cid)
    ]
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None


def test_browser_dispatch_inside_grace_disarms_the_server_fallback(
    tmp_path, monkeypatch
):
    """A browser POST inside the grace disarms the server fallback."""
    import time as _time

    stream_id = "stream-lease-browser-wins"
    grace = 0.4
    s, channel, admitted, started = _browser_lease_env(
        tmp_path, monkeypatch, stream_id=stream_id, grace=grace
    )
    events = _run_lease_turn(s, channel, tmp_path, stream_id)
    assert "goal_continue" in events
    cid = webui_goals.peek_pending_goal_continuation_id(s.session_id)
    assert webui_goals.consume_pending_goal_continuation(s.session_id, cid)
    _time.sleep(grace + 0.4)
    assert admitted == []
    assert not started.is_set()


@pytest.mark.parametrize("change", ["pause", "clear"])
def test_goal_pause_or_clear_during_grace_never_dispatches(
    tmp_path, monkeypatch, change
):
    """A pause or clear before the deadline never dispatches."""
    import time as _time

    stream_id = f"stream-lease-{change}"
    grace = 0.4
    s, channel, admitted, started = _browser_lease_env(
        tmp_path, monkeypatch, stream_id=stream_id, grace=grace
    )
    assert "goal_continue" in _run_lease_turn(s, channel, tmp_path, stream_id)
    if change == "clear":
        webui_goals.clear_pending_goal_continuation(s.session_id)
    else:
        monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: False)
    _time.sleep(grace + 0.4)
    assert admitted == []
    assert not started.is_set()


def test_browser_lease_expires_into_one_dispatch_bound_to_its_id(monkeypatch):
    """Nothing dispatches before the deadline; exactly one dispatch after, bound to the record's ID."""
    import time as _time

    from api.config import (
        PENDING_GOAL_CONTINUATION_LOCK,
        PENDING_GOAL_CONTINUATION_PROMPTS,
    )

    sid = "sid-browser-lease-unit"
    webui_goals.clear_pending_goal_continuation(sid)
    started = []
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda s, prompt, cont_id, **_kw: started.append((s, prompt, cont_id)),
    )
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert webui_goals.hand_goal_continuation_to_browser(
        sid, cid, grace_seconds=30
    ) is True
    assert webui_goals.dispatch_browser_owned_goal_continuation(sid, cid) is False
    assert webui_goals.retry_detached_goal_continuation(sid) is False
    assert started == []
    # The deadline passes with the record still pending: the tab never sent it.
    with PENDING_GOAL_CONTINUATION_LOCK:
        PENDING_GOAL_CONTINUATION_PROMPTS[sid]["browser_grace_deadline"] = (
            _time.monotonic() - 1
        )
    assert webui_goals.dispatch_browser_owned_goal_continuation(sid, "0" * 32) is False
    assert webui_goals.retry_detached_goal_continuation(sid) is True
    assert started == [(sid, "continue the goal", cid)]
    assert webui_goals.pending_goal_continuation_record(sid)["detached_owned"] is True
    assert webui_goals.consume_pending_goal_continuation(sid, cid)
    assert webui_goals.retry_detached_goal_continuation(sid) is False


def test_late_browser_post_after_server_fallback_is_not_a_second_turn(
    _admission_env, tmp_path
):
    """A POST with an already-consumed ID is a duplicate, not a second turn."""
    s, _goal_active = _admission_env
    cid = webui_goals.register_pending_goal_continuation(
        s.session_id, "continue the goal"
    )
    # The fallback ran first and consumed the record.
    assert webui_goals.consume_pending_goal_continuation(s.session_id, cid)
    resp = _admit(s, tmp_path, cid, source="webui")
    assert resp["_status"] == 409
    assert resp["error"] == "goal_continuation_already_dispatched"
    assert not getattr(s, "active_stream_id", None)
    # A genuine user turn (no ID) is untouched by the dedupe.
    monkeypatch_resp = _admit(s, tmp_path, "", source="webui")
    assert monkeypatch_resp.get("_status", 200) == 200, monkeypatch_resp


def test_native_agent_owned_gateway_turn_arms_no_browser_lease(
    tmp_path, monkeypatch
):
    """An Agent-owned Gateway turn arms no browser lease."""
    stream_id = "stream-lease-native-owned"
    s, channel, _fake_mgr, _eval_calls = _gateway_in_turn_goal_env(
        tmp_path, monkeypatch, stream_id=stream_id
    )
    sub = channel.subscribe()
    launches = []
    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda *a, **kw: launches.append(("detached", a)) or {"_status": 200},
    )
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda *a, **kw: launches.append(("handoff", a)),
    )
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "continue - subagents have finished",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=False,
    )
    events = []
    while not sub.empty():
        events.append(sub.get_nowait()[0])
    assert "goal" in events
    assert "goal_continue" not in events
    assert launches == []
    assert s.session_id not in PENDING_GOAL_CONTINUATION
    assert s.session_id not in getattr(webui_goals, "_BROWSER_GRACE_TIMERS", {})


def test_both_dispatch_sites_hand_the_continuation_over_with_a_lease():
    """Gateway and local streaming both reach the browser lease through one shared helper."""
    from pathlib import Path

    for name in ("api/gateway_chat.py", "api/streaming.py"):
        src = Path(name).read_text()
        assert "dispatch_goal_continuation(" in src, name
        assert "hand_goal_continuation_to_browser(" not in src, name
        assert "mark_detached_goal_continuation(" not in src, name


# ── Review 5639825728: the record is the authority, the tombstone a label ───


def _wait_for(predicate, timeout=5.0, interval=0.02):
    """Bounded wait for a background dispatch (no unbounded sleeps)."""
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if predicate():
            return True
        _time.sleep(interval)
    return predicate()


def _consume_unrelated_continuations(count: int = 64) -> None:
    """Consume *count* unrelated records, evicting the bounded spent-ID cache."""
    for i in range(count):
        sid = f"sid-review-5639825728-churn-{i}"
        cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
        assert cid
        assert webui_goals.consume_pending_goal_continuation(sid, cid)


@pytest.fixture
def _lease_route_env(_admission_env, tmp_path, monkeypatch):
    """Real route admission plus a real Gateway completion; only the worker body is stubbed."""
    import threading as _threading

    from api import background_process, profiles

    s, goal_active = _admission_env
    monkeypatch.setattr(
        webui_goals, "GOAL_CONTINUATION_BROWSER_GRACE_SECONDS", 0.2, raising=False
    )
    monkeypatch.setattr(
        webui_goals, "evaluate_goal_after_turn", lambda *_a, **_kw: dict(_LEASE_DECISION)
    )
    monkeypatch.setattr(
        background_process, "_session_has_active_turn", lambda _sid: False
    )
    monkeypatch.setattr(
        profiles, "get_hermes_home_for_profile", lambda _name: str(tmp_path)
    )
    _gateway_response(monkeypatch)

    launches = []
    launch_event = _threading.Event()

    def _worker(session_id, *_a, **kw):
        # The real worker owns the stream until the turn ends; retire the claim
        # so the session is idle again for whatever POST lands next.
        session = models.get_session(session_id)
        session.active_stream_id = None
        session.pending_user_message = None
        session.pending_attachments = None
        session.pending_started_at = None
        session.pending_user_source = None
        session.save()
        launches.append(kw.get("goal_related"))
        launch_event.set()

    monkeypatch.setattr(routes, "_run_agent_streaming", _worker)
    monkeypatch.setattr(routes, "_run_gateway_chat_streaming", _worker)

    def fake_start_session_turn(
        sid, prompt, *, source="process_wakeup", goal_continuation_id="", **_kw
    ):
        """Server dispatch seam: the same session-locked admission route."""
        session = models.get_session(sid)
        return routes._start_chat_stream_for_session(
            session,
            msg=prompt,
            attachments=[],
            workspace=str(tmp_path),
            model=session.model,
            model_provider=session.model_provider,
            external_runtime_owned=False,
            source=source,
            goal_continuation_id=goal_continuation_id,
        )

    monkeypatch.setattr(routes, "start_session_turn", fake_start_session_turn)
    return s, goal_active, launches, launch_event


def _start_gateway_continuation_turn(s, channel, tmp_path, stream_id):
    """Run one Gateway turn that hands its continuation to the subscriber."""
    s.active_stream_id = stream_id
    s.pending_user_message = _LEASE_DECISION["continuation_prompt"]
    s.pending_user_source = "goal_wakeup"
    s.pending_attachments = []
    s.pending_started_at = 123
    s.save()
    sub = channel.subscribe()
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        _LEASE_DECISION["continuation_prompt"],
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
    )
    events = []
    while not sub.empty():
        events.append(sub.get_nowait()[0])
    return events


def test_stale_browser_dispatch_after_fallback_and_churn_starts_no_turn(
    _lease_route_env, tmp_path
):
    """After fallback and churn past the tombstone bound, a stale POST starts nothing."""
    import api.config as config

    s, _goal_active, launches, launch_event = _lease_route_env
    stream_id = "stream-review-5639825728-churn"
    channel = create_stream_channel()
    STREAMS[stream_id] = channel
    extra_streams = []
    try:
        events = _start_gateway_continuation_turn(s, channel, tmp_path, stream_id)
        assert "goal_continue" in events
        cid = webui_goals.peek_pending_goal_continuation_id(s.session_id)
        assert cid, "the Gateway turn handed no continuation to the browser"
        # The tab never posts it back: after the grace the server takes over.
        assert launch_event.wait(timeout=5.0), "the grace fallback never dispatched"
        assert launches == [True], launches
        assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None

        # Churn beyond the tombstone bound: the ID is no longer remembered.
        _consume_unrelated_continuations(64)
        assert not webui_goals.goal_continuation_already_dispatched(s.session_id, cid)

        # The browser's queued entry finally drains, carrying the spent token.
        resp = routes._start_chat_stream_for_session(
            s,
            msg=_LEASE_DECISION["continuation_prompt"],
            attachments=[],
            workspace=str(tmp_path),
            model=s.model,
            model_provider=s.model_provider,
            external_runtime_owned=False,
            source="webui",
            goal_continuation_id=cid,
        )
        assert resp["_status"] == 409, resp
        assert resp["error"] == "goal_continuation_stale"
        assert launches == [True], "the stale token started a second turn"

        # The genuine no-ID control in the same session is still admitted.
        control = routes._start_chat_stream_for_session(
            s,
            msg="a brand new question",
            attachments=[],
            workspace=str(tmp_path),
            model=s.model,
            model_provider=s.model_provider,
            external_runtime_owned=False,
            source="webui",
            goal_continuation_id="",
        )
        assert control.get("_status", 200) == 200, control
        extra_streams.append(control.get("stream_id"))
    finally:
        PENDING_GOAL_CONTINUATION.discard(s.session_id)
        webui_goals.clear_pending_goal_continuation(s.session_id)
        for sid in [stream_id, *extra_streams]:
            if sid:
                STREAMS.pop(sid, None)
                config.STREAM_GOAL_RELATED.pop(sid, None)


def test_launch_failure_rollback_rearms_the_browser_grace_fallback(
    _lease_route_env, tmp_path, monkeypatch
):
    """A launch failure restores the browser-grace fallback for the same ID."""
    s, _goal_active, launches, launch_event = _lease_route_env
    prompt = _LEASE_DECISION["continuation_prompt"]
    cid = webui_goals.register_pending_goal_continuation(s.session_id, prompt)
    assert webui_goals.hand_goal_continuation_to_browser(
        s.session_id, cid, grace_seconds=0.2
    )
    fail = {"value": True}
    real_create_stream_channel = routes.create_stream_channel

    def flaky_create_stream_channel():
        if fail["value"]:
            raise RuntimeError("launch failed")
        return real_create_stream_channel()

    monkeypatch.setattr(routes, "create_stream_channel", flaky_create_stream_channel)
    # The browser's POST is admitted, then the launch fails and rolls back.
    with pytest.raises(RuntimeError):
        routes._start_chat_stream_for_session(
            s,
            msg=prompt,
            attachments=[],
            workspace=str(tmp_path),
            model=s.model,
            model_provider=s.model_provider,
            external_runtime_owned=False,
            source="webui",
            goal_continuation_id=cid,
        )
    fail["value"] = False
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) == cid
    assert launch_event.wait(timeout=5.0), (
        "the rolled-back record lost its dispatch obligation"
    )
    assert launches == [True], launches
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None


def test_restore_rearms_only_the_record_it_restores(monkeypatch):
    """A restored browser-held record is re-armed; consume, clear and replacement arm nothing."""
    sid = "sid-review-5639825728-restore"
    webui_goals.clear_pending_goal_continuation(sid)
    started = []
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda s, prompt, cont_id, **_kw: started.append((s, prompt, cont_id)),
    )
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert webui_goals.hand_goal_continuation_to_browser(sid, cid, grace_seconds=30)
    receipt = webui_goals.consume_pending_goal_continuation(sid, cid)
    assert isinstance(receipt, dict)
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS
    # Successful consume negative: there is no receipt to restore.
    assert webui_goals.restore_pending_goal_continuation(sid, False) is False
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS
    # Rollback: the record's own wakeup comes back with it.
    assert webui_goals.restore_pending_goal_continuation(sid, receipt) is True
    assert sid in webui_goals._BROWSER_GRACE_TIMERS
    # Clear negative: retiring the record retires its wakeup.
    webui_goals.clear_pending_goal_continuation(sid)
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS
    # Replacement negative: a newer record wins, the stale receipt is inert.
    newer = webui_goals.register_pending_goal_continuation(sid, "continue again")
    assert webui_goals.restore_pending_goal_continuation(sid, receipt) is False
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS
    assert webui_goals.peek_pending_goal_continuation_id(sid) == newer
    assert started == []


@pytest.fixture
def _restore_env(monkeypatch):
    """Stub dispatch capture plus a short grace for the rollback tests."""
    monkeypatch.setattr(
        webui_goals, "GOAL_CONTINUATION_BROWSER_GRACE_SECONDS", 0.2, raising=False
    )
    started = []
    monkeypatch.setattr(
        webui_goals,
        "start_detached_goal_continuation",
        lambda s, prompt, cont_id, **_kw: started.append((s, prompt, cont_id)),
    )
    yield started


@pytest.mark.parametrize("mode", ["expired", "detached", "no-lease"])
def test_restore_rearms_the_dispatch_it_restores(_restore_env, mode):
    """Every rollback shape restores one automatic retry of the SAME id."""
    import time as _time

    started = _restore_env
    sid = f"sid-review-5639825728-restore-{mode}"
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert cid
    if mode == "no-lease":
        assert webui_goals.mark_detached_goal_continuation(sid, cid)
    else:
        # A live lease: consuming it cancels the timer, so the dispatch
        # below can only come from the rollback.
        assert webui_goals.hand_goal_continuation_to_browser(
            sid, cid, grace_seconds=0.2
        )
        assert sid in webui_goals._BROWSER_GRACE_TIMERS
    receipt = webui_goals.consume_pending_goal_continuation(sid, cid)
    assert isinstance(receipt, dict)
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS
    if mode == "expired":
        # The browser's POST arrived after the deadline: no extra grace.
        receipt["browser_grace_deadline"] = _time.monotonic() - 1
    elif mode == "detached":
        # The grace fallback had marked it WebUI-owned before it failed.
        receipt["detached_owned"] = True
    else:
        assert "browser_grace_deadline" not in receipt
    assert webui_goals.restore_pending_goal_continuation(sid, receipt) is True
    if mode != "expired":
        assert sid in webui_goals._BROWSER_GRACE_TIMERS
    assert _wait_for(lambda: bool(started), timeout=5.0), mode
    assert started == [(sid, "continue the goal", cid)]


@pytest.mark.parametrize("label", ["goal_continuation_stale", "goal_continuation_already_dispatched"])
def test_refused_continuation_keeps_edited_text_and_files(label):
    """Both 409 labels restore edited text and attachments, drop the token, and resend nothing."""
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    src = Path(__file__).parents[1].joinpath("static", "messages.js").read_text(encoding="utf-8")
    start = src.index("    // Refused continuation token:")
    body = src[start : src.index("      return;\n    }", start)] + "      return;\n    }"
    script = """
const calls=[];const INFLIGHT={s1:1};const activeSid='s1';
const S={session:null,messages:[]};const userMsg={};const e={status:409};const errMsg=%s;
const _failedSendDraftText='continue\\nplus my edits';const _failedSendFilesSnapshot=[{name:'user-notes.txt'}];
const _composerDraftClearPromise=Promise.resolve();
function clearInflightState(){calls.push('clearInflight')}function removeThinking(){}function setBusy(){}
function setComposerStatus(){}function showToast(){}function renderSessionList(){}
function queueSessionMessage(){calls.push('queue')}
function _restoreComposerDraftAfterFailedSend(t,f,sid,p,id){calls.push(['restore',t,f.map(x=>x.name),sid,id])}
(function(){%s})();
console.log(JSON.stringify({calls,inflight:'s1' in INFLIGHT}));
""" % (json.dumps(label), body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["inflight"] is False
    assert ["restore", "continue\nplus my edits", ["user-notes.txt"], "s1", ""] in out["calls"]
    assert "queue" not in out["calls"], "a refused continuation must never auto-resend"
    # Draft clear happens before restore, so the restore is not overwritten.
    assert out["calls"].index("clearInflight") < len(out["calls"]) - 1

@pytest.mark.parametrize("label", ["goal_continuation_stale", "goal_continuation_already_dispatched"])
def test_refused_continuation_stops_this_sessions_pollers(label):
    """send() starts approval/clarify polling before the POST; the refusal return must stop them."""
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    src = Path(__file__).parents[1].joinpath("static", "messages.js").read_text(encoding="utf-8")
    start = src.index("    // Refused continuation token:")
    body = src[start : src.index("      return;\n    }", start)] + "      return;\n    }"
    script = """
const stopped=[];const INFLIGHT={s1:1};const activeSid='s1';
const S={session:{session_id:'other'},messages:[]};const userMsg={};const e={status:409};const errMsg=%s;
const _failedSendDraftText='x';const _failedSendFilesSnapshot=[];const _composerDraftClearPromise=Promise.resolve();
function clearInflightState(){}function removeThinking(){}function setBusy(){}function setComposerStatus(){}
function showToast(){}function renderSessionList(){}function _restoreComposerDraftAfterFailedSend(){}
function stopApprovalPollingForSession(sid){stopped.push(['approval',sid])}
function stopClarifyPollingForSession(sid){stopped.push(['clarify',sid])}
(function(){%s})();
console.log(JSON.stringify(stopped));
""" % (json.dumps(label), body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert ["clarify", "s1"] in out, "refused continuation left clarify polling running"
    assert ["approval", "s1"] in out, "refused continuation left approval polling running"


@pytest.mark.parametrize("label", ["goal_continuation_stale", "goal_continuation_already_dispatched"])
def test_refused_continuation_does_not_drain_queued_followup_over_restored_draft(label):
    """Real setBusy + real rejection branch: a queued follow-up must not overwrite the restored draft."""
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    root = Path(__file__).parents[1] / "static"
    msgs = root.joinpath("messages.js").read_text(encoding="utf-8")
    ui = root.joinpath("ui.js").read_text(encoding="utf-8")
    start = msgs.index("    // Refused continuation token:")
    body = msgs[start : msgs.index("      return;\n    }", start)] + "      return;\n    }"
    set_busy = ui[ui.index("function setBusy(") : ui.index("// ── Queue chip display")]
    script = """
const INFLIGHT={s1:1};const activeSid='s1';const e={status:409};const errMsg=%s;
const _failedSendDraftText='edited text';const _failedSendFilesSnapshot=[{name:'user-notes.txt'}];
const _composerDraftClearPromise=Promise.resolve();
let _queueDrainSid=null;const sent=[];const el={value:''};
const S={busy:true,pendingFiles:[],session:{session_id:'s1',model:'m'}};
const Q=[{text:'queued followup',files:[]}];
function shiftQueuedSessionMessage(){return Q.shift()||null}function queueSessionMessage(_s,p){Q.push(p)}
const $=id=>id==='msg'?el:null;
function updateSendBtn(){}function setStatus(){}function setComposerStatus(){}function updateQueueBadge(){}
function autoResize(){}function renderTray(){}function showToast(){}function renderSessionList(){}
function clearInflightState(){}function removeThinking(){}
function send(){sent.push(el.value);el.value='';S.pendingFiles=[]}
function _restoreComposerDraftAfterFailedSend(t,f){el.value=t;S.pendingFiles=f}
%s
(function(){%s})();
setTimeout(()=>console.log(JSON.stringify({text:el.value,files:S.pendingFiles.map(x=>x.name),sent,queued:Q.map(x=>x.text),busy:S.busy})),400);
""" % (json.dumps(label), set_busy, body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["text"] == "edited text"
    assert out["files"] == ["user-notes.txt"]
    assert out["sent"] == []
    assert out["queued"] == ["queued followup"]
    assert out["busy"] is False


def test_waiting_goal_event_never_uses_the_templated_continuing_key():
    """A wait decision has no turn args, so the goal_continuing template would render 'undefined'."""
    from api.goals import goal_message_key

    wait = {"verdict": "wait", "message": "⏳ Goal waiting on 5 running subagent(s); resumes when they finish.",
            "message_key": "", "message_args": []}
    assert goal_message_key(wait) == ""
    assert goal_message_key({"message_key": "", "message_args": [3, 100, "r"]}) == "goal_continuing"
    assert goal_message_key({"message_key": "goal_done", "message_args": []}) == "goal_done"


def test_client_keeps_server_text_when_template_renders_undefined():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "static" / "messages.js").read_text()
    body = src[src.index("function _resolveGoalMessage"):][:700]
    assert "undefined" in body and "return raw" in body


@pytest.mark.parametrize("lineage", ["sealed", "raises"])
def test_goal_wakeup_admission_rejects_parent_compressed_after_preflight(
    _admission_env, tmp_path, monkeypatch, lineage
):
    """A compression committed between preflight and dispatch must not start a turn on the parent."""
    from api import compression_continuation

    s, _ = _admission_env
    cid = webui_goals.register_pending_goal_continuation(s.session_id, "continue the goal")

    def _lineage(_s):
        if lineage == "raises":
            raise RuntimeError("state.db locked")
        return True, "tip-sid"

    monkeypatch.setattr(compression_continuation, "durable_compression_continuation", _lineage)
    resp = _admit(s, tmp_path, cid)
    assert resp["_status"] == 409
    assert resp["error"] == "goal_continuation_rejected"
    assert resp["reason"] == ("sealed_parent" if lineage == "sealed" else "lineage_unknown")
    assert not getattr(s, "active_stream_id", None)
    assert not getattr(s, "pending_user_message", None)
    # Rejected before the token was consumed: the record is untouched.
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) == cid


def test_sealed_parent_retirement_leaves_visible_stopped_outcome(monkeypatch):
    """Dropping the parent's record must pause the tip's goal with a reason naming compression + child."""
    from api import compression_continuation

    s = _sess(session_id="sid-parent")
    _detached_env(monkeypatch, s)
    monkeypatch.setattr(
        compression_continuation, "durable_compression_continuation", lambda _s: (True, "sid-child")
    )
    paused = []

    class Mgr:
        def is_active(self):
            return True

        def pause(self, reason=""):
            paused.append(reason)

    managers = []
    monkeypatch.setattr(
        webui_goals, "_manager", lambda sid, profile_home=None: managers.append(sid) or Mgr()
    )
    webui_goals.retire_continuation_for_sealed_parent(s.session_id)
    assert not webui_goals.pending_goal_continuation_matches(s.session_id, s.cid)
    assert managers == ["sid-child"]
    assert len(paused) == 1
    assert "compressed" in paused[0] and "sid-parent" in paused[0] and "sid-child" in paused[0]


@pytest.mark.parametrize("has_tip", [True, False])
def test_sealed_parent_retirement_cannot_overwrite_concurrent_goal_clear(
    monkeypatch, tmp_path, has_tip
):
    """Review 5711530615: load -> is_active -> pause must be one critical section with /goal clear.

    The retirement blocks inside manager construction, so loading the manager before
    taking the lock (and only checking/pausing under it) fails as well.

    The manager caches goal state when it is loaded, so a /goal clear that lands after the
    retirement's active read must not be overwritten by a stale ``paused`` save
    (active -> cleared -> paused). Real threads and the real ``_handle_goal_command``.
    """
    import threading

    from api import compression_continuation

    target = "sid-child" if has_tip else "sid-parent"
    session, holder, _kick = _goal_command_env(monkeypatch, tmp_path, target)
    parent = _sess(session_id="sid-parent", profile="default")
    monkeypatch.setattr(models, "get_session", lambda _sid, *a, **k: parent)
    monkeypatch.setattr(
        compression_continuation,
        "durable_compression_continuation",
        lambda _s: (True, "sid-child") if has_tip else (False, None),
    )
    read_active = threading.Event()
    release = threading.Event()
    paused_reasons = []

    class CachingManager:
        """Like the native store: state is read once at load and written back whole on save."""

        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            st = holder["state"]
            self._snap = None if st is None else SimpleNamespace(**vars_of(st))
            # Block right after the load: a manager built outside the goal-control lock lets
            # the clear land here and the stale snapshot is then paused back over it.
            if self._snap is not None and threading.current_thread().name == "retirement":
                read_active.set()
                release.wait(timeout=5)

        def is_active(self):
            return self._snap is not None and self._snap.status == "active"

        def has_goal(self):
            return holder["state"] is not None

        @property
        def state(self):
            return holder["state"]

        def pause(self, reason="user-paused"):
            self._snap.status = "paused"
            self._snap.paused_reason = reason
            holder["state"] = self._snap
            paused_reasons.append(reason)

        def clear(self):
            holder["state"] = None

    def vars_of(st):
        return {k: getattr(st, k) for k in dir(st) if not k.startswith("_") and not callable(getattr(st, k))}

    monkeypatch.setattr(webui_goals, "GoalManager", CachingManager)
    retirement = threading.Thread(
        target=webui_goals.retire_continuation_for_sealed_parent,
        args=("sid-parent",),
        name="retirement",
    )
    retirement.start()
    assert read_active.wait(timeout=5), "retirement never loaded the active goal"
    clear_result = {}
    clearer = threading.Thread(
        target=lambda: clear_result.update(
            routes._handle_goal_command(object(), {"session_id": target, "args": "clear"})
        ),
        name="clearer",
    )
    clearer.start()
    clearer.join(timeout=0.5)  # fixed code: blocked on the goal-control lock; old code: done
    release.set()
    retirement.join(timeout=5)
    clearer.join(timeout=5)
    assert not retirement.is_alive() and not clearer.is_alive()
    assert clear_result["status"] == 200
    assert holder["state"] is None, "stale retirement pause resurrected a cleared goal"


# ── Greptile 4585221105: resume kickoff uses goal-checked locked admission ──


@pytest.mark.parametrize("change", ["pause", "clear"])
def test_resume_kickoff_after_racing_pause_or_clear_starts_no_turn(
    _admission_env, monkeypatch, tmp_path, change
):
    """A pause/clear that lands after the kickoff prompt is read rejects the kickoff."""
    real_s, goal_active = _admission_env
    session, holder, _kickoffs = _goal_command_env(monkeypatch, tmp_path, real_s.session_id)
    monkeypatch.setattr(routes, "get_session", lambda _sid: real_s)
    holder["state"].status = "paused"
    monkeypatch.setattr(
        webui_goals,
        "has_active_goal",
        lambda *_a, **_kw: holder["state"] is not None and holder["state"].status == "active",
    )
    del goal_active
    admitted = []

    def racing_start_run(s, **kw):
        # The racing command completes between the prompt read and admission.
        if change == "pause":
            holder["state"].status = "paused"
        else:
            holder["state"] = None
        resp = routes._start_chat_stream_for_session(
            s, msg=kw["msg"], attachments=[], workspace=str(tmp_path),
            model=s.model, model_provider=s.model_provider, external_runtime_owned=False,
            source=kw["source"], goal_related=kw["goal_related"],
            goal_continuation_id=kw["goal_continuation_id"],
        )
        admitted.append(resp)
        return resp

    monkeypatch.setattr(routes, "_start_run", racing_start_run)
    res = routes._handle_goal_command(object(), {"session_id": real_s.session_id, "args": "resume"})
    assert res["status"] == 409, res
    assert admitted[0]["reason"] == "goal_inactive"
    assert not real_s.active_stream_id
    assert webui_goals.peek_pending_goal_continuation_id(real_s.session_id) is None


def test_resume_kickoff_admits_one_goal_related_turn_when_goal_stays_active(
    _admission_env, monkeypatch, tmp_path
):
    """Without a racing command the resume kickoff starts exactly one goal-related turn."""
    import api.config as config

    real_s, _goal_active = _admission_env
    session, holder, _kickoffs = _goal_command_env(monkeypatch, tmp_path, real_s.session_id)
    monkeypatch.setattr(routes, "get_session", lambda _sid: real_s)
    holder["state"].status = "paused"
    monkeypatch.setattr(
        webui_goals, "has_active_goal", lambda *_a, **_kw: holder["state"].status == "active"
    )

    def start_run(s, **kw):
        return routes._start_chat_stream_for_session(
            s, msg=kw["msg"], attachments=[], workspace=str(tmp_path),
            model=s.model, model_provider=s.model_provider, external_runtime_owned=False,
            source=kw["source"], goal_related=kw["goal_related"],
            goal_continuation_id=kw["goal_continuation_id"],
        )

    monkeypatch.setattr(routes, "_start_run", start_run)
    res = routes._handle_goal_command(object(), {"session_id": real_s.session_id, "args": "resume"})
    assert res["status"] == 200, res
    assert config.STREAM_GOAL_RELATED.get(res["payload"]["stream_id"]) is True
    assert webui_goals.peek_pending_goal_continuation_id(real_s.session_id) is None


# ── Greptile 4553428981: explicit resume restarts a continuation after Stop ──


def _stopped_detached_env(monkeypatch, tmp_path, sid):
    from api import background_process, profiles

    session, holder, kickoffs = _goal_command_env(monkeypatch, tmp_path, sid)
    session.messages = [
        {"role": "user", "content": "genuine user turn"},
        {"role": "assistant", "content": "*Task cancelled.*"},
    ]
    session.pending_user_message = None
    webui_goals.clear_pending_goal_continuation(sid)
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert webui_goals.mark_detached_goal_continuation(sid, cid)
    monkeypatch.setattr(models, "get_session", lambda _sid, *a, **k: session)
    monkeypatch.setattr(background_process, "_session_has_active_turn", lambda _sid: False)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: str(tmp_path))
    monkeypatch.setattr(
        webui_goals, "has_active_goal", lambda _sid, **_kw: holder["state"].status == "active"
    )
    started = []
    monkeypatch.setattr(
        routes,
        "start_session_turn",
        lambda sid_, prompt, **kw: started.append((sid_, prompt, kw)) or {"_status": 200},
    )
    return session, holder, kickoffs, cid, started


def test_goal_resume_restarts_server_owned_continuation_after_stop(monkeypatch, tmp_path):
    """/goal resume starts the saved continuation even though the last turn was cancelled."""
    sid = "sid-resume-after-stop"
    _session, holder, kickoffs, cid, started = _stopped_detached_env(monkeypatch, tmp_path, sid)
    join_all = _capture_goal_threads(monkeypatch)
    holder["state"].status = "paused"
    res = routes._handle_goal_command(object(), {"session_id": sid, "args": "resume"})
    join_all()
    assert res["status"] == 200
    assert kickoffs == []
    assert started == [
        (sid, "continue the goal", {"source": "goal_wakeup", "goal_continuation_id": cid, "goal_explicit_resume": True})
    ]


def test_automatic_retry_still_honours_stop(monkeypatch, tmp_path):
    """Idle/teardown retries (not an explicit resume) never start after a Stop."""
    sid = "sid-auto-retry-after-stop"
    _session, _holder, _kickoffs, cid, started = _stopped_detached_env(monkeypatch, tmp_path, sid)
    join_all = _capture_goal_threads(monkeypatch)
    assert webui_goals.detached_goal_continuation_skip_reason(sid, cid) == "cancelled"
    assert webui_goals.detached_goal_continuation_skip_reason(sid, cid, explicit_resume=True) == ""
    assert webui_goals.retry_detached_goal_continuation(sid) is True
    join_all()
    assert started == []
    assert webui_goals.peek_pending_goal_continuation_id(sid) == cid


# ── Greptile 4553428996: a refused continuation drops its optimistic bubble ──


@pytest.mark.parametrize("owns_pane", [True, False])
def test_refused_continuation_removes_only_its_optimistic_bubble(owns_pane):
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    src = Path(__file__).parents[1].joinpath("static", "messages.js").read_text(encoding="utf-8")
    start = src.index("    // Refused continuation token:")
    body = src[start : src.index("      return;\n    }", start)] + "      return;\n    }"
    script = """
const INFLIGHT={s1:1};const activeSid='s1';const e={status:409};const errMsg='goal_continuation_already_dispatched';
const _failedSendDraftText='continue';const _failedSendFilesSnapshot=[];const _composerDraftClearPromise=Promise.resolve();
const earlier={role:'user',content:'continue'};const userMsg={role:'user',content:'continue',_pending:true};
const S={session:{session_id:%s},messages:[earlier,{role:'assistant',content:'ok'},userMsg]};let renders=0;
function renderMessages(){renders++}function clearInflightState(){}function removeThinking(){}function setBusy(){}
function setComposerStatus(){}function showToast(){}function renderSessionList(){}function _restoreComposerDraftAfterFailedSend(){}
(function(){%s})();
console.log(JSON.stringify({n:S.messages.length,hasMine:S.messages.includes(userMsg),hasEarlier:S.messages.includes(earlier),renders}));
""" % (json.dumps("s1" if owns_pane else "s2"), body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out["hasEarlier"] is True, "an identical earlier message must survive"
    if owns_pane:
        assert out == {"n": 2, "hasMine": False, "hasEarlier": True, "renders": 1}
    else:
        assert out == {"n": 3, "hasMine": True, "hasEarlier": True, "renders": 0}


def test_resume_kickoff_rejected_by_workspace_leaves_no_pending_record(monkeypatch, tmp_path):
    """An invalid workspace refuses the resume kickoff without stranding a record."""
    session, holder, kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-resume-bad-ws")
    webui_goals.clear_pending_goal_continuation(session.session_id)
    holder["state"].status = "paused"

    def bad_workspace(_ws, **_kw):
        raise ValueError("workspace missing")

    monkeypatch.setattr(routes, "resolve_trusted_workspace", bad_workspace)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, status=400: {"status": status, "payload": msg})
    res = routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "resume"})
    assert res["status"] == 400
    assert kickoffs == []
    assert webui_goals.peek_pending_goal_continuation_id(session.session_id) is None

    # Once the workspace is valid again, the next resume kicks off normally.
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda ws, **_kw: ws)
    res = routes._handle_goal_command(object(), {"session_id": session.session_id, "args": "resume"})
    assert res["status"] == 200
    assert len(kickoffs) == 1 and kickoffs[0]["source"] == "goal_wakeup"


# ── Gate 6944863410: Stop during goal evaluation retires the continuation ──


@pytest.mark.parametrize("subscribed", [True, False], ids=["browser_lease", "detached"])
def test_stop_during_goal_evaluation_dispatches_no_continuation(
    tmp_path, monkeypatch, subscribed
):
    """A real Stop while the judge returns 'continue' leaves no record, timer or late turn."""
    import time as _time

    from api import streaming

    stream_id = f"stream-stop-during-judge-{'lease' if subscribed else 'detached'}"
    s, channel, admitted, started = _browser_lease_env(
        tmp_path, monkeypatch, stream_id=stream_id, grace=0.2
    )
    stops = []

    def _judge_then_stop(*_a, **_kw):
        stops.append(streaming.cancel_stream(stream_id))
        return dict(_LEASE_DECISION)

    monkeypatch.setattr(webui_goals, "evaluate_goal_after_turn", _judge_then_stop)
    if subscribed:
        channel.subscribe()
    gateway_chat._run_gateway_chat_streaming(
        s.session_id,
        "[Continuing toward your standing goal]",
        "test-model",
        str(tmp_path),
        stream_id,
        [],
        goal_related=True,
    )
    assert stops == [True]
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None
    assert s.session_id not in webui_goals._BROWSER_GRACE_TIMERS
    # Neither the lease fallback nor an idle/detached retry revives it.
    _time.sleep(0.6)
    assert webui_goals.retry_detached_goal_continuation(s.session_id) is False
    assert not started.is_set()
    assert admitted == []


def test_cancelled_teardown_retires_only_the_record_its_turn_registered(monkeypatch):
    """Registration/teardown race: cancelled teardown drops its own record and timer, nothing else."""
    sid = "sid-cancel-teardown-race"
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert webui_goals.hand_goal_continuation_to_browser(sid, cid, grace_seconds=30)
    webui_goals.settle_goal_continuation_after_turn(
        sid, "", "", cancelled=True, registered_continuation_id="0" * 32
    )
    assert webui_goals.peek_pending_goal_continuation_id(sid) == cid
    webui_goals.settle_goal_continuation_after_turn(
        sid, "", "", cancelled=True, registered_continuation_id=cid
    )
    assert webui_goals.peek_pending_goal_continuation_id(sid) is None
    assert sid not in webui_goals._BROWSER_GRACE_TIMERS


def test_off_pane_refused_continuation_leaves_the_viewed_running_session_alone():
    """A's late 409 must not clear B's busy/thinking/composer state after a session switch."""
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    root = Path(__file__).parents[1] / "static"
    msgs = root.joinpath("messages.js").read_text(encoding="utf-8")
    ui = root.joinpath("ui.js").read_text(encoding="utf-8")
    start = msgs.index("    // Refused continuation token:")
    body = msgs[start : msgs.index("      return;\n    }", start)] + "      return;\n    }"
    set_busy = ui[ui.index("function setBusy(") : ui.index("// ── Queue chip display")]
    script = """
const INFLIGHT={sA:1,sB:1};const activeSid='sA';const e={status:409};const errMsg='goal_continuation_stale';
const _failedSendDraftText='continue';const _failedSendFilesSnapshot=[];const _composerDraftClearPromise=Promise.resolve();
let _queueDrainSid=null;const userMsg={};const log=[];let thinking=true;let composer='B running';
const S={busy:true,messages:[],pendingFiles:[],session:{session_id:'sB'}};
function shiftQueuedSessionMessage(){return null}function queueSessionMessage(){}
const $=()=>null;function updateSendBtn(){}function setStatus(){}function updateQueueBadge(){}
function setComposerStatus(t){composer=t}function removeThinking(){thinking=false}
function showToast(){}function renderSessionList(){}function clearInflightState(sid){log.push(sid)}
function _restoreComposerDraftAfterFailedSend(){}
%s
(function(){%s})();
console.log(JSON.stringify({busy:S.busy,thinking,composer,inflightB:'sB' in INFLIGHT,inflightA:'sA' in INFLIGHT,log}));
""" % (set_busy, body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == {
        "busy": True, "thinking": True, "composer": "B running",
        "inflightB": True, "inflightA": False, "log": ["sA"],
    }


def test_goal_resume_inside_browser_lease_survives_stop_of_intervening_turn(monkeypatch, tmp_path):
    """/goal resume before the lease expires keeps its authority when the fallback fires after a Stop."""
    sid = "sid-resume-browser-lease-after-stop"
    _session, holder, kickoffs, cid, started = _stopped_detached_env(monkeypatch, tmp_path, sid)
    from api.config import PENDING_GOAL_CONTINUATION_LOCK, PENDING_GOAL_CONTINUATION_PROMPTS

    with PENDING_GOAL_CONTINUATION_LOCK:
        PENDING_GOAL_CONTINUATION_PROMPTS[sid]["detached_owned"] = False
    assert webui_goals.hand_goal_continuation_to_browser(sid, cid, grace_seconds=0.3)
    join_all = _capture_goal_threads(monkeypatch)
    holder["state"].status = "paused"
    res = routes._handle_goal_command(object(), {"session_id": sid, "args": "resume"})
    assert res["status"] == 200
    assert kickoffs == []
    assert _wait_for(lambda: bool(started), timeout=5.0)
    join_all()
    assert started == [
        (sid, "continue the goal", {"source": "goal_wakeup", "goal_continuation_id": cid, "goal_explicit_resume": True})
    ]


# ── Greptile 4612840786: Stop between the runner's preflight and admission ──


@pytest.mark.parametrize("explicit_resume", [False, True], ids=["automatic", "goal_resume"])
def test_stop_between_detached_preflight_and_admission(
    _admission_env, tmp_path, monkeypatch, explicit_resume
):
    """A user turn started and Stopped while the runner resolves its workspace blocks
    the automatic continuation; only /goal resume may still admit it, exactly once."""
    import threading as _threading

    from api import background_process, profiles, streaming

    s, _goal_active = _admission_env
    sid = s.session_id
    launches = []
    monkeypatch.setattr(routes, "_run_agent_streaming", lambda *_a, **kw: launches.append(kw))
    monkeypatch.setattr(background_process, "_session_has_active_turn", lambda _sid: False)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda _name: str(tmp_path))
    monkeypatch.setattr(routes, "_server_initiated_turn_routing", lambda *_a, **_kw: (False, None))
    paused, release = _threading.Event(), _threading.Event()

    def _blocking_workspace(_s, _ws):
        paused.set()
        assert release.wait(5.0)
        return str(tmp_path)

    monkeypatch.setattr(routes, "_resolve_chat_workspace_with_recovery", _blocking_workspace)
    cid = webui_goals.register_pending_goal_continuation(sid, "continue the goal")
    assert webui_goals.mark_detached_goal_continuation(sid, cid)
    join_all = _capture_goal_threads(monkeypatch)
    webui_goals.start_detached_goal_continuation(
        sid, "continue the goal", cid, explicit_resume=explicit_resume
    )
    assert paused.wait(5.0), "runner never passed its cancel-marker preflight"

    user = routes._start_chat_stream_for_session(
        s, msg="genuine user turn", attachments=[], workspace=str(tmp_path),
        model=s.model, model_provider=s.model_provider, external_runtime_owned=False,
    )
    assert user.get("stream_id") and len(launches) == 1
    assert streaming.cancel_stream(user["stream_id"]) is True
    settled = models.get_session(sid)
    assert settled.active_stream_id is None
    assert streaming._session_has_cancel_marker(settled)

    release.set()
    join_all()
    if explicit_resume:
        assert len(launches) == 2 and launches[1].get("goal_related") is True
        assert webui_goals.peek_pending_goal_continuation_id(sid) is None
    else:
        assert len(launches) == 1, "automatic continuation started after Stop"
        # Rejected, not consumed: the record waits for /goal resume, no timer is armed.
        assert webui_goals.peek_pending_goal_continuation_id(sid) == cid
        assert sid not in webui_goals._BROWSER_GRACE_TIMERS
        assert webui_goals.retry_detached_goal_continuation(sid) is True
        join_all()
        assert len(launches) == 1
        assert webui_goals.retry_detached_goal_continuation(sid, explicit_resume=True)
        assert webui_goals.retry_detached_goal_continuation(sid, explicit_resume=True)
        join_all()
        assert len(launches) == 2 and launches[1].get("goal_related") is True
        assert webui_goals.peek_pending_goal_continuation_id(sid) is None


# ── Review 5969035518: a delegation hold belongs to the turn that judged it ──


def _live_delegation_db(home, sid):
    """async_delegations with the Agent's real columns and one running row for *sid*."""
    import sqlite3

    conn = sqlite3.connect(home / "state.db")
    conn.execute(
        "CREATE TABLE async_delegations (delegation_id TEXT PRIMARY KEY, origin_session TEXT NOT NULL,"
        " origin_ui_session_id TEXT NOT NULL DEFAULT '', parent_session_id TEXT, state TEXT NOT NULL,"
        " dispatched_at REAL NOT NULL, completed_at REAL, updated_at REAL NOT NULL,"
        " delivery_state TEXT NOT NULL DEFAULT 'pending', origin_session_id TEXT NOT NULL DEFAULT '')"
    )
    conn.execute(
        "INSERT INTO async_delegations (delegation_id, origin_session, origin_ui_session_id,"
        " parent_session_id, state, dispatched_at, updated_at) VALUES ('d1',?,?,?,'running',1,1)",
        (sid, sid, sid),
    )
    conn.commit()
    conn.close()

    def finish():
        c = sqlite3.connect(home / "state.db")
        c.execute("UPDATE async_delegations SET state='completed'")
        c.commit()
        c.close()

    return finish


class _ContinueJudge:
    """Native-like manager whose judge returns CONTINUE (optionally running a hook first)."""

    state = None

    def __init__(self, hook=None):
        self.hook = hook

    def is_active(self):
        return True

    def evaluate_after_turn(self, _last_response, **_kw):
        if self.hook:
            self.hook()
        return dict(_LEASE_DECISION)


def _run_gateway_turn(s, tmp_path, stream_id, *, goal_related):
    s.active_stream_id = stream_id
    s.pending_user_message = "turn"
    s.pending_started_at = 123
    s.save()
    STREAMS[stream_id] = create_stream_channel()
    gateway_chat._run_gateway_chat_streaming(
        s.session_id, "turn", "test-model", str(tmp_path), stream_id, [], goal_related=goal_related
    )


def _held_env(tmp_path, monkeypatch, stream_id, hook=None):
    real_eval = webui_goals.evaluate_goal_after_turn
    s, _channel, admitted, _started = _browser_lease_env(
        tmp_path, monkeypatch, stream_id=stream_id, grace=30
    )
    monkeypatch.setattr(webui_goals, "evaluate_goal_after_turn", real_eval)
    finish = _live_delegation_db(tmp_path, s.session_id)
    judge = _ContinueJudge(hook)
    monkeypatch.setattr(webui_goals, "_manager", lambda *_a, **_kw: judge)
    return s, admitted, finish, _capture_goal_threads(monkeypatch)


def test_stopped_held_continuation_never_starts_after_an_unrelated_turn(tmp_path, monkeypatch):
    """Stop while the judge returns CONTINUE under a live delegation retires that turn's hold."""
    from api import streaming

    stops = []
    s, admitted, finish, join_all = _held_env(
        tmp_path, monkeypatch, "stream-held-stop",
        hook=lambda: stops.append(streaming.cancel_stream("stream-held-stop")),
    )
    _run_gateway_turn(s, tmp_path, "stream-held-stop", goal_related=True)
    assert stops == [True]
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None
    assert s.session_id not in webui_goals._HELD_GOAL_CONTINUATIONS
    finish()
    _run_gateway_turn(s, tmp_path, "stream-unrelated", goal_related=False)
    join_all()
    assert admitted == [], "stopped objective launched after an unrelated turn"
    assert webui_goals.peek_pending_goal_continuation_id(s.session_id) is None


def test_ordinary_turn_still_releases_an_unstopped_hold_once(tmp_path, monkeypatch):
    """Control: the same schedule without Stop recovers the goal with exactly one admission."""
    s, admitted, finish, join_all = _held_env(tmp_path, monkeypatch, "stream-held-ok")
    _run_gateway_turn(s, tmp_path, "stream-held-ok", goal_related=True)
    assert webui_goals._HELD_GOAL_CONTINUATIONS[s.session_id]["owner"] == "stream-held-ok"
    finish()
    _run_gateway_turn(s, tmp_path, "stream-unrelated-ok", goal_related=False)
    join_all()
    _run_gateway_turn(s, tmp_path, "stream-unrelated-ok2", goal_related=False)
    join_all()
    assert len(admitted) == 1 and admitted[0][2] == "goal_wakeup"


def test_stop_of_an_older_turn_keeps_a_newer_owners_hold(tmp_path, monkeypatch):
    """Newer-owner control: a late cancelled teardown retires only its own hold."""
    sid = "sid-held-newer-owner"
    finish = _live_delegation_db(tmp_path, sid)
    monkeypatch.setattr(webui_goals, "_active_goal_identity", lambda *_a, **_kw: ("g", 1.0))
    for owner in ("stream-old", "stream-new"):
        webui_goals._hold_while_delegations_run(
            dict(_LEASE_DECISION), sid, tmp_path, remember=True, owner=owner
        )
    webui_goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=True, owner="stream-old")
    assert webui_goals._HELD_GOAL_CONTINUATIONS[sid]["owner"] == "stream-new"
    started = []
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        webui_goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )
    finish()
    for _ in range(2):
        webui_goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False, owner="stream-x")
    cid = webui_goals.peek_pending_goal_continuation_id(sid)
    assert cid and {a[2] for a in started} == {cid}
    assert started[0][:2] == (sid, _LEASE_DECISION["continuation_prompt"])
    assert webui_goals.consume_pending_goal_continuation(sid, cid)
    assert not webui_goals.consume_pending_goal_continuation(sid, cid)


def test_goal_resume_after_stop_retired_the_hold_kicks_off_once(monkeypatch, tmp_path):
    """Explicit-resume control: retiring a stopped hold leaves /goal resume intact."""
    session, holder, kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-held-resume")
    sid = session.session_id
    webui_goals.clear_pending_goal_continuation(sid)
    _live_delegation_db(tmp_path, sid)
    webui_goals._hold_while_delegations_run(
        dict(_LEASE_DECISION), sid, tmp_path, remember=True, owner="stream-stopped"
    )
    webui_goals.settle_goal_continuation_after_turn(
        sid, "", "", cancelled=True, owner="stream-stopped"
    )
    assert sid not in webui_goals._HELD_GOAL_CONTINUATIONS
    holder["state"].status = "paused"
    res = routes._handle_goal_command(object(), {"session_id": sid, "args": "resume"})
    assert res["status"] == 200
    assert len(kickoffs) == 1 and kickoffs[0]["goal_related"] is True
    assert kickoffs[0]["goal_continuation_id"] == webui_goals.peek_pending_goal_continuation_id(sid)


@pytest.mark.parametrize("delegation", ["still_running", "finished"])
def test_goal_clear_racing_a_hold_release_leaves_nothing(monkeypatch, tmp_path, delegation):
    """/goal clear inside the release window wins: no hold returns and no record is registered."""
    session, _holder, _kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-held-clear-race")
    sid = session.session_id
    webui_goals.clear_pending_goal_continuation(sid)
    finish = _live_delegation_db(tmp_path, sid)
    webui_goals._hold_while_delegations_run(
        dict(_LEASE_DECISION), sid, tmp_path, remember=True, owner="stream-judge"
    )
    if delegation == "finished":
        finish()
    cleared = []

    def _clear():
        cleared.append(routes._handle_goal_command(object(), {"session_id": sid, "args": "clear"})["status"])

    real_count = webui_goals._state_db_live_delegations

    def _count_then_clear(*a):
        n = real_count(*a)  # the actual SQL count, then clear lands before reinsertion/registration
        _clear()
        return n

    monkeypatch.setattr(webui_goals, "_state_db_live_delegations", _count_then_clear)
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: True)
    started = []
    monkeypatch.setattr(
        webui_goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )
    webui_goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False, owner="stream-x")
    assert cleared == [200]
    assert sid not in webui_goals._HELD_GOAL_CONTINUATIONS
    assert webui_goals.peek_pending_goal_continuation_id(sid) is None
    assert started == []


def test_clearing_sessions_that_never_held_leaves_no_bookkeeping():
    """Clear/delete of never-held sessions must not grow any per-session goals table."""
    def sizes():
        return {k: len(v) for k, v in vars(webui_goals).items() if isinstance(v, dict)}

    before = sizes()
    for i in range(50):
        webui_goals.clear_pending_goal_continuation(f"sid-never-held-{i}")
    assert sizes() == before


def test_release_skips_a_hold_re_set_with_identical_content(monkeypatch, tmp_path):
    """A clear plus an identical re-hold inside the release window still beats the stale release."""
    session, _holder, _kickoffs = _goal_command_env(monkeypatch, tmp_path, "sid-held-rehold-race")
    sid = session.session_id
    _live_delegation_db(tmp_path, sid)
    args = (dict(_LEASE_DECISION), sid, tmp_path)
    webui_goals._hold_while_delegations_run(*args, remember=True, owner="stream-judge")
    real_count = webui_goals._state_db_live_delegations

    def _count_then_rehold(*a):
        real_count(*a)
        same = dict(webui_goals._HELD_GOAL_CONTINUATIONS[sid])
        webui_goals.clear_pending_goal_continuation(sid)
        with webui_goals._cfg.PENDING_GOAL_CONTINUATION_LOCK:
            webui_goals._locked_set_held(sid, same)
        return 0

    monkeypatch.setattr(webui_goals, "_state_db_live_delegations", _count_then_rehold)
    monkeypatch.setattr(webui_goals, "has_active_goal", lambda *_a, **_kw: True)
    started = []
    monkeypatch.setattr(
        webui_goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )
    assert webui_goals._release_held_goal_continuation(sid) is False
    assert started == []
    assert webui_goals._HELD_GOAL_CONTINUATIONS[sid]["owner"] == "stream-judge"
    assert webui_goals.peek_pending_goal_continuation_id(sid) is None


def _clear_during_judge(monkeypatch, tmp_path, sid):
    """/goal clear completes while the judge runs with a live delegation."""
    _session, holder, _kickoffs = _goal_command_env(monkeypatch, tmp_path, sid)
    webui_goals.clear_pending_goal_continuation(sid)
    finish = _live_delegation_db(tmp_path, sid)
    holder["state"].created_at = 1.0
    cleared = []

    def _judge(self, _last_response, **_kw):
        cleared.append(routes._handle_goal_command(object(), {"session_id": sid, "args": "clear"})["status"])
        return {**_LEASE_DECISION, "continuation_prompt": "CLEARED GOAL: keep going"}

    monkeypatch.setattr(webui_goals.GoalManager, "evaluate_after_turn", _judge, raising=False)
    out = webui_goals.evaluate_goal_after_turn(sid, "r", profile_home=tmp_path, owner="stream-judge")
    assert cleared == [200] and holder["state"] is None
    assert out["should_continue"] is False
    return holder, finish


def test_goal_clear_during_judge_with_live_delegation_leaves_no_hold(monkeypatch, tmp_path):
    """Review 6019931937 (1): a clear that finishes before the judge returns publishes nothing."""
    sid = "sid-clear-during-judge"
    _clear_during_judge(monkeypatch, tmp_path, sid)
    assert sid not in webui_goals._HELD_GOAL_CONTINUATIONS
    assert webui_goals.peek_pending_goal_continuation_id(sid) is None


def test_cleared_goal_prompt_never_launches_under_a_new_goal(monkeypatch, tmp_path):
    """Review 6019931937 (2): new goal, Stopped kickoff, delegation done, ordinary turn: nothing starts."""
    sid = "sid-clear-during-judge-new-goal"
    holder, finish = _clear_during_judge(monkeypatch, tmp_path, sid)
    started = []
    monkeypatch.setattr(
        webui_goals, "start_detached_goal_continuation", lambda *a, **k: started.append(a)
    )
    holder["state"] = SimpleNamespace(
        goal="replace helpers with native code", status="active", created_at=2.0, turns_used=0,
        max_turns=100, last_verdict=None, last_reason=None, paused_reason=None,
    )
    webui_goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=True, owner="stream-kickoff")
    finish()
    webui_goals.settle_goal_continuation_after_turn(sid, "", "", cancelled=False, owner="stream-ordinary")
    assert started == []
    assert webui_goals.peek_pending_goal_continuation_id(sid) is None
    assert sid not in webui_goals._HELD_GOAL_CONTINUATIONS


@pytest.mark.parametrize("label", ["goal_continuation_stale", "goal_continuation_already_dispatched"])
def test_off_pane_refused_continuation_saves_draft_without_its_token(label):
    """A refusal after the user switched chats drops the dead token from the saved draft."""
    import json, shutil, subprocess
    from pathlib import Path

    if not shutil.which("node"):
        pytest.skip("node not available")
    src = Path(__file__).parents[1].joinpath("static", "messages.js").read_text(encoding="utf-8")
    start = src.index("    // #9237: the user switched chats while /api/chat/start was in flight.")
    refused = src.index("    // Refused continuation token:", start)
    body = src[start : src.index("      return;\n    }", refused)] + "      return;\n    }"
    script = """
const calls=[];const INFLIGHT={s1:1};const activeSid='s1';const _goalContinuationId='dead-token';
const visible={session_id:'s2'};const S={session:visible,messages:['visible']};const userMsg={};
const e={status:409,body:'{}'};const errMsg=%s;
const _failedSendDraftText='continue';const _failedSendFilesSnapshot=[];const _composerDraftClearPromise=null;
const _ownerTitle='',_ownerHadMessages=true;
function _isSessionCurrentPane(sid){return sid==='s2'}
function clearInflightState(){}function clearOptimisticSessionStreaming(){}
function removeThinking(){calls.push('paneThinking')}function setBusy(){calls.push('paneBusy')}
function setComposerStatus(){calls.push('paneStatus')}function renderMessages(){calls.push('paneRender')}
function stopApprovalPollingForSession(sid){calls.push(['stopApproval',sid])}
function stopClarifyPollingForSession(sid){calls.push(['stopClarify',sid])}
function showToast(){}function renderSessionList(){}function t(k){return k}
function _sendOwnerLabel(){return 'x'}function _sendOwnerIsNewChat(){return false}
function _restoreComposerDraftAfterFailedSend(t,f,sid,p,id){calls.push(['restore',sid,id])}
function $(){return null}
(function(){%s})();
console.log(JSON.stringify({calls,inflight:'s1' in INFLIGHT,msgs:S.messages}));
""" % (json.dumps(label), body)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert ["restore", "s1", ""] in out["calls"], out["calls"]
    assert ["restore", "s1", "dead-token"] not in out["calls"]
    assert ["stopApproval", "s1"] in out["calls"] and ["stopClarify", "s1"] in out["calls"]
    assert not {"paneThinking", "paneBusy", "paneStatus", "paneRender"} & {c for c in out["calls"] if isinstance(c, str)}
    assert out["msgs"] == ["visible"] and out["inflight"] is False
