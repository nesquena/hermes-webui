"""Regression tests for first-class WebUI /goal command parity."""

import importlib
import io
import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMANDS_JS = (REPO_ROOT / "static" / "commands.js").read_text(encoding="utf-8")
MESSAGES_JS = (REPO_ROOT / "static" / "messages.js").read_text(encoding="utf-8")
ROUTES_PY = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
STREAMING_PY = (REPO_ROOT / "api" / "streaming.py").read_text(encoding="utf-8")


def _native_goal_impl(monkeypatch):
    """Return the Agent module that defines ``GoalManager``, with its checkout on sys.path.

    Agent 1e22223f ("refactor(goals): /goal becomes the hermes_cli/goals/ package") moved
    ``hermes_cli/goals.py`` to ``hermes_cli/goals/manager.py``. ``hermes_cli.goals`` is now a
    facade re-exporting the public API, while the private ``_DB_CACHE`` and the ``judge_goal``
    global that ``GoalManager`` calls stay in ``hermes_cli.goals.manager``. On older Agents the
    defining module is ``hermes_cli.goals`` itself. Clear and patch there, where the names are
    looked up; the facade has no ``_DB_CACHE``, and patching its ``judge_goal`` reaches no
    ``GoalManager`` call.

    The checkout is the nearest parent holding ``hermes_state.py`` (the sibling top-level
    module these tests import), not ``goals.__file__.parents[1]``: on the package that is
    ``hermes_cli/``, not the checkout.
    """
    native_goals = pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    impl = importlib.import_module(native_goals.GoalManager.__module__)
    here = Path(impl.__file__).resolve()
    checkout = next((p for p in here.parents if (p / "hermes_state.py").is_file()), None)
    assert checkout is not None, f"no Agent checkout (hermes_state.py) above {here}"
    monkeypatch.syspath_prepend(str(checkout))
    return impl


def test_goal_command_payload_matches_gateway_controls(monkeypatch):
    """The backend command helper mirrors gateway /goal status/pause/resume/clear/set."""
    from api import goals as webui_goals

    calls = []

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            calls.append(("init", session_id, default_max_turns))
            self.state = None

        def status_line(self):
            return "No active goal. Set one with /goal <text>."

        def pause(self, reason="user-paused"):
            calls.append(("pause", reason))
            return FakeState()

        def resume(self, reset_budget=True):
            calls.append(("resume", reset_budget))
            return FakeState()

        def has_goal(self):
            return True

        def clear(self):
            calls.append(("clear",))

        def set(self, goal):
            calls.append(("set", goal))
            state = FakeState()
            state.goal = goal
            self.state = state
            return state

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    status = webui_goals.goal_command_payload("sid-123", "status")
    pause = webui_goals.goal_command_payload("sid-123", "pause")
    resume = webui_goals.goal_command_payload("sid-123", "resume")
    clear = webui_goals.goal_command_payload("sid-123", "clear")
    set_goal = webui_goals.goal_command_payload("sid-123", "ship the feature")

    assert status["message"] == "No active goal. Set one with /goal <text>."
    assert status["message_key"] == "goal_status_none"
    assert pause["message"] == "⏸ Goal paused: ship the feature"
    assert pause["message_key"] == "goal_paused"
    assert pause["message_args"] == ["ship the feature"]
    assert resume["message"].startswith("▶ Goal resumed: ship the feature")
    assert resume["message_key"] == "goal_resumed"
    assert resume["message_args"] == ["ship the feature"]
    assert clear["message"] == "Goal cleared."
    assert clear["message_key"] == "goal_cleared"
    assert set_goal["action"] == "set"
    assert set_goal["message_key"] == "goal_set"
    assert set_goal["message_args"] == [20, "ship the feature"]
    assert set_goal["kickoff_prompt"] == "ship the feature"
    assert "⊙ Goal set (20-turn budget): ship the feature" in set_goal["message"]
    assert ("set", "ship the feature") in calls


def test_goal_command_payload_rejects_new_goal_while_stream_running(monkeypatch):
    """Status/control subcommands are safe mid-run; replacing the goal is not."""
    from api import goals as webui_goals

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            pass

        def status_line(self):
            return "⊙ Goal (active, 1/20 turns): existing"

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    status = webui_goals.goal_command_payload("sid-123", "status", stream_running=True)
    rejected = webui_goals.goal_command_payload("sid-123", "replace it", stream_running=True)

    assert status["ok"] is True
    assert rejected["ok"] is False
    assert rejected["error"] == "agent_running"
    assert "use /goal status / pause / clear mid-run" in rejected["message"]


def test_has_active_goal_reports_only_active_state(monkeypatch):
    """Streaming can avoid showing an evaluating spinner when no standing goal is active."""
    from api import goals as webui_goals

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id

        def is_active(self):
            return self.session_id == "sid-active-goal"

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    assert webui_goals.has_active_goal("sid-active-goal") is True
    assert webui_goals.has_active_goal("sid-idle-goal") is False
    assert webui_goals.has_active_goal("") is False


def test_profile_goal_evaluation_supports_native_judge_contract(monkeypatch, tmp_path):
    """Profile goals accept the current five-field native judge result."""
    from api import goals as webui_goals
    native_goals = _native_goal_impl(monkeypatch)

    judge = lambda *args, **kwargs: ("continue", "work remains", False, None, False)
    monkeypatch.setattr(webui_goals, "judge_goal", judge)
    monkeypatch.setattr(native_goals, "judge_goal", judge)
    from hermes_constants import get_hermes_home

    original_home = get_hermes_home()
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    __import__("hermes_state")

    home = tmp_path / "profile"
    webui_goals.goal_command_payload("sid-native-contract", "finish it", profile_home=home)
    decision = webui_goals.evaluate_goal_after_turn(
        "sid-native-contract",
        "not finished",
        profile_home=home,
    )
    state = webui_goals.goal_state_snapshot("sid-native-contract", profile_home=home)

    assert decision["verdict"] == "continue"
    assert decision["should_continue"] is True
    assert state.turns_used == 1
    assert state.last_verdict == "continue"

    snapshot = webui_goals.goal_state_snapshot("sid-native-contract", profile_home=home)
    webui_goals.goal_command_payload("sid-native-contract", "replacement", profile_home=home)
    webui_goals.restore_goal_state("sid-native-contract", snapshot, profile_home=home)
    restored = webui_goals.goal_state_snapshot("sid-native-contract", profile_home=home)
    assert restored.goal == "finish it"
    assert restored.turns_used == 1
    assert get_hermes_home() == original_home


def test_profile_goal_evaluation_preserves_native_wait_semantics(monkeypatch, tmp_path):
    """Profile goals park when the native judge returns a wait directive."""
    from api import goals as webui_goals
    native_goals = _native_goal_impl(monkeypatch)

    judge = lambda *args, **kwargs: (
        "wait",
        "rate limited",
        False,
        {"seconds": 30},
        False,
    )
    monkeypatch.setattr(webui_goals, "judge_goal", judge)
    monkeypatch.setattr(native_goals, "judge_goal", judge)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    __import__("hermes_state")

    home = tmp_path / "profile"
    webui_goals.goal_command_payload("sid-native-wait", "finish it", profile_home=home)
    decision = webui_goals.evaluate_goal_after_turn(
        "sid-native-wait",
        "rate limited",
        profile_home=home,
    )
    state = webui_goals.goal_state_snapshot("sid-native-wait", profile_home=home)

    assert decision["verdict"] == "wait"
    assert decision["should_continue"] is False
    assert state.waiting_until > 0
    assert state.waiting_reason == "rate limited"


def test_profile_goal_context_isolated_across_threads(monkeypatch, tmp_path):
    """Concurrent profiles with the same session id cannot cross-write goals."""
    from api import goals as webui_goals
    native_goals = _native_goal_impl(monkeypatch)

    from hermes_constants import get_hermes_home

    original_home = get_hermes_home()
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    __import__("hermes_state")
    barrier = threading.Barrier(2)
    failures = []

    def set_goal(profile):
        try:
            barrier.wait()
            result = webui_goals.goal_command_payload(
                "shared-session",
                f"goal-{profile}",
                profile_home=tmp_path / profile,
            )
            assert result["ok"] is True
        except Exception as exc:
            failures.append(exc)

    threads = [threading.Thread(target=set_goal, args=(profile,)) for profile in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert webui_goals.goal_state_snapshot(
        "shared-session", profile_home=tmp_path / "a"
    ).goal == "goal-a"
    assert webui_goals.goal_state_snapshot(
        "shared-session", profile_home=tmp_path / "b"
    ).goal == "goal-b"
    assert get_hermes_home() == original_home


def test_profile_goal_falls_back_when_session_db_path_is_frozen(monkeypatch, tmp_path):
    """A context API alone cannot make an import-time SessionDB path profile-safe."""
    from api import goals as webui_goals
    # Ensure the agent dir is on sys.path before importing the sibling top-level
    # `hermes_state` module. importorskip("hermes_cli.goals") can succeed from a
    # cached sys.modules entry even after a prior shard test stripped the agent
    # dir from sys.path, but the bare `import hermes_state` below is uncached and
    # would then fail with ModuleNotFoundError under full-suite ordering (every
    # other test in this file already does this prepend).
    native_goals = _native_goal_impl(monkeypatch)
    import hermes_state

    frozen_db_path = tmp_path / "frozen-home" / "state.db"
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", frozen_db_path)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()

    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    try:
        assert webui_goals.goal_command_payload(
            "shared-session", "goal-a", profile_home=profile_a
        )["ok"] is True
        assert webui_goals.goal_command_payload(
            "shared-session", "goal-b", profile_home=profile_b
        )["ok"] is True

        assert webui_goals.goal_state_snapshot(
            "shared-session", profile_home=profile_a
        ).goal == "goal-a"
        assert webui_goals.goal_state_snapshot(
            "shared-session", profile_home=profile_b
        ).goal == "goal-b"
    finally:
        for cache in (webui_goals._DB_CACHE, native_goals._DB_CACHE):
            for db in cache.values():
                close = getattr(db, "close", None)
                if close is not None:
                    close()
            cache.clear()


def test_profile_goal_context_resets_when_native_call_raises(monkeypatch, tmp_path):
    """A failed delegated call cannot leak its profile into the next task."""
    from api import goals as webui_goals
    _native_goal_impl(monkeypatch)

    from hermes_constants import (
        get_hermes_home,
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    class RaisingGoalManager:
        state = None

        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def explode(self):
            raise RuntimeError("boom")

    original_home = get_hermes_home()
    monkeypatch.setattr(webui_goals, "_NativeGoalManager", RaisingGoalManager)
    manager = webui_goals._ProfileGoalManager(
        "sid-context-reset",
        profile_home=tmp_path / "profile",
        context_api=(set_hermes_home_override, reset_hermes_home_override),
    )

    with pytest.raises(RuntimeError, match="boom"):
        manager.explode()

    assert get_hermes_home() == original_home


def test_goal_continuation_decision_emits_status_and_normal_user_prompt(monkeypatch):
    """Post-turn hook returns the visible status event plus a normal continuation prompt."""
    from api import goals as webui_goals

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id

        def is_active(self):
            return True

        def evaluate_after_turn(self, last_response, user_initiated=True):
            return {
                "status": "active",
                "should_continue": True,
                "continuation_prompt": "[Continuing toward your standing goal]\nGoal: ship it",
                "verdict": "continue",
                "reason": "one step remains",
                "message": "↻ Continuing toward goal (1/20): one step remains",
            }

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    decision = webui_goals.evaluate_goal_after_turn("sid-123", "not done yet", user_initiated=False)

    assert decision["message_key"] == "goal_continuing"
    assert decision["message_args"] == [1, 20, "one step remains"]
    assert decision["message"].startswith("↻ Continuing toward goal")
    assert decision["should_continue"] is True
    assert decision["continuation_prompt"].startswith("[Continuing toward your standing goal]")


@pytest.mark.parametrize("gateway_owned", [False, True])
def test_goal_endpoint_sets_goal_and_starts_kickoff_stream(
    monkeypatch, tmp_path, gateway_owned
):
    """POST /api/goal uses GoalManager state and launches the first goal turn."""
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def set(self, goal):
            state = FakeState()
            state.goal = goal
            return state

    class FakeSession:
        session_id = "sid-goal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(
        routes,
        "webui_gateway_chat_enabled",
        lambda _cfg: gateway_owned,
    )
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(
        routes,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **_: (model, provider, False),
    )
    started = []

    def fake_start(session, **kwargs):
        started.append(kwargs)
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-route",
            "args": "ship the feature",
            "workspace": str(tmp_path),
            "model": "gpt-5.5",
            "model_provider": "openai-codex",
        },
    )

    assert result["status"] == 200
    assert result["payload"]["action"] == "set"
    assert result["payload"]["stream_id"] == "goal-stream"
    assert started and started[0]["msg"] == "ship the feature"
    assert started[0]["model_provider"] == "openai-codex"
    assert started[0]["external_runtime_owned"] is gateway_owned


def test_goal_endpoint_preserves_response_shape_under_runtime_adapter_flag(monkeypatch, tmp_path):
    """The Slice 3c adapter path delegates /goal without adding adapter-only fields."""
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 1
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = FakeState()

    class FakeSession:
        session_id = "sid-goal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", "legacy-journal")
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(object(), {"session_id": "sid-goal-route", "args": "status"})

    assert result["status"] == 200
    assert result["payload"]["action"] == "status"
    assert result["payload"]["message_key"] == "goal_status_active"
    assert "run_id" not in result["payload"]
    assert "active_controls" not in result["payload"]


def test_goal_endpoint_adapter_keeps_full_set_text_and_legacy_payload_status(monkeypatch, tmp_path):
    """The adapter action label must not replace legacy parsing of full goal text."""
    from api import goals as webui_goals
    from api import routes

    set_calls = []

    class FakeState:
        goal = ""
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = FakeState()

        def set(self, text):
            set_calls.append(text)
            self.state.goal = text
            return self.state

    class FakeSession:
        session_id = "sid-goal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", "legacy-journal")
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(
        routes,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **_: (model, provider, False),
    )
    monkeypatch.setattr(
        routes,
        "_start_chat_stream_for_session",
        lambda session, **kwargs: {"stream_id": "goal-stream", "session_id": session.session_id},
    )
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(object(), {"session_id": "sid-goal-route", "args": "set foo"})

    assert result["status"] == 200
    assert result["payload"]["action"] == "set"
    assert result["payload"]["kickoff_prompt"] == "set foo"
    assert set_calls == ["set foo"]


def test_goal_endpoint_adapter_error_payload_still_controls_http_status(monkeypatch, tmp_path):
    """The /goal route preserves legacy error/status handling under the adapter flag."""
    from api import goals as webui_goals
    from api import routes

    class FakeGoalManager:
        state = None

        def __init__(self, session_id, default_max_turns=20):
            pass

    class FakeSession:
        session_id = "sid-goal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = "running-stream"

    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", "legacy-journal")
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setitem(routes.STREAMS, "running-stream", {"queue": object()})
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(object(), {"session_id": "sid-goal-route", "args": "ship it"})

    assert result["status"] == 409
    assert result["payload"]["ok"] is False
    assert result["payload"]["error"] == "agent_running"


def test_routes_register_goal_endpoint_and_kickoff_stream():
    assert 'if parsed.path == "/api/goal"' in ROUTES_PY
    assert "return _handle_goal_command(handler, body)" in ROUTES_PY
    assert "goal_command_payload" in ROUTES_PY
    assert "kickoff_prompt" in ROUTES_PY
    assert "_start_chat_stream_for_session" in ROUTES_PY


def test_chat_start_forwards_goal_related_to_gateway_worker(monkeypatch, tmp_path):
    from api import config, gateway_chat, routes, run_drain
    import api.turn_journal as turn_journal

    class FakeSession:
        session_id = "sid-goal-related-gateway"
        active_stream_id = None
        pending_started_at = 0.0
        title = "Goal Chat"
        profile = "default"

    captured = {}

    class FakeThread:
        def __init__(self, *, target, args, kwargs, daemon):
            captured["target"] = target
            captured["args"] = args
            captured["kwargs"] = kwargs
            captured["daemon"] = daemon

        def start(self):
            captured["started"] = True

    def fake_prepare(session, **kwargs):
        session.pending_started_at = 123.0
        session.title = "Goal Chat"

    monkeypatch.setattr(routes, "_get_session_agent_lock", lambda *args, **kwargs: threading.Lock())
    monkeypatch.setattr(routes, "_active_stream_blocks_chat_start", lambda *args, **kwargs: False)
    monkeypatch.setattr(routes, "_active_run_stream_for_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "_prepare_chat_start_session_for_stream", fake_prepare)
    monkeypatch.setattr(routes, "_is_hidden_empty_session", lambda *args, **kwargs: False)
    monkeypatch.setattr(routes, "publish_session_list_changed", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes, "set_last_workspace", lambda *args, **kwargs: None)
    monkeypatch.setattr(turn_journal, "append_turn_journal_event", lambda *args, **kwargs: {})
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda *args, **kwargs: True)
    monkeypatch.setattr(routes.threading, "Thread", FakeThread)
    monkeypatch.setattr(routes.uuid, "uuid4", lambda: SimpleNamespace(hex="goal-stream-id"))

    # #8904: FakeThread never runs the Gateway worker that unregisters the stream
    # and releases its Gateway launch row.
    streams_before = set(config.STREAMS)
    try:
        response = routes._start_chat_stream_for_session(
            FakeSession(),
            msg="continue the goal",
            attachments=[],
            workspace=str(tmp_path),
            model="gpt-5.5",
            model_provider="openai-codex",
            goal_related=True,
        )
    finally:
        added_streams = set(config.STREAMS) - streams_before
        for stream_id in added_streams:
            for registry in vars(config).values():
                if isinstance(registry, dict):
                    registry.pop(stream_id, None)
            gateway_chat.release_gateway_stream_state(stream_id)

    assert response["stream_id"] == "goal-stream-id"
    assert captured["target"] is routes._run_gateway_chat_streaming
    assert captured["kwargs"]["goal_related"] is True
    assert captured["kwargs"]["model_provider"] == "openai-codex"
    assert captured["started"] is True
    assert not added_streams & {run["stream_id"] for run in run_drain.all_active_runs()}


def test_streaming_post_turn_goal_hook_surfaces_and_continues():
    assert "evaluate_goal_after_turn" in STREAMING_PY
    assert "put('goal'" in STREAMING_PY
    assert "decision.get('should_continue')" in STREAMING_PY
    assert "continuation_prompt" in STREAMING_PY
    assert "put('goal_continue'" in STREAMING_PY
    goal_idx = STREAMING_PY.find("evaluate_goal_after_turn")
    done_idx = STREAMING_PY.find("put('done'", goal_idx)
    assert goal_idx != -1 and done_idx != -1
    assert goal_idx < done_idx, "goal status should be emitted before the terminal done payload"


def test_streaming_goal_hook_emits_evaluating_state_before_judge():
    evaluating_idx = STREAMING_PY.find("'state': 'evaluating'")
    judge_idx = STREAMING_PY.find("_goal_decision = evaluate_goal_after_turn")
    done_idx = STREAMING_PY.find("put('done'", judge_idx)
    assert evaluating_idx != -1, "goal hook should emit an evaluating state before judge round-trip"
    assert judge_idx != -1 and done_idx != -1
    assert evaluating_idx < judge_idx < done_idx
    assert "Evaluating goal progress…" in STREAMING_PY
    assert "'state': 'continuing' if decision.get('should_continue') else 'idle'" in STREAMING_PY


def test_frontend_has_goal_slash_command_and_status_event_handler():
    assert "{name:'goal'" in COMMANDS_JS
    assert "subArgs:['status','pause','resume','clear']" in COMMANDS_JS
    assert "function cmdGoal" in COMMANDS_JS
    assert "api('/api/goal'" in COMMANDS_JS
    assert "stream_id" in COMMANDS_JS
    assert "goal'" in MESSAGES_JS
    assert "source.addEventListener('goal'" in MESSAGES_JS
    assert "source.addEventListener('goal_continue'" in MESSAGES_JS
    # #6962 added 'stop' to this busy-command passthrough list so a busy /stop
    # cancels immediately. Assert /goal's membership rather than the exact list
    # literal, so adding another passthrough command does not fail this test.
    _passthrough = re.search(
        r"if\(_pc&&\[([^\]]*)\]\.includes\(_pc\.name\)\)", MESSAGES_JS
    )
    assert _passthrough, "busy-command passthrough list not found in messages.js"
    assert "'goal'" in _passthrough.group(1)
    assert "queueSessionMessage" in MESSAGES_JS


def test_frontend_goal_evaluating_state_uses_calm_composer_indicator():
    assert "const goalState=String(d.state||'').trim();" in MESSAGES_JS
    assert "t('goal_evaluating_progress')" in MESSAGES_JS
    assert "if(goalState==='evaluating')" in MESSAGES_JS
    assert "setComposerStatus(goalEvaluatingMessage);" in MESSAGES_JS
    assert "return;" in MESSAGES_JS


def test_goal_kickoff_forwards_explicit_model_pick_to_resolver(monkeypatch, tmp_path):
    """#6703: /api/goal must carry explicit_model_pick to the model resolver.

    Without it a persisted cross-provider pick (e.g. provider1:model1 chosen
    for the session) is treated as stale by _resolve_compatible_session_model_state
    and "repaired" back to the profile default mid-session, switching the
    provider while /goal runs.
    """
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def set(self, goal):
            state = FakeState()
            state.goal = goal
            return state

    class FakeSession:
        session_id = "sid-goal-explicit"
        profile = "default"
        workspace = str(tmp_path)
        model = "deepseek/deepseek-v4-flash"
        model_provider = "deepseek"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    resolver_kwargs = {}

    def fake_resolve(model, provider, **kwargs):
        resolver_kwargs.update(kwargs)
        return model, provider, False

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", fake_resolve)

    started = []

    def fake_start(session, **kwargs):
        started.append(kwargs)
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-explicit",
            "args": "ship the feature",
            "workspace": str(tmp_path),
            "model": "deepseek/deepseek-v4-flash",
            "model_provider": "deepseek",
            "explicit_model_pick": True,
        },
    )

    assert result["status"] == 200
    assert started and started[0]["model"] == "deepseek/deepseek-v4-flash"
    assert started[0]["model_provider"] == "deepseek"
    # The explicit-pick marker must reach the resolver so the persisted
    # cross-provider model is honored instead of reverted to the default.
    assert resolver_kwargs.get("explicit_model_pick") is True


def test_goal_kickoff_defaults_explicit_model_pick_false(monkeypatch, tmp_path):
    """#6703: without the marker the resolver receives explicit_model_pick=False."""
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def set(self, goal):
            state = FakeState()
            state.goal = goal
            return state

    class FakeSession:
        session_id = "sid-goal-default"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    resolver_kwargs = {}

    def fake_resolve(model, provider, **kwargs):
        resolver_kwargs.update(kwargs)
        return model, provider, False

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", fake_resolve)

    started = []

    def fake_start(session, **kwargs):
        started.append(kwargs)
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-default",
            "args": "ship the feature",
            "workspace": str(tmp_path),
            "model": "gpt-5.5",
            "model_provider": "openai-codex",
        },
    )

    assert result["status"] == 200
    assert resolver_kwargs.get("explicit_model_pick") is False


def test_frontend_goal_sends_explicit_model_pick():
    """#6703: cmdGoal must include explicit_model_pick in the /api/goal payload.

    Mirrors the chat/start marker (messages.js) so the server honors a
    persisted cross-provider session pick instead of reverting to the default.
    """
    goal_idx = COMMANDS_JS.find("function cmdGoal")
    assert goal_idx != -1
    goal_fn = COMMANDS_JS[goal_idx : COMMANDS_JS.find("\n}", goal_idx)]
    assert "explicit_model_pick:_explicitPick" in goal_fn
    assert "api('/api/goal'" in goal_fn
    assert "_isCrossProviderPick" in goal_fn
    assert "_readPendingSessionModel" in goal_fn


def test_goal_kickoff_stamps_explicit_pick_signature(monkeypatch, tmp_path):
    """#6703: /api/goal must stamp model_explicit_pick_signature on explicit picks.

    Parity with /api/chat/start (#5979): the streaming resolver preserves a
    custom-proxy vendor namespace on a cold catalog only when the persisted
    signature matches the current routing context. Without the stamp, a first
    /goal launch after a deliberate custom-provider pick loses the vendor
    namespace and the provider reverts to the profile default mid-session.
    """
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def set(self, goal):
            state = FakeState()
            state.goal = goal
            return state

    class FakeSession:
        session_id = "sid-goal-sig"
        profile = "default"
        workspace = str(tmp_path)
        model = "deepseek/deepseek-v4-flash"
        model_provider = "deepseek"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None
        model_explicit_pick_signature = None

    def fake_resolve(model, provider, **kwargs):
        return model, provider, False

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", fake_resolve)

    def fake_start(session, **kwargs):
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    session = FakeSession()
    monkeypatch.setattr(routes, "get_session", lambda sid: session)

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-sig",
            "args": "ship the feature",
            "workspace": str(tmp_path),
            "model": "deepseek/deepseek-v4-flash",
            "model_provider": "deepseek",
            "explicit_model_pick": True,
        },
    )

    assert result["status"] == 200
    from api.models import model_explicit_pick_signature as _mk_sig

    assert session.model_explicit_pick_signature == _mk_sig("deepseek/deepseek-v4-flash", "deepseek")


def test_goal_kickoff_does_not_stamp_signature_without_explicit_pick(monkeypatch, tmp_path):
    """#6703: without the marker no signature is stamped (parity with chat/start)."""
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.session_id = session_id
            self.default_max_turns = default_max_turns

        def set(self, goal):
            state = FakeState()
            state.goal = goal
            return state

    class FakeSession:
        session_id = "sid-goal-nosig"
        profile = "default"
        workspace = str(tmp_path)
        model = "deepseek/deepseek-v4-flash"
        model_provider = "deepseek"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None
        model_explicit_pick_signature = "stale-previous-sig"

    def fake_resolve(model, provider, **kwargs):
        return model, provider, False

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", fake_resolve)

    def fake_start(session, **kwargs):
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    session = FakeSession()
    monkeypatch.setattr(routes, "get_session", lambda sid: session)

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-nosig",
            "args": "ship the feature",
            "workspace": str(tmp_path),
            "model": "deepseek/deepseek-v4-flash",
            "model_provider": "deepseek",
        },
    )

    assert result["status"] == 200
    # A non-explicit kickoff leaves any prior signature untouched (chat-start parity).
    assert session.model_explicit_pick_signature == "stale-previous-sig"


def test_frontend_goal_consumes_pending_model_marker():
    """#6703/#6705: cmdGoal must consume the one-shot pending session-model marker.

    Mirrors the chat/start path (messages.js) so a later /goal with an unchanged
    dropdown isn't treated as an explicit pick. The consume-clear is deferred to
    AFTER a successful kickoff (r.stream_id) and gated on a re-read of the stored
    marker that still matches the captured model/provider (#6705), so a control
    command (e.g. /goal status, which never produces a stream_id) leaves the
    marker intact for the next real send.
    """
    goal_idx = COMMANDS_JS.find("function cmdGoal")
    assert goal_idx != -1
    goal_fn = COMMANDS_JS[goal_idx : COMMANDS_JS.find("\n}", goal_idx)]
    assert "_clearPendingSessionModel(activeSid)" in goal_fn
    assert "_pendingPickMatch && typeof _readPendingSessionModel==='function' && typeof _clearPendingSessionModel==='function'" in goal_fn
    # The consume-clear must come AFTER the kickoff guard: a control command
    # (no stream_id) returns before reaching it.
    assert goal_fn.index("_clearPendingSessionModel(activeSid)") > goal_fn.index("if(!r||!r.stream_id)return;")
    # Re-check: the marker is re-read and only cleared while it still matches
    # the captured model/provider.
    assert "_stillPending.model===_goalModel" in goal_fn
    assert "_stillPending.model_provider" in goal_fn


def test_frontend_goal_control_command_keeps_pending_marker():
    """#6705: a control-only /goal (e.g. `/goal status`) must NOT consume the
    pending explicit-pick marker.

    The server skips model resolution for control commands (api/routes.py
    will_kickoff excludes status/pause/resume/clear/stop/done), so clearing the
    marker before the request would drop the explicit pick without using it and
    the next real send would revert to the default model. The marker must
    survive the control round-trip and still be read for the next kickoff.
    """
    goal_idx = COMMANDS_JS.find("function cmdGoal")
    assert goal_idx != -1
    goal_fn = COMMANDS_JS[goal_idx : COMMANDS_JS.find("\n}", goal_idx)]

    # 1) No clear may run before the /api/goal request: the marker must
    #    survive a control command.
    pre_request = goal_fn.split("const r=await api('/api/goal'")[0]
    assert "_clearPendingSessionModel" not in pre_request, (
        "the pending explicit-pick marker must NOT be cleared before /api/goal — "
        "a control command like /goal status never kicks off, so a pre-request "
        "clear would drop the pick without using it (#6705)"
    )

    # 2) The consume-clear sits after the kickoff guard (r.stream_id present).
    post_request = goal_fn.split("const r=await api('/api/goal'")[1]
    assert "if(!r||!r.stream_id)return;" in post_request
    assert "_clearPendingSessionModel(activeSid)" in post_request
    assert post_request.index("if(!r||!r.stream_id)return;") < post_request.index("_clearPendingSessionModel(activeSid)")

    # 3) The marker is re-read and only cleared while it still matches the
    #    captured model/provider.
    assert "_stillPending=_readPendingSessionModel(activeSid)" in post_request
    assert re.search(r"_stillPending\.model\s*===\s*_goalModel", post_request)
    assert re.search(r"_stillPending\.model_provider", post_request)
    assert re.search(r"_clearPendingSessionModel\(activeSid\)", post_request)


_CONTRACT_GOAL_TEXT = (
    "Ship the export endpoint\n"
    "outcome: GET /export returns CSV for every active account\n"
    "verification: uv run pytest tests/test_export.py passes and the response shows a CSV header\n"
    "constraints: existing export tests stay unchanged\n"
    "boundaries: api/export.py and tests/test_export.py only\n"
    "stop when: the schema needs a migration"
)


def test_goal_command_payload_parses_inline_contract_fields(monkeypatch, tmp_path):
    """Inline contract lines become the goal's contract, not part of the goal text."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    payload = webui_goals.goal_command_payload("sid-contract", _CONTRACT_GOAL_TEXT)
    state = webui_goals._manager("sid-contract").state

    assert payload["ok"] is True
    assert payload["kickoff_prompt"] == _CONTRACT_GOAL_TEXT
    assert state.goal == "Ship the export endpoint"
    assert state.contract.outcome == "GET /export returns CSV for every active account"
    assert state.contract.verification.startswith("uv run pytest tests/test_export.py passes")
    assert state.contract.constraints == "existing export tests stay unchanged"
    assert state.contract.boundaries == "api/export.py and tests/test_export.py only"
    assert state.contract.stop_when == "the schema needs a migration"


def test_goal_command_payload_keeps_plain_goal_without_contract(monkeypatch):
    """Plain goal text is still passed through unchanged with no contract."""
    from api import goals as webui_goals

    calls = []

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = None

        def set(self, goal, **kwargs):
            calls.append((goal, kwargs))
            return SimpleNamespace(goal=goal, max_turns=20)

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    payload = webui_goals.goal_command_payload("sid-plain", "fix: the flaky test")

    assert payload["kickoff_prompt"] == "fix: the flaky test"
    assert calls == [("fix: the flaky test", {})]


def test_goal_gate_command_is_refused_and_keeps_goal(monkeypatch, tmp_path):
    """/goal gate … never replaces the goal, adds a gate, or kicks off a turn."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    webui_goals.goal_command_payload("sid-gate", "ship the feature")
    for args in ("gate add uv run pytest", "gate", "GATE list"):
        payload = webui_goals.goal_command_payload("sid-gate", args)
        assert payload["ok"] is False
        assert payload["error"] == "unsupported_gate"
        assert "kickoff_prompt" not in payload or not payload["kickoff_prompt"]

    state = webui_goals._manager("sid-gate").state
    assert state.goal == "ship the feature"
    assert not state.gates


def test_goal_command_payload_keeps_contract_of_long_goal(monkeypatch, tmp_path):
    """Contract lines after a long headline still reach the contract, not the truncated goal."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    headline = "Ship the export endpoint " + "with careful detail " * 120

    webui_goals.goal_command_payload("sid-long", headline + "\nverification: pytest passes")
    state = webui_goals._manager("sid-long").state

    assert state.goal == headline.strip()
    assert "verification:" not in state.goal
    assert state.contract.verification == "pytest passes"


def test_legacy_profile_goal_manager_stores_inline_contract(monkeypatch, tmp_path):
    """The explicit-DB fallback manager keeps the parsed contract too."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)

    webui_goals.goal_command_payload("sid-legacy", _CONTRACT_GOAL_TEXT, profile_home=tmp_path)
    mgr = webui_goals._manager("sid-legacy", profile_home=tmp_path)

    assert isinstance(mgr, webui_goals._LegacyProfileGoalManager)
    assert mgr.state.goal == "Ship the export endpoint"
    assert mgr.state.contract.stop_when == "the schema needs a migration"


def test_legacy_profile_goal_manager_judges_and_continues_with_contract(monkeypatch, tmp_path):
    """The fallback manager's judge and continuation prompt both see every contract field."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    judged = []

    def fake_judge(goal, response, **kwargs):
        judged.append((goal, kwargs.get("contract")))
        return "continue", "not yet", False, None, False

    monkeypatch.setattr(webui_goals, "judge_goal", fake_judge)
    webui_goals.goal_command_payload("sid-legacy-judge", _CONTRACT_GOAL_TEXT, profile_home=tmp_path)
    mgr = webui_goals._manager("sid-legacy-judge", profile_home=tmp_path)

    result = mgr.evaluate_after_turn("working on it")

    goal, contract = judged[0]
    assert goal == "Ship the export endpoint"
    assert contract.outcome == "GET /export returns CSV for every active account"
    assert contract.verification.startswith("uv run pytest tests/test_export.py passes")
    assert contract.constraints == "existing export tests stay unchanged"
    assert contract.boundaries == "api/export.py and tests/test_export.py only"
    assert contract.stop_when == "the schema needs a migration"
    prompt = result["continuation_prompt"]
    for line in _CONTRACT_GOAL_TEXT.splitlines()[1:]:
        assert line.split(": ", 1)[1] in prompt


def test_goal_command_payload_double_dash_sets_goal_starting_with_control_word(monkeypatch):
    """`/goal -- <text>` sets goal text that starts with gate or another control word."""
    from api import goals as webui_goals

    calls = []

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = None

        def set(self, goal, **kwargs):
            calls.append(goal)
            return SimpleNamespace(goal=goal, max_turns=20)

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    gate_goal = webui_goals.goal_command_payload("sid-dash", "-- gate the release behind a flag")
    pause_goal = webui_goals.goal_command_payload("sid-dash", "-- pause the cron")

    assert gate_goal["ok"] is True and gate_goal["kickoff_prompt"] == "gate the release behind a flag"
    assert pause_goal["ok"] is True and pause_goal["kickoff_prompt"] == "pause the cron"
    assert calls == ["gate the release behind a flag", "pause the cron"]


@pytest.mark.parametrize("adapter_mode", ["", "legacy-journal", "runner-local"])
def test_goal_endpoint_refuses_gate_without_kickoff_or_goal_change(monkeypatch, tmp_path, adapter_mode):
    """POST /api/goal `gate add …` is a 400 refusal before any kickoff setup, in every adapter mode."""
    from api import goals as webui_goals
    from api import routes

    existing = SimpleNamespace(
        goal="ship the feature", status="active", turns_used=0, max_turns=20,
        last_verdict=None, last_reason=None, paused_reason=None, gates=[],
    )
    set_calls = []

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = existing

        def set(self, goal, **kwargs):
            set_calls.append(goal)
            raise AssertionError("a gate command must not set the goal")

    class FakeSession:
        session_id = "sid-goal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    def fail(*_args, **_kwargs):
        raise AssertionError("kickoff setup must not run for /goal gate")

    session = FakeSession()
    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", adapter_mode)
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: session)
    monkeypatch.setattr(routes, "resolve_trusted_workspace", fail)
    monkeypatch.setattr(routes, "_resolve_compatible_session_model_state", fail)
    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fail)
    monkeypatch.setattr(routes, "build_runtime_adapter", fail, raising=False)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(
        object(),
        {
            "session_id": "sid-goal-route",
            "args": "gate add uv run pytest tests/test_export.py",
            "workspace": str(tmp_path),
            "model": "gpt-5.5",
            "model_provider": "openai-codex",
            "explicit_model_pick": True,
        },
    )

    assert result["status"] == 400
    assert result["payload"]["ok"] is False
    assert result["payload"]["error"] == "unsupported_gate"
    assert "/goal gate is not supported" in result["payload"]["message"]
    assert "stream_id" not in result["payload"]
    assert "kickoff_prompt" not in result["payload"]
    assert set_calls == []
    assert existing.goal == "ship the feature" and existing.gates == []
    assert not hasattr(session, "model_explicit_pick_signature")


# ── /subgoal tests ──────────────────────────────────────────────────────────


def test_subgoal_command_payload_add_list_remove_clear(monkeypatch, tmp_path):
    """The backend helper mirrors gateway /subgoal add/list/remove/clear."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    webui_goals.goal_command_payload("sid-subgoal", "ship the feature")

    # Add two criteria.
    added1 = webui_goals.subgoal_command_payload("sid-subgoal", "add type hints")
    assert added1["ok"] is True
    assert added1["action"] == "add"
    assert added1["message_key"] == "subgoal_added"
    assert added1["message_args"] == [1, "add type hints"]
    assert "Added subgoal 1: add type hints" in added1["message"]

    added2 = webui_goals.subgoal_command_payload("sid-subgoal", "write docs")
    assert added2["message_args"] == [2, "write docs"]

    # Bare /subgoal lists criteria.
    listed = webui_goals.subgoal_command_payload("sid-subgoal", "")
    assert listed["ok"] is True
    assert listed["action"] == "list"
    assert "ship the feature" in listed["message"]
    assert "1. add type hints" in listed["message"]
    assert "2. write docs" in listed["message"]

    # Remove by index.
    removed = webui_goals.subgoal_command_payload("sid-subgoal", "remove 1")
    assert removed["ok"] is True
    assert removed["action"] == "remove"
    assert removed["message_key"] == "subgoal_removed"
    assert removed["message_args"] == [1, "add type hints"]

    # Clear remaining.
    cleared = webui_goals.subgoal_command_payload("sid-subgoal", "clear")
    assert cleared["ok"] is True
    assert cleared["action"] == "clear"
    assert cleared["message_key"] == "subgoal_cleared"
    # Only the count crosses the wire; each locale owns its plural form.
    assert cleared["message_args"] == [1]

    # Parent goal is still intact.
    state = webui_goals._manager("sid-subgoal").state
    assert state.goal == "ship the feature"
    assert state.subgoals == []


def test_subgoal_command_payload_no_goal_error(monkeypatch, tmp_path):
    """Without an active goal every subcommand returns no_goal."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    for args in ("", "add something", "remove 1", "clear"):
        payload = webui_goals.subgoal_command_payload("sid-nogoal", args)
        assert payload["ok"] is False
        assert payload["error"] == "no_goal"
        assert payload["message_key"] == "goal_no_goal"


def test_subgoal_command_payload_invalid_index_errors(monkeypatch, tmp_path):
    """remove with a bad index returns invalid_index and changes nothing."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    webui_goals.goal_command_payload("sid-badidx", "ship the feature")
    webui_goals.subgoal_command_payload("sid-badidx", "criterion one")

    not_int = webui_goals.subgoal_command_payload("sid-badidx", "remove abc")
    assert not_int["ok"] is False
    assert not_int["error"] == "invalid_index"
    assert not_int["message_key"] == "subgoal_remove_not_int"

    out_of_range = webui_goals.subgoal_command_payload("sid-badidx", "remove 5")
    assert out_of_range["ok"] is False
    assert out_of_range["error"] == "invalid_index"
    assert out_of_range["message_key"] == "subgoal_remove_out_of_range"
    assert out_of_range["message_args"] == [1]

    no_rest = webui_goals.subgoal_command_payload("sid-badidx", "remove")
    assert no_rest["ok"] is False
    assert no_rest["error"] == "usage"
    assert no_rest["message_key"] == "subgoal_usage_remove"

    # State is untouched.
    state = webui_goals._manager("sid-badidx").state
    assert state.subgoals == ["criterion one"]


def test_subgoal_command_payload_persists_after_reopen(monkeypatch, tmp_path):
    """Subgoals survive a manager reload (state.db round-trip)."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    webui_goals.goal_command_payload("sid-persist", "ship the feature")
    webui_goals.subgoal_command_payload("sid-persist", "add type hints")
    webui_goals.subgoal_command_payload("sid-persist", "write docs")

    # Fresh manager instance reads the same state from disk.
    mgr = webui_goals._manager("sid-persist")
    assert mgr.state.subgoals == ["add type hints", "write docs"]
    assert mgr.state.goal == "ship the feature"


def test_subgoal_command_payload_named_profile_isolation(monkeypatch, tmp_path):
    """Subgoals on profile A are invisible to profile B."""
    from api import goals as webui_goals
    native_goals = _native_goal_impl(monkeypatch)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    __import__("hermes_state")

    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"

    webui_goals.goal_command_payload("shared-session", "goal-a", profile_home=home_a)
    webui_goals.goal_command_payload("shared-session", "goal-b", profile_home=home_b)
    webui_goals.subgoal_command_payload("shared-session", "criterion-a", profile_home=home_a)

    state_a = webui_goals.goal_state_snapshot("shared-session", profile_home=home_a)
    state_b = webui_goals.goal_state_snapshot("shared-session", profile_home=home_b)
    assert state_a.subgoals == ["criterion-a"]
    assert state_b.subgoals == []

    listed_a = webui_goals.subgoal_command_payload("shared-session", "", profile_home=home_a)
    listed_b = webui_goals.subgoal_command_payload("shared-session", "", profile_home=home_b)
    assert "1. criterion-a" in listed_a["message"]
    assert "1. criterion-a" not in listed_b["message"]


def _native_subgoal_route(monkeypatch, tmp_path, session_id):
    """Wire the real /api/subgoal handler to one disposable native profile."""
    from api import routes

    home = tmp_path / "profile"
    sid = session_id

    class FakeSession:
        session_id = sid
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setattr(routes, "get_session", lambda *_args, **_kwargs: FakeSession())
    monkeypatch.setattr(
        routes,
        "j",
        lambda _handler, payload, status=200, **_kwargs: {"status": status, "payload": payload},
    )
    monkeypatch.setattr("api.profiles.get_hermes_home_for_profile", lambda _profile: home)
    monkeypatch.delenv("HERMES_WEBUI_RUNTIME_ADAPTER", raising=False)
    return home


@pytest.mark.parametrize("verdict", ["continue", "done"])
def test_native_subgoal_edit_survives_concurrent_turn_evaluation(monkeypatch, tmp_path, verdict):
    """The normal native manager retains a criterion accepted through the real handler."""
    from api import goals as webui_goals
    from api import routes

    native_goals = _native_goal_impl(monkeypatch)
    sid = f"sid-native-race-{verdict}"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()

    webui_goals.goal_command_payload(sid, "ship the feature", profile_home=home)
    webui_goals.subgoal_command_payload(sid, "first criterion", profile_home=home)
    mgr = webui_goals._manager(sid, profile_home=home)
    assert isinstance(mgr, webui_goals._ProfileGoalManager)

    def fake_judge(goal, response, **kwargs):
        # The slow judge must not hold the mutation lock.
        assert not webui_goals._GOAL_STATE_LOCK.locked()
        accepted = routes._handle_subgoal_command(
            object(), {"session_id": sid, "args": "added while judging"}
        )
        assert accepted["status"] == 200
        assert accepted["payload"]["ok"] is True
        reason = "looks complete" if verdict == "done" else "not yet"
        return verdict, reason, False, None, False

    monkeypatch.setattr(native_goals, "judge_goal", fake_judge)
    decision = mgr.evaluate_after_turn("finished")

    state = webui_goals._manager(sid, profile_home=home).state
    assert state.subgoals == ["first criterion", "added while judging"]
    assert state.turns_used == 1
    assert state.status == "active"
    assert decision["status"] == "active"
    assert decision["should_continue"] is True
    assert decision["verdict"] == "continue"
    assert "added while judging" in decision["continuation_prompt"]


def test_native_subgoal_serial_remove_and_clear(monkeypatch, tmp_path):
    """The native wrapper keeps ordinary add/list/remove/clear controls working."""
    from api import goals as webui_goals

    native_goals = _native_goal_impl(monkeypatch)
    sid = "sid-native-serial"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()

    webui_goals.goal_command_payload(sid, "ship the feature", profile_home=home)
    assert webui_goals.subgoal_command_payload(sid, "first", profile_home=home)["ok"] is True
    assert webui_goals.subgoal_command_payload(sid, "second", profile_home=home)["ok"] is True
    assert webui_goals.subgoal_command_payload(sid, "remove 1", profile_home=home)["ok"] is True
    assert webui_goals._manager(sid, profile_home=home).state.subgoals == ["second"]
    assert webui_goals.subgoal_command_payload(sid, "clear", profile_home=home)["ok"] is True
    state = webui_goals._manager(sid, profile_home=home).state
    assert state.subgoals == []
    assert state.goal == "ship the feature"


def test_native_goal_preserves_wait_verdict_with_midjudge_criterion(monkeypatch, tmp_path):
    """A native wait still parks the goal and retains a criterion added while judging."""
    from api import goals as webui_goals
    from api import routes

    native_goals = _native_goal_impl(monkeypatch)
    sid = "sid-native-wait-race"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    webui_goals.goal_command_payload(sid, "ship the feature", profile_home=home)
    webui_goals.subgoal_command_payload(sid, "first criterion", profile_home=home)

    def fake_judge(*_args, **_kwargs):
        accepted = routes._handle_subgoal_command(
            object(), {"session_id": sid, "args": "added while judging"}
        )
        assert accepted["status"] == 200 and accepted["payload"]["ok"] is True
        return "wait", "rate limited", False, {"seconds": 30}, False

    monkeypatch.setattr(native_goals, "judge_goal", fake_judge)
    decision = webui_goals._manager(sid, profile_home=home).evaluate_after_turn("working")

    state = webui_goals._manager(sid, profile_home=home).state
    assert state.status == "active"
    assert state.waiting_until > 0
    assert state.waiting_reason == "rate limited"
    assert state.subgoals == ["first criterion", "added while judging"]
    assert decision["verdict"] == "wait"
    assert decision["should_continue"] is False


def test_native_goal_preserves_blocked_verdict_with_midjudge_criterion(monkeypatch, tmp_path):
    """A native blocked verdict still pauses instead of completing."""
    from api import goals as webui_goals
    from api import routes

    native_goals = _native_goal_impl(monkeypatch)
    sid = "sid-native-blocked-race"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    webui_goals.goal_command_payload(sid, "ship the feature", profile_home=home)
    webui_goals.subgoal_command_payload(sid, "first criterion", profile_home=home)

    def fake_judge(*_args, **_kwargs):
        accepted = routes._handle_subgoal_command(
            object(), {"session_id": sid, "args": "added while judging"}
        )
        assert accepted["status"] == 200 and accepted["payload"]["ok"] is True
        return "blocked", "needs input", False, None, False

    monkeypatch.setattr(native_goals, "judge_goal", fake_judge)
    decision = webui_goals._manager(sid, profile_home=home).evaluate_after_turn("working")

    state = webui_goals._manager(sid, profile_home=home).state
    assert state.status == "paused"
    assert state.last_verdict == "blocked"
    assert state.subgoals == ["first criterion", "added while judging"]
    assert decision["status"] == "paused"
    assert decision["verdict"] == "blocked"
    assert decision["should_continue"] is False


@pytest.mark.parametrize("verdict", ["continue", "done"])
def test_native_goal_preserves_turn_budget_with_midjudge_criterion(monkeypatch, tmp_path, verdict):
    """A native verdict at the turn limit still pauses and retains newer criteria."""
    from api import goals as webui_goals
    from api import routes

    native_goals = _native_goal_impl(monkeypatch)
    sid = "sid-native-budget-race"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()
    mgr = webui_goals._manager(sid, profile_home=home)
    mgr.set("ship the feature", max_turns=1)
    webui_goals.subgoal_command_payload(sid, "first criterion", profile_home=home)

    def fake_judge(*_args, **_kwargs):
        accepted = routes._handle_subgoal_command(
            object(), {"session_id": sid, "args": "added while judging"}
        )
        assert accepted["status"] == 200 and accepted["payload"]["ok"] is True
        return verdict, "not yet", False, None, False

    monkeypatch.setattr(native_goals, "judge_goal", fake_judge)
    decision = webui_goals._manager(sid, profile_home=home).evaluate_after_turn("working")

    state = webui_goals._manager(sid, profile_home=home).state
    assert state.status == "paused"
    assert state.turns_used == 1
    assert "turn budget exhausted" in state.paused_reason
    assert state.subgoals == ["first criterion", "added while judging"]
    assert decision["status"] == "paused"
    assert decision["should_continue"] is False


def test_native_goal_still_finishes_when_criteria_are_unchanged(monkeypatch, tmp_path):
    """Control: a stable native criteria list still permits a done verdict."""
    from api import goals as webui_goals

    native_goals = _native_goal_impl(monkeypatch)
    sid = "sid-native-stable"
    home = _native_subgoal_route(monkeypatch, tmp_path, sid)
    webui_goals._DB_CACHE.clear()
    native_goals._DB_CACHE.clear()

    webui_goals.goal_command_payload(sid, "ship the feature", profile_home=home)
    webui_goals.subgoal_command_payload(sid, "only criterion", profile_home=home)
    mgr = webui_goals._manager(sid, profile_home=home)
    assert isinstance(mgr, webui_goals._ProfileGoalManager)

    monkeypatch.setattr(
        native_goals,
        "judge_goal",
        lambda *_args, **_kwargs: ("done", "looks complete", False, None, False),
    )
    decision = mgr.evaluate_after_turn("finished")

    state = webui_goals._manager(sid, profile_home=home).state
    assert state.status == "done"
    assert state.subgoals == ["only criterion"]
    assert state.turns_used == 1
    assert decision["status"] == "done"
    assert decision["verdict"] == "done"


def test_subgoal_command_payload_parent_goal_budget_stream_unchanged(monkeypatch, tmp_path):
    """Adding a subgoal never replaces the parent goal, changes the budget, or starts a stream."""
    from api import goals as webui_goals
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    webui_goals.goal_command_payload("sid-parent", "ship the feature")
    before = webui_goals.goal_state_snapshot("sid-parent")
    before_stream = getattr(before, "active_stream_id", None)

    payload = webui_goals.subgoal_command_payload("sid-parent", "add type hints")

    assert payload["ok"] is True
    assert "kickoff_prompt" not in payload or not payload["kickoff_prompt"]
    assert "stream_id" not in payload

    after = webui_goals.goal_state_snapshot("sid-parent")
    assert after.goal == before.goal
    assert after.max_turns == before.max_turns
    assert after.turns_used == before.turns_used
    assert after.status == before.status
    assert getattr(after, "active_stream_id", None) == before_stream


def test_subgoal_command_payload_older_manager_returns_unsupported(monkeypatch, tmp_path):
    """A manager without subgoal methods returns explicit unsupported, not a state change."""
    from api import goals as webui_goals

    class OldGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = SimpleNamespace(
                goal="ship it", status="active", turns_used=0, max_turns=20,
                last_verdict=None, last_reason=None, paused_reason=None,
            )

        def has_goal(self):
            return True

    monkeypatch.setattr(webui_goals, "GoalManager", OldGoalManager)
    monkeypatch.setattr(webui_goals, "_default_max_turns", lambda: 20)

    payload = webui_goals.subgoal_command_payload("sid-old", "add criterion")
    assert payload["ok"] is False
    assert payload["error"] == "unsupported"
    assert "not supported by the installed Agent version" in payload["message"]


def test_subgoal_endpoint_runner_owned_returns_unsupported(monkeypatch, tmp_path):
    """Runner-owned goals refuse /subgoal explicitly (no silent local fallback)."""
    from api import goals as webui_goals
    from api import routes

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = SimpleNamespace(
                goal="ship it", status="active", turns_used=0, max_turns=20,
                last_verdict=None, last_reason=None, paused_reason=None,
            )

        def has_goal(self):
            return True

    class FakeSession:
        session_id = "sid-runner"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setenv("HERMES_WEBUI_RUNTIME_ADAPTER", "runner-local")
    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_subgoal_command(
        object(), {"session_id": "sid-runner", "args": "add criterion"}
    )

    assert result["status"] == 501
    assert result["payload"]["ok"] is False
    assert result["payload"]["status"] == "unsupported"
    assert "not supported by the runner backend" in result["payload"]["error"]


def test_subgoal_endpoint_add_dispatches_and_returns_payload(monkeypatch, tmp_path):
    """POST /api/subgoal validates session/profile and returns the subgoal payload."""
    from api import goals as webui_goals
    from api import routes

    class FakeState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20
        last_verdict = None
        last_reason = None
        paused_reason = None
        subgoals = ["criterion one"]

    class FakeGoalManager:
        def __init__(self, session_id, default_max_turns=20):
            self.state = FakeState()

        def has_goal(self):
            return True

        def add_subgoal(self, text):
            self.state.subgoals.append(text)
            return text

        def remove_subgoal(self, index_1based):
            idx = int(index_1based) - 1
            if idx < 0 or idx >= len(self.state.subgoals):
                raise IndexError("index out of range")
            return self.state.subgoals.pop(idx)

        def clear_subgoals(self):
            prev = len(self.state.subgoals)
            self.state.subgoals = []
            return prev

        def render_subgoals(self):
            return "\n".join(f"- {i}. {t}" for i, t in enumerate(self.state.subgoals, 1))

        def status_line(self):
            return f"⊙ Goal (active, 0/20 turns): {self.state.goal}"

    class FakeSession:
        session_id = "sid-subgoal-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    monkeypatch.setattr(webui_goals, "GoalManager", FakeGoalManager)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_subgoal_command(
        object(), {"session_id": "sid-subgoal-route", "args": "add type hints"}
    )

    assert result["status"] == 200
    assert result["payload"]["ok"] is True
    assert result["payload"]["action"] == "add"
    assert "kickoff_prompt" not in result["payload"]
    assert "stream_id" not in result["payload"]


def test_frontend_has_subgoal_slash_command_and_route():
    """The /subgoal slash command and /api/subgoal route are wired."""
    assert "{name:'subgoal'" in COMMANDS_JS
    assert "subArgs:['remove','clear']" in COMMANDS_JS
    assert "function cmdSubgoal" in COMMANDS_JS
    assert "api('/api/subgoal'" in COMMANDS_JS
    assert 'if parsed.path == "/api/subgoal"' in ROUTES_PY
    assert "return _handle_subgoal_command(handler, body)" in ROUTES_PY
    assert "subgoal_command_payload" in ROUTES_PY
    # /subgoal is a busy-safe control: it must pass through while a stream runs.
    _passthrough = re.search(
        r"if\(_pc&&\[([^\]]*)\]\.includes\(_pc\.name\)\)", MESSAGES_JS
    )
    assert _passthrough, "busy-command passthrough list not found in messages.js"
    assert "'subgoal'" in _passthrough.group(1)


def test_goal_endpoint_stores_inline_contract_and_kicks_off_with_contract(monkeypatch, tmp_path):
    """POST /api/goal with contract lines stores the contract and starts the first turn with it."""
    from api import goals as webui_goals
    from api import routes
    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")

    class FakeSession:
        session_id = "sid-goal-contract-route"
        profile = "default"
        workspace = str(tmp_path)
        model = "gpt-5.5"
        model_provider = "openai-codex"
        messages = []
        context_messages = []
        pending_user_message = None
        active_stream_id = None

    started = []
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_WEBUI_RUNTIME_ADAPTER", raising=False)
    monkeypatch.setattr("api.profiles.get_hermes_home_for_profile", lambda _profile: None)
    monkeypatch.setattr(routes, "get_session", lambda sid: FakeSession())
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda workspace, **_kw: tmp_path)
    monkeypatch.setattr(routes, "webui_gateway_chat_enabled", lambda _cfg: False)
    monkeypatch.setattr(routes, "get_config", lambda: {})
    monkeypatch.setattr(
        routes,
        "_resolve_compatible_session_model_state",
        lambda model, provider, **_: (model, provider, False),
    )

    def fake_start(session, **kwargs):
        started.append(kwargs)
        return {"stream_id": "goal-stream", "session_id": session.session_id, "pending_started_at": 123.0}

    monkeypatch.setattr(routes, "_start_chat_stream_for_session", fake_start)
    monkeypatch.setattr(routes, "j", lambda handler, payload, status=200, **kwargs: {"status": status, "payload": payload})

    result = routes._handle_goal_command(
        object(),
        {"session_id": "sid-goal-contract-route", "args": _CONTRACT_GOAL_TEXT, "workspace": str(tmp_path)},
    )
    state = webui_goals._manager("sid-goal-contract-route").state

    assert result["status"] == 200
    assert started and started[0]["msg"] == _CONTRACT_GOAL_TEXT
    assert state.goal == "Ship the export endpoint"
    assert state.contract.verification.startswith("uv run pytest tests/test_export.py passes")
    assert state.contract.stop_when == "the schema needs a migration"


# --- Round 6: review findings on the /subgoal surface ---------------------


def test_legacy_profile_goal_manager_judges_and_continues_with_subgoals(monkeypatch, tmp_path):
    """A legacy goal's /subgoal criteria reach BOTH the judge and the continuation prompt.

    Saving criteria is not support: if the judge never sees them the goal can be
    reported done with every criterion unmet, and if the continuation prompt omits
    them the agent never works toward them.
    """
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    judged = []

    def fake_judge(goal, response, **kwargs):
        judged.append((goal, list(kwargs.get("subgoals") or [])))
        return "continue", "not yet", False, None, False

    monkeypatch.setattr(webui_goals, "judge_goal", fake_judge)
    webui_goals.goal_command_payload("sid-legacy-sub", "ship the feature", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-legacy-sub", "write the migration", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-legacy-sub", "update the docs", profile_home=tmp_path)

    mgr = webui_goals._manager("sid-legacy-sub", profile_home=tmp_path)
    result = mgr.evaluate_after_turn("working on it")

    assert judged[0] == ("ship the feature", ["write the migration", "update the docs"])
    prompt = result["continuation_prompt"]
    assert "write the migration" in prompt
    assert "update the docs" in prompt


def test_legacy_subgoal_edit_survives_concurrent_turn_evaluation(monkeypatch, tmp_path):
    """A /subgoal write landing mid-judge is not clobbered by the turn snapshot.

    The legacy fallback stores the whole goal as one meta row, so the turn manager
    must merge the stored criteria before writing back (and still persist its own
    turn counter).
    """
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    webui_goals.goal_command_payload("sid-legacy-race", "ship the feature", profile_home=tmp_path)

    def fake_judge(goal, response, **kwargs):
        # Simulates the user running /subgoal while this turn is being judged.
        webui_goals.subgoal_command_payload("sid-legacy-race", "added mid-turn", profile_home=tmp_path)
        return "continue", "not yet", False, None, False

    monkeypatch.setattr(webui_goals, "judge_goal", fake_judge)
    mgr = webui_goals._manager("sid-legacy-race", profile_home=tmp_path)
    mgr.evaluate_after_turn("working")

    state = webui_goals._manager("sid-legacy-race", profile_home=tmp_path).state
    assert state.subgoals == ["added mid-turn"]
    assert state.turns_used == 1


def test_subgoal_payload_reports_unsupported_when_state_lacks_subgoals(monkeypatch):
    """Every verb — including a bare listing — answers unsupported on an older GoalState.

    The legacy fallback defines the four methods regardless of the installed Agent,
    so a method-only capability check would let a bare /subgoal claim success while
    remove/clear reported no_goal.
    """
    from api import goals as webui_goals

    class NoSubgoalState:
        goal = "ship the feature"
        status = "active"
        turns_used = 0
        max_turns = 20

    class LegacyNoSubgoals:
        def __init__(self):
            self.state = NoSubgoalState()

        def has_goal(self):
            return True

        def status_line(self):
            return "⊙ Goal: ship the feature"

        def add_subgoal(self, text):
            raise RuntimeError("installed Agent does not support subgoals")

        def remove_subgoal(self, index):
            raise RuntimeError("installed Agent does not support subgoals")

        def clear_subgoals(self):
            raise RuntimeError("installed Agent does not support subgoals")

        def render_subgoals(self):
            return "(no subgoals)"

    monkeypatch.setattr(webui_goals, "_manager", lambda *a, **k: LegacyNoSubgoals())

    for args in ("", "a criterion", "remove 1", "clear"):
        payload = webui_goals.subgoal_command_payload("sid-nosub", args)
        assert payload["ok"] is False, args
        assert payload["error"] == "unsupported", args


def test_subgoal_cleared_locales_do_not_embed_english_noun():
    """Every locale owns its own clear wording; the server sends only the count."""
    i18n = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
    rows = [line for line in i18n.splitlines() if "subgoal_cleared:" in line]
    assert len(rows) >= 15, rows
    for row in rows:
        assert "(count, noun)" not in row, row
        assert "${noun}" not in row, row


def test_readme_documents_subgoal_command():
    """The user-facing workflow is documented next to /goal."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "/subgoal remove <index>" in readme
    assert "/subgoal clear" in readme
    assert "never start a run" in readme


def test_legacy_goal_does_not_finish_against_stale_criteria(monkeypatch, tmp_path):
    """A 'done' judged before a mid-turn /subgoal add must not close the goal.

    The judge only saw the criteria that existed when it started; reporting done
    would leave the criterion added during the call permanently unevaluated.
    """
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    webui_goals.goal_command_payload("sid-legacy-late", "ship the feature", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-legacy-late", "first criterion", profile_home=tmp_path)

    def fake_judge(goal, response, **kwargs):
        # The user adds a criterion while the judge runs, then the judge — which
        # only saw the first one — answers done.
        webui_goals.subgoal_command_payload(
            "sid-legacy-late", "added while judging", profile_home=tmp_path
        )
        return "done", "looks complete", False, None, False

    monkeypatch.setattr(webui_goals, "judge_goal", fake_judge)
    mgr = webui_goals._manager("sid-legacy-late", profile_home=tmp_path)
    result = mgr.evaluate_after_turn("finished")

    assert result["status"] == "active"
    assert result["should_continue"] is True
    assert result["verdict"] == "continue"
    state = webui_goals._manager("sid-legacy-late", profile_home=tmp_path).state
    assert state.status == "active"
    assert state.subgoals == ["first criterion", "added while judging"]


def test_legacy_goal_still_finishes_when_criteria_are_unchanged(monkeypatch, tmp_path):
    """Control: a done verdict with a stable criteria list still closes the goal."""
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    webui_goals.goal_command_payload("sid-legacy-done", "ship the feature", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-legacy-done", "only criterion", profile_home=tmp_path)

    def fake_judge(goal, response, **kwargs):
        return "done", "looks complete", False, None, False

    monkeypatch.setattr(webui_goals, "judge_goal", fake_judge)
    mgr = webui_goals._manager("sid-legacy-done", profile_home=tmp_path)
    result = mgr.evaluate_after_turn("finished")

    assert result["status"] == "done"
    assert result["verdict"] == "done"
    state = webui_goals._manager("sid-legacy-done", profile_home=tmp_path).state
    assert state.status == "done"
    assert state.subgoals == ["only criterion"]


def test_finish_helper_refuses_when_stored_criteria_changed(monkeypatch, tmp_path):
    """The done helper compares against the stored row, not the in-memory copy."""
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    webui_goals.goal_command_payload("sid-finish", "ship the feature", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-finish", "first criterion", profile_home=tmp_path)

    mgr = webui_goals._manager("sid-finish", profile_home=tmp_path)
    state = mgr.state

    # A criterion lands after the judge snapshot but before the completion write.
    webui_goals.subgoal_command_payload("sid-finish", "landed late", profile_home=tmp_path)

    assert mgr._finish_if_criteria_unchanged(state, ["first criterion"], "looks complete") is False
    assert state.status == "active"
    stored = webui_goals._manager("sid-finish", profile_home=tmp_path).state
    assert stored.status == "active"
    assert stored.subgoals == ["first criterion", "landed late"]


def test_finish_helper_saves_under_the_state_lock(monkeypatch, tmp_path):
    """The criteria comparison and the completion write must share one lock.

    Comparing outside the lock leaves a window where /subgoal adds a criterion
    between the read and the save; the save would then persist it together with
    status="done", so the goal stops without judging it.
    """
    from api import goals as webui_goals

    pytest.importorskip("hermes_cli.goals", reason="hermes-agent not installed")
    monkeypatch.setattr(webui_goals, "_native_profile_context_api", lambda _home: None)
    webui_goals.goal_command_payload("sid-lock", "ship the feature", profile_home=tmp_path)
    webui_goals.subgoal_command_payload("sid-lock", "only criterion", profile_home=tmp_path)

    mgr = webui_goals._manager("sid-lock", profile_home=tmp_path)
    state = mgr.state
    observed = []

    def spy_save(s):
        observed.append(webui_goals._GOAL_STATE_LOCK.locked())

    monkeypatch.setattr(mgr, "_save", spy_save)

    assert mgr._finish_if_criteria_unchanged(state, ["only criterion"], "ok") is True
    assert observed == [True], "the completion save must run while the state lock is held"
