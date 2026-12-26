"""Per-turn process environment overrides are restored correctly when turns overlap.

A chat turn mirrors its per-turn settings (working directory, session id and
similar: ``TERMINAL_CWD``, ``HERMES_SESSION_*``, ``HERMES_HOME`` ...) into
``os.environ``. Turns of different sessions, background workers and the
synchronous chat path overlap, so each variable must end up with the value of
the most recent owner that is still running, and return to its value from
before the first one once every owner has ended, whatever order they end in.

The first group drives ``api.streaming._ProcessEnvOverlay`` directly. The
second group runs real ``_run_agent_streaming`` turns in threads with a fake
agent that blocks inside ``run_conversation``, so the apply and release paths of
the actual worker are exercised (normal end, provider error, user cancel, and a
setup failure after the overrides were applied). The third group overlaps those
turns with the real background-worker scope, a value saved through
``_write_env_file`` and a real synchronous chat.
"""

from __future__ import annotations

import itertools
import os
import queue
import random
import sys
import threading
import types

import pytest


KEY_A = "WEBUI_TEST_TURN_ENV_A"
KEY_B = "WEBUI_TEST_TURN_ENV_B"
KEY_C = "WEBUI_TEST_TURN_ENV_C"


def _overlay(environ):
    from api.streaming import _ProcessEnvOverlay

    return _ProcessEnvOverlay(environ)


# ── helper: _ProcessEnvOverlay ──────────────────────────────────────────────


def test_single_turn_sets_then_restores_unset_variable():
    env = {}
    overlay = _overlay(env)
    overlay.apply("t1", {KEY_A: "alpha"})
    assert env == {KEY_A: "alpha"}
    overlay.release("t1")
    assert env == {}


def test_single_turn_restores_variable_the_process_already_had():
    env = {KEY_A: "base", "UNRELATED": "keep"}
    overlay = _overlay(env)
    overlay.apply("t1", {KEY_A: "alpha", KEY_B: "beta"})
    assert env == {KEY_A: "alpha", KEY_B: "beta", "UNRELATED": "keep"}
    overlay.release("t1")
    assert env == {KEY_A: "base", "UNRELATED": "keep"}


def _snapshot_restore_reference(environ, overrides):
    """The previous per-turn pattern: snapshot, update, restore."""
    old = {key: environ.get(key) for key in overrides}
    environ.update(overrides)

    def restore():
        for key, value in old.items():
            if value is None:
                environ.pop(key, None)
            else:
                environ[key] = value

    return restore


@pytest.mark.parametrize("seed", range(5))
def test_single_turn_matches_snapshot_restore(seed):
    rng = random.Random(seed)
    keys = [KEY_A, KEY_B, KEY_C, "TERMINAL_CWD", "HERMES_HOME"]
    start = {key: "pre-" + key for key in keys if rng.random() < 0.5}
    overrides = {key: "turn-" + key for key in keys if rng.random() < 0.7}

    old_env = dict(start)
    restore = _snapshot_restore_reference(old_env, overrides)
    new_env = dict(start)
    overlay = _overlay(new_env)
    overlay.apply("turn", overrides)
    assert new_env == old_env
    restore()
    overlay.release("turn")
    assert new_env == old_env == start


def test_two_overlapping_turns_first_started_ends_first():
    env = {}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "alpha"})
    overlay.apply("B", {KEY_A: "beta"})
    overlay.release("A")
    assert env[KEY_A] == "beta"  # B is still running and keeps its value
    overlay.release("B")
    assert KEY_A not in env


def test_two_overlapping_turns_last_started_ends_first():
    env = {}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "alpha"})
    overlay.apply("B", {KEY_A: "beta"})
    overlay.release("B")
    assert env[KEY_A] == "alpha"  # A is still running and gets its value back
    overlay.release("A")
    assert KEY_A not in env


@pytest.mark.parametrize("end_order", list(itertools.permutations("ABC")))
def test_three_overlapping_turns_any_end_order(end_order):
    env = {KEY_A: "base"}
    overlay = _overlay(env)
    values = {"A": "alpha", "B": "beta", "C": "gamma"}
    running = []
    for owner in "ABC":
        overlay.apply(owner, {KEY_A: values[owner]})
        running.append(owner)
        assert env[KEY_A] == values[owner]
    for owner in end_order:
        overlay.release(owner)
        running.remove(owner)
        expected = values[running[-1]] if running else "base"
        assert env[KEY_A] == expected
    assert env == {KEY_A: "base"}


def test_same_key_different_values_from_two_turns():
    env = {}
    overlay = _overlay(env)
    overlay.apply("turn-one", {KEY_A: "one", KEY_B: "one-b"})
    overlay.apply("turn-two", {KEY_A: "two", KEY_B: "two-b"})
    assert env == {KEY_A: "two", KEY_B: "two-b"}
    overlay.release("turn-two")
    assert env == {KEY_A: "one", KEY_B: "one-b"}
    overlay.apply("turn-two-again", {KEY_A: "two-again"})
    overlay.release("turn-one")
    assert env == {KEY_A: "two-again"}
    overlay.release("turn-two-again")
    assert env == {}


def test_preexisting_variable_is_restored_not_removed():
    env = {KEY_A: "base"}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "alpha"})
    overlay.apply("B", {KEY_A: "beta"})
    overlay.release("A")
    assert env[KEY_A] == "beta"
    overlay.release("B")
    assert env == {KEY_A: "base"}


def test_variable_set_by_only_one_of_two_turns():
    env = {KEY_C: "base-c"}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "alpha", KEY_B: "alpha-b", KEY_C: "alpha-c"})
    overlay.apply("B", {KEY_A: "beta"})
    assert env == {KEY_A: "beta", KEY_B: "alpha-b", KEY_C: "alpha-c"}
    overlay.release("A")
    # KEY_B / KEY_C were only A's: back to their own baselines.
    assert env == {KEY_A: "beta", KEY_C: "base-c"}
    overlay.release("B")
    assert env == {KEY_C: "base-c"}


def test_release_after_apply_fails_partway(monkeypatch):
    for key in (KEY_A, KEY_B):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(KEY_C, "base-c")
    overlay = _overlay(None)  # real os.environ
    owner = object()
    try:
        with pytest.raises(TypeError):
            # os.environ only accepts str values: the second key fails.
            overlay.apply(owner, {KEY_A: "alpha", KEY_B: 123, KEY_C: "never"})
        assert os.environ[KEY_A] == "alpha"
        assert os.environ[KEY_C] == "base-c"
    finally:
        overlay.release(owner)
    assert KEY_A not in os.environ
    assert KEY_B not in os.environ
    assert os.environ[KEY_C] == "base-c"


def test_turn_that_fails_while_another_runs_releases_in_finally():
    env = {}
    overlay = _overlay(env)
    overlay.apply("B", {KEY_A: "beta"})

    def failing_turn():
        overlay.apply("A", {KEY_A: "alpha"})
        try:
            raise RuntimeError("turn failed")
        finally:
            overlay.release("A")

    with pytest.raises(RuntimeError):
        failing_turn()
    assert env[KEY_A] == "beta"
    overlay.release("B")
    assert env == {}


def test_release_twice_is_a_noop():
    env = {KEY_A: "base"}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "alpha"})
    overlay.apply("B", {KEY_A: "beta"})
    overlay.release("A")
    overlay.release("A")
    assert env[KEY_A] == "beta"
    overlay.release("B")
    assert env[KEY_A] == "base"
    env[KEY_A] = "changed-later"
    overlay.release("B")
    overlay.release("A")
    overlay.release("never-applied")
    assert env == {KEY_A: "changed-later"}


@pytest.mark.parametrize("seed", range(20))
def test_random_interleavings_track_latest_running_turn(seed):
    rng = random.Random(seed)
    keys = [KEY_A, KEY_B, KEY_C]
    start = {key: "base-" + key for key in keys if rng.random() < 0.5}
    env = dict(start)
    overlay = _overlay(env)
    running = []  # [(owner, overrides)] in start order
    for step in range(rng.randint(4, 12)):
        if running and rng.random() < 0.45:
            owner, _ = running.pop(rng.randrange(len(running)))
            overlay.release(owner)
        else:
            overrides = {k: "t%d-%s" % (step, k) for k in keys if rng.random() < 0.6}
            owner = "t%d" % step
            overlay.apply(owner, overrides)
            running.append((owner, overrides))
        for key in keys:
            latest = [o[key] for _, o in running if key in o]
            assert env.get(key) == (latest[-1] if latest else start.get(key))
    for owner, _ in list(running):
        overlay.release(owner)
    assert env == start


# ── real _run_agent_streaming turns ─────────────────────────────────────────

FIXED_KEYS = (
    "TERMINAL_CWD",
    "HERMES_EXEC_ASK",
    "HERMES_SESSION_KEY",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_PLATFORM",
    "HERMES_SESSION_CHAT_ID",
    "HERMES_HOME",
)
WATCHED = (KEY_A, KEY_B) + FIXED_KEYS


class _FakeSession:
    def __init__(self, session_id, profile, workspace, stream_id):
        self.session_id = session_id
        self.title = session_id
        self.workspace = workspace
        self.model = "test-model"
        self.model_provider = None
        self.profile = profile
        self.personality = None
        self.messages = []
        self.context_messages = []
        self.tool_calls = []
        self.estimated_cost = None
        self.context_length = 0
        self.active_stream_id = stream_id
        self.pending_user_message = None
        self.pending_attachments = []
        self.pending_started_at = None
        self.llm_title_generated = True

    def save(self, *args, **kwargs):
        return None

    def compact(self):
        return {
            "session_id": self.session_id,
            "title": self.title,
            "workspace": self.workspace,
            "model": self.model,
            "created_at": 0,
            "updated_at": 0,
            "pinned": False,
            "archived": False,
            "project_id": None,
            "profile": self.profile,
            "estimated_cost": self.estimated_cost,
            "personality": self.personality,
        }


class _Gate:
    def __init__(self):
        self.started = threading.Event()
        self.proceed = threading.Event()
        self.seen = {}
        self.fail = False


@pytest.fixture
def turn_harness(tmp_path, monkeypatch):
    """Run real streaming turns whose agent blocks until the test lets it go."""
    from api import config as cfg
    from api import oauth, profiles, streaming

    # Every watched variable is put back at teardown, whatever the turns did.
    original_env = {key: os.environ.get(key) for key in WATCHED}

    homes, envs, sessions, gates = {}, {}, {}, {}

    class GatedAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs.get("session_id")
            self.session_db = kwargs.get("session_db")
            self._session_db = self.session_db
            self.session_estimated_cost_usd = None
            self.context_compressor = None
            self._last_error = None
            self.ephemeral_system_prompt = None

        def run_conversation(self, **kwargs):
            gate = gates[self.session_id]
            gate.seen = {key: os.environ.get(key) for key in WATCHED}
            gate.started.set()
            assert gate.proceed.wait(15), "test never released the turn"
            if gate.fail:
                raise RuntimeError("synthetic provider failure")
            history = list(kwargs.get("conversation_history") or [])
            return {
                "messages": history
                + [
                    {"role": "user", "content": kwargs.get("persist_user_message", "")},
                    {"role": "assistant", "content": "ok"},
                ]
            }

        def interrupt(self, _message=None):
            gates[self.session_id].proceed.set()

    fake_runtime_module = types.ModuleType("hermes_cli.runtime_provider")
    fake_runtime_module.resolve_runtime_provider = lambda requested=None, **_kw: {
        "provider": requested or "test-provider",
        "base_url": None,
    }
    fake_hermes_cli = types.ModuleType("hermes_cli")
    fake_hermes_cli.runtime_provider = fake_runtime_module
    fake_hermes_state = types.ModuleType("hermes_state")

    class _FakeSessionDB:
        def __init__(self, db_path=None):
            self.db_path = db_path

        def close(self):
            return None

    fake_hermes_state.SessionDB = _FakeSessionDB

    monkeypatch.setattr(streaming, "get_session", lambda sid: sessions[sid])
    monkeypatch.setattr(streaming, "_get_ai_agent", lambda: GatedAgent)
    monkeypatch.setattr(
        streaming,
        "resolve_model_provider",
        lambda _model, **_kw: ("test-model", "test-provider", None),
    )
    monkeypatch.setattr(streaming, "_maybe_schedule_title_refresh", lambda *a, **k: None)
    monkeypatch.setattr(profiles, "get_hermes_home_for_profile", lambda profile: homes[profile])
    monkeypatch.setattr(profiles, "get_profile_runtime_env", lambda home: dict(envs[str(home)]))
    # Turns only overlap when the Agent scopes its home per task (the legacy path
    # serialises whole turns). Stand in for that support so these tests run the
    # same with and without an installed Agent.
    home_override = types.SimpleNamespace(
        set_hermes_home_override=lambda _home: None,
        reset_hermes_home_override=lambda _token: None,
    )
    monkeypatch.setattr(profiles, "_resolve_hermes_home_override", lambda: home_override)
    monkeypatch.setattr(streaming, "_resolve_streaming_hermes_home_override", lambda: home_override)
    monkeypatch.setattr(profiles, "_skill_modules_support_profile_home", lambda _home: True)
    monkeypatch.setattr(
        oauth,
        "resolve_runtime_provider_with_anthropic_env_lock",
        lambda _resolver, requested=None, **_kw: {
            "provider": requested or "test-provider",
            "base_url": None,
        },
    )
    monkeypatch.setattr("api.config.get_config", lambda: {})
    monkeypatch.setattr("api.config._resolve_cli_toolsets", lambda _cfg: [])
    monkeypatch.setattr("api.config.load_settings", lambda: {})
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.runtime_provider", fake_runtime_module)
    monkeypatch.setitem(sys.modules, "hermes_state", fake_hermes_state)

    with cfg.SESSION_AGENT_CACHE_LOCK:
        cfg.SESSION_AGENT_CACHE.clear()

    threads = []

    class Harness:
        def add_profile(self, name, profile_env):
            home = tmp_path / "profiles" / name
            home.mkdir(parents=True, exist_ok=True)
            homes[name] = home
            envs[str(home)] = dict(profile_env)
            return str(home)

        def set_profile_env(self, name, profile_env):
            envs[str(homes[name])] = dict(profile_env)

        def add_turn(self, name, profile_env):
            home = tmp_path / "profiles" / name
            home.mkdir(parents=True, exist_ok=True)
            workspace = tmp_path / ("ws-" + name)
            workspace.mkdir(exist_ok=True)
            homes[name] = home
            envs[str(home)] = dict(profile_env)
            sid = "envoverlay-" + name
            stream_id = sid + "-stream"
            sessions[sid] = _FakeSession(sid, name, str(workspace), stream_id)
            gates[sid] = _Gate()
            events = streaming.STREAMS[stream_id] = queue.Queue()
            return types.SimpleNamespace(
                sid=sid, stream_id=stream_id, home=str(home), events=events,
                workspace=str(workspace), gate=gates[sid], thread=None,
            )

        def start(self, turn):
            def run():
                streaming._run_agent_streaming(
                    session_id=turn.sid,
                    msg_text="hello " + turn.sid,
                    model="test-model",
                    model_provider="test-provider",
                    workspace=turn.workspace,
                    stream_id=turn.stream_id,
                )

            turn.thread = threading.Thread(target=run, daemon=True)
            threads.append(turn)
            turn.thread.start()
            assert turn.gate.started.wait(15), "turn did not reach the agent"

        def finish(self, turn, *, fail=False):
            turn.gate.fail = fail
            turn.gate.proceed.set()
            turn.thread.join(15)
            assert not turn.thread.is_alive(), "turn did not finish"

    try:
        yield Harness()
    finally:
        for turn in threads:
            turn.gate.proceed.set()
        for turn in threads:
            turn.thread.join(15)
        with cfg.SESSION_AGENT_CACHE_LOCK:
            cfg.SESSION_AGENT_CACHE.clear()
        for key, value in original_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        overlay = getattr(streaming, "_TURN_ENV_OVERLAY", None)
        if overlay is not None:
            leftover = dict(overlay._active)
            overlay._active.clear()
            overlay._baselines.clear()
            overlay._owner_keys.clear()
            assert not leftover, "overrides still registered after every turn ended"


def _watched_env():
    return {key: os.environ.get(key) for key in WATCHED}


def _drain_event_names(turn):
    # The worker drops STREAMS[stream_id] when it ends; read the queue it used.
    names = []
    while not turn.events.empty():
        item = turn.events.get_nowait()
        names.append(item[0] if isinstance(item, tuple) else item)
    return names


def test_real_single_turn_restores_every_variable(turn_harness, monkeypatch):
    monkeypatch.setenv(KEY_A, "base-a")
    before = _watched_env()
    turn = turn_harness.add_turn("solo", {KEY_A: "solo-a", KEY_B: "solo-b"})
    turn_harness.start(turn)
    seen = turn.gate.seen
    assert seen[KEY_A] == "solo-a"
    assert seen[KEY_B] == "solo-b"
    assert seen["TERMINAL_CWD"] == turn.workspace
    assert seen["HERMES_EXEC_ASK"] == "1"
    assert seen["HERMES_SESSION_KEY"] == turn.sid
    assert seen["HERMES_SESSION_ID"] == turn.sid
    assert seen["HERMES_SESSION_PLATFORM"] == "webui"
    assert seen["HERMES_SESSION_CHAT_ID"] == turn.sid
    assert seen["HERMES_HOME"] == turn.home
    turn_harness.finish(turn)
    names = _drain_event_names(turn)
    assert "done" in names and "apperror" not in names  # normal end of turn
    assert _watched_env() == before


@pytest.mark.parametrize("first_to_end", ["first_started", "last_started"])
def test_real_overlapping_turns_restore_in_either_end_order(turn_harness, first_to_end):
    before = _watched_env()
    one = turn_harness.add_turn("one", {KEY_A: "one-a", KEY_B: "one-b"})
    two = turn_harness.add_turn("two", {KEY_A: "two-a"})
    turn_harness.start(one)
    turn_harness.start(two)
    assert two.gate.seen[KEY_A] == "two-a"
    assert two.gate.seen["HERMES_SESSION_KEY"] == two.sid

    ends_first, remains = (one, two) if first_to_end == "first_started" else (two, one)
    turn_harness.finish(ends_first)
    # The turn still running keeps (or gets back) its own values.
    assert os.environ.get(KEY_A) == ("two-a" if remains is two else "one-a")
    assert os.environ.get(KEY_B) == ("one-b" if remains is one else before[KEY_B])
    assert os.environ.get("HERMES_SESSION_KEY") == remains.sid
    assert os.environ.get("TERMINAL_CWD") == remains.workspace
    assert os.environ.get("HERMES_HOME") == remains.home

    turn_harness.finish(remains)
    assert _watched_env() == before


def test_real_overlapping_turn_that_fails_is_released(turn_harness, monkeypatch):
    monkeypatch.setenv(KEY_A, "base-a")
    before = _watched_env()
    failing = turn_harness.add_turn("failing", {KEY_A: "failing-a"})
    other = turn_harness.add_turn("other", {KEY_A: "other-a"})
    turn_harness.start(failing)
    turn_harness.start(other)
    turn_harness.finish(failing, fail=True)
    assert "apperror" in _drain_event_names(failing)
    assert os.environ.get(KEY_A) == "other-a"
    assert os.environ.get("HERMES_SESSION_KEY") == other.sid
    turn_harness.finish(other)
    assert _watched_env() == before


def test_real_overlapping_turn_that_is_cancelled_is_released(turn_harness):
    from api import streaming

    before = _watched_env()
    cancelled = turn_harness.add_turn("cancelled", {KEY_A: "cancelled-a"})
    other = turn_harness.add_turn("kept", {KEY_A: "kept-a"})
    turn_harness.start(cancelled)
    turn_harness.start(other)
    assert streaming.cancel_stream(cancelled.stream_id)
    cancelled.thread.join(15)
    assert not cancelled.thread.is_alive()
    assert "cancel" in _drain_event_names(cancelled)
    assert os.environ.get(KEY_A) == "kept-a"
    assert os.environ.get("HERMES_SESSION_KEY") == other.sid
    turn_harness.finish(other)
    assert _watched_env() == before


def test_real_setup_failure_after_apply_restores_variables(turn_harness, monkeypatch):
    """A failure between applying the overrides and the turn body still restores them."""
    import api.clarify as clarify

    def failing_register(*_args, **_kwargs):
        raise RuntimeError("synthetic setup failure")

    monkeypatch.setattr(clarify, "register_gateway_notify", failing_register)
    monkeypatch.setenv(KEY_A, "base-a")
    before = _watched_env()
    turn = turn_harness.add_turn("setup", {KEY_A: "setup-a", KEY_B: "setup-b"})
    from api import streaming

    streaming._run_agent_streaming(
        session_id=turn.sid,
        msg_text="hello",
        model="test-model",
        model_provider="test-provider",
        workspace=turn.workspace,
        stream_id=turn.stream_id,
    )
    assert not turn.gate.started.is_set()  # never reached the agent
    assert "apperror" in _drain_event_names(turn)
    assert _watched_env() == before


# --- Other owners overlapping a turn: background worker, saved values, sync chat ---


def test_none_override_removes_the_variable_while_active():
    env = {KEY_A: "base", KEY_B: "b"}
    overlay = _overlay(env)
    overlay.apply("worker", {KEY_A: None, KEY_B: "worker-b"})
    assert env == {KEY_B: "worker-b"}
    overlay.apply("turn", {KEY_A: "turn-a"})
    assert env[KEY_A] == "turn-a"
    overlay.release("turn")
    assert KEY_A not in env  # the worker's removal is still active
    overlay.release("worker")
    assert env == {KEY_A: "base", KEY_B: "b"}


def test_rebase_keeps_a_value_changed_while_overrides_are_active():
    env = {KEY_A: "old"}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "old"})
    env[KEY_A] = "new"  # saved while A runs
    overlay.rebase("/home/one", {KEY_A: "new"}, lasting=True)
    overlay.apply("B", {KEY_A: "new"})
    overlay.release("A")
    overlay.release("B")
    assert env == {KEY_A: "new"}


def test_rebase_to_none_and_rebase_of_an_inactive_variable():
    env = {KEY_A: "old", KEY_B: "keep"}
    overlay = _overlay(env)
    overlay.apply("A", {KEY_A: "a"})
    env.pop(KEY_A)  # removed while A runs
    # KEY_B has no active override: nothing to record.
    overlay.rebase("/home/one", {KEY_A: None, KEY_B: "ignored"}, lasting=True)
    overlay.apply("C", {KEY_B: "c"})
    overlay.release("A")
    overlay.release("C")
    assert env == {KEY_B: "keep"}


@pytest.mark.parametrize("new", ["new", None])
def test_rebase_updates_only_owners_of_the_saved_profile(new):
    env = {KEY_A: "base"}
    overlay = _overlay(env)
    overlay.apply("one", {KEY_A: "one-old", "HERMES_HOME": "/home/one"})
    overlay.apply("two", {KEY_A: "two", "HERMES_HOME": "/home/two"})
    overlay.apply("three", {KEY_A: "three"})
    overlay.rebase("/home/one", {KEY_A: new}, lasting=False)
    overlay.release("three")
    assert env[KEY_A] == "two"
    overlay.release("two")
    assert env.get(KEY_A) == new
    overlay.release("one")
    assert env == {KEY_A: "base"}


@pytest.mark.parametrize("first_to_end", ["worker", "turn"])
def test_real_background_worker_overlapping_a_turn(turn_harness, monkeypatch, first_to_end):
    import contextlib

    from api import profiles

    # KEY_C stands for a variable the worker removes because its profile doesn't set it.
    monkeypatch.setattr(profiles, "_profile_secret_env_names", lambda _home: {KEY_C})
    monkeypatch.setenv(KEY_A, "base-a")
    monkeypatch.setenv(KEY_C, "base-c")
    before = _watched_env()
    worker_home = turn_harness.add_profile("bg-work", {KEY_A: "work-a", KEY_B: "work-b"})
    turn = turn_harness.add_turn("work-chat", {KEY_A: "chat-a"})

    with contextlib.ExitStack() as stack:
        def enter_worker():
            stack.enter_context(
                profiles.profile_env_for_background_worker(
                    "bg-work", purpose="test worker", scope_skill_modules=False
                )
            )
            assert os.environ.get(KEY_A) == "work-a"
            assert os.environ.get(KEY_B) == "work-b"
            assert KEY_C not in os.environ
            assert os.environ.get("HERMES_HOME") == worker_home

        if first_to_end == "worker":
            # e.g. a title for the previous reply is still being generated
            # when the next chat starts, and finishes first.
            enter_worker()
            turn_harness.start(turn)
            assert turn.gate.seen[KEY_A] == "chat-a"
            assert turn.gate.seen["HERMES_HOME"] == turn.home
            stack.close()
            # The turn still running keeps its own values; the worker's are gone.
            assert os.environ.get(KEY_A) == "chat-a"
            assert os.environ.get(KEY_B) == before[KEY_B]
            assert os.environ.get(KEY_C) == "base-c"
            assert os.environ.get("HERMES_HOME") == turn.home
            turn_harness.finish(turn)
        else:
            turn_harness.start(turn)
            enter_worker()
            turn_harness.finish(turn)
            # The worker still running keeps its own values.
            assert os.environ.get(KEY_A) == "work-a"
            assert KEY_C not in os.environ
            assert os.environ.get("HERMES_HOME") == worker_home
            stack.close()

    assert _watched_env() == before
    assert os.environ.get(KEY_C) == "base-c"


@pytest.mark.parametrize("change", ["saved", "removed"])
def test_real_value_saved_while_two_turns_overlap_is_kept(turn_harness, monkeypatch, tmp_path, change):
    from api import profiles, providers

    monkeypatch.setattr(profiles, "get_process_profile_home", lambda: tmp_path)
    monkeypatch.setenv(KEY_A, "old-a")
    env_file = tmp_path / ".env"
    env_file.write_text(f"{KEY_A}=old-a\n")
    new_value = "new-a" if change == "saved" else None

    first = turn_harness.add_turn("save-one", {KEY_A: "old-a"})
    turn_harness.start(first)
    providers._write_env_file(env_file, {KEY_A: new_value})
    assert os.environ.get(KEY_A) == new_value

    second = turn_harness.add_turn("save-two", {KEY_A: new_value} if new_value else {})
    turn_harness.start(second)
    turn_harness.finish(first)
    assert os.environ.get(KEY_A) == new_value
    turn_harness.finish(second)
    assert os.environ.get(KEY_A) == new_value
    assert (f"{KEY_A}=new-a" in env_file.read_text()) == (change == "saved")


@pytest.mark.parametrize("change", ["saved", "removed"])
def test_real_value_saved_for_another_profile_does_not_outlive_the_turn(
    turn_harness, monkeypatch, tmp_path, change
):
    """A save to a profile the server doesn't run as leaves the original value alone."""
    from api import profiles, providers

    monkeypatch.setattr(profiles, "get_process_profile_home", lambda: tmp_path)
    monkeypatch.setenv(KEY_A, "base-a")
    other_env = tmp_path / "profiles" / "other" / ".env"
    other_env.parent.mkdir(parents=True)
    other_env.write_text(f"{KEY_A}=other-old\n")

    turn = turn_harness.add_turn("save-other", {KEY_A: "base-a"})
    turn_harness.start(turn)
    providers._write_env_file(other_env, {KEY_A: "other-new" if change == "saved" else None})
    turn_harness.finish(turn)
    assert os.environ.get(KEY_A) == "base-a"


@pytest.mark.parametrize("change", ["saved", "removed"])
def test_real_saved_value_stays_while_an_older_turn_still_runs(turn_harness, monkeypatch, change):
    """A later turn ending must not bring back the older turn's previous value."""
    from pathlib import Path

    from api import profiles, providers

    monkeypatch.setenv(KEY_A, "old-a")
    older = turn_harness.add_turn("older", {KEY_A: "old-a"})
    monkeypatch.setattr(profiles, "get_process_profile_home", lambda: Path(older.home))
    turn_harness.start(older)
    new_value = "new-a" if change == "saved" else None
    providers._write_env_file(Path(older.home) / ".env", {KEY_A: new_value})
    later = turn_harness.add_turn("later", {KEY_A: "later-a"})
    turn_harness.start(later)
    turn_harness.finish(later)
    assert os.environ.get(KEY_A) == new_value
    turn_harness.finish(older)
    assert os.environ.get(KEY_A) == new_value


def test_real_save_that_fails_does_not_outlive_the_turn(turn_harness, monkeypatch):
    from pathlib import Path

    from api import profiles, providers

    monkeypatch.setenv(KEY_A, "old-a")
    turn = turn_harness.add_turn("failed-save", {KEY_A: "old-a"})
    monkeypatch.setattr(profiles, "get_process_profile_home", lambda: Path(turn.home))
    turn_harness.start(turn)

    def no_space(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(providers.os, "replace", no_space)
        with pytest.raises(OSError):
            providers._write_env_file(Path(turn.home) / ".env", {KEY_A: "not-saved"})
    turn_harness.finish(turn)
    assert os.environ.get(KEY_A) == "old-a"


SYNC_KEYS = ("TERMINAL_CWD", "HERMES_EXEC_ASK", "HERMES_SESSION_KEY")


@pytest.fixture
def server_profile(tmp_path, monkeypatch):
    """The server runs as profile ``active``; ``switch()`` moves it to the default one."""
    from api import config, profiles

    # A switch is refused while any stream is registered, including one that an
    # earlier test left behind.
    for stream_id in list(config.STREAMS):
        monkeypatch.delitem(config.STREAMS, stream_id)

    default_home, active_home = tmp_path / "default", tmp_path / "active"
    for home, value in ((default_home, "default-a"), (active_home, "active-a")):
        home.mkdir()
        (home / ".env").write_text(f"{KEY_A}={value}\n", encoding="utf-8")
    for module in ("cron.jobs", "cron.scheduler"):
        monkeypatch.setitem(sys.modules, module, None)
    monkeypatch.setattr(profiles, "patch_skill_home_modules", lambda _home: None)
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", default_home)
    monkeypatch.setattr(profiles, "_active_profile", "active")
    monkeypatch.setattr(profiles, "_loaded_profile_env_keys", {KEY_A})
    monkeypatch.setattr(profiles, "_PROCESS_PROFILE_HOME", str(active_home))
    monkeypatch.setattr(
        profiles,
        "_pin_process_profile_home",
        lambda home: setattr(profiles, "_PROCESS_PROFILE_HOME", str(home)),
    )
    monkeypatch.setattr("api.config.reload_config", lambda: None)
    monkeypatch.setenv("HERMES_HOME", str(active_home))
    monkeypatch.setenv(KEY_A, "active-a")
    return types.SimpleNamespace(
        default_home=default_home,
        active_home=active_home,
        switch=lambda: profiles.switch_profile("default"),
    )


@pytest.mark.parametrize("end_order", [["old"], ["old", "new"], ["new", "old"]])
def test_real_server_profile_switch_while_workers_run_is_kept(turn_harness, server_profile, end_order):
    import contextlib

    from api import config, profiles

    def worker(name, value):
        turn_harness.add_profile(name, {KEY_A: value})
        stack = contextlib.ExitStack()
        stack.enter_context(
            profiles.profile_env_for_background_worker(name, "test", scope_skill_modules=False)
        )
        return stack

    # Real workers each run on their own thread. Here both run on this one, and
    # ending them out of order leaves the first one's thread-local profile scope
    # behind on this thread, so put it back for the tests that follow.
    saved_thread_ctx = dict(config._thread_ctx.__dict__)
    running = {}
    try:
        running["old"] = worker("old", "old-a")
        server_profile.switch()
        if "new" in end_order:
            running["new"] = worker("new", "new-a")
        for name in end_order:
            running.pop(name).close()
        assert os.environ.get("HERMES_HOME") == str(server_profile.default_home)
        assert os.environ.get(KEY_A) == "default-a"
    finally:
        for stack in running.values():
            stack.close()
        config._thread_ctx.__dict__.clear()
        config._thread_ctx.__dict__.update(saved_thread_ctx)


@pytest.mark.parametrize("change", ["edited", "removed", "added"])
def test_real_env_file_reload_while_turns_overlap_is_kept(turn_harness, server_profile, monkeypatch, change):
    from api import profiles

    if change == "added":
        monkeypatch.setattr(profiles, "_loaded_profile_env_keys", set())
    first = turn_harness.add_turn("reload-one", {KEY_A: "active-a"})
    second = turn_harness.add_turn("reload-two", {KEY_A: "active-a"})
    turn_harness.start(first)
    content = "" if change == "removed" else f"{KEY_A}=reloaded-a\n"
    (server_profile.active_home / ".env").write_text(content, encoding="utf-8")
    profiles._reload_process_env(server_profile.active_home)
    turn_harness.start(second)
    turn_harness.finish(first)
    turn_harness.finish(second)
    assert os.environ.get(KEY_A) == (None if change == "removed" else "reloaded-a")


def test_real_env_file_reload_for_another_profile_does_not_outlive_the_turn(turn_harness, server_profile):
    from api import profiles

    turn = turn_harness.add_turn("reload-other", {KEY_A: "chat-a"})
    turn_harness.start(turn)
    profiles._reload_process_env(server_profile.default_home)
    turn_harness.finish(turn)
    assert os.environ.get(KEY_A) == "active-a"


def _cron_scope(monkeypatch, kind, home):
    from api import profiles

    if kind == "explicit_home":
        return profiles.cron_profile_context_for_home(home)
    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: home)
    return profiles.cron_profile_context()


@pytest.mark.parametrize("kind", ["explicit_home", "request_profile"])
@pytest.mark.parametrize("first_to_end", ["cron", "turn"])
def test_real_cron_profile_scope_overlapping_a_turn(
    turn_harness, server_profile, monkeypatch, tmp_path, first_to_end, kind
):
    import contextlib

    before = _watched_env()
    turn = turn_harness.add_turn("cron-chat", {})
    cron_home = tmp_path / "cron-home"
    # The scope holds a lock, so it must also end when an assertion fails.
    with contextlib.ExitStack() as stack:
        if first_to_end == "cron":
            stack.enter_context(_cron_scope(monkeypatch, kind, cron_home))
            turn_harness.start(turn)
            stack.close()
            assert os.environ.get("HERMES_HOME") == turn.home
            turn_harness.finish(turn)
        else:
            turn_harness.start(turn)
            stack.enter_context(_cron_scope(monkeypatch, kind, cron_home))
            turn_harness.finish(turn)
            assert os.environ.get("HERMES_HOME") == str(cron_home)
    assert _watched_env() == before


@pytest.mark.parametrize("kind", ["explicit_home", "request_profile"])
def test_real_cron_profile_scope_that_fails_to_enter_is_released(
    turn_harness, server_profile, tmp_path, monkeypatch, kind
):
    from api import profiles

    before = _watched_env()

    class BrokenJobs(types.ModuleType):
        def __getattr__(self, name):
            raise RuntimeError("broken cron module")

    package = types.ModuleType("cron")
    package.jobs = BrokenJobs("cron.jobs")
    monkeypatch.setitem(sys.modules, "cron", package)
    monkeypatch.setitem(sys.modules, "cron.jobs", package.jobs)
    with pytest.raises(RuntimeError, match="broken cron module"):
        _cron_scope(monkeypatch, kind, tmp_path / "cron-home").__enter__()
    assert _watched_env() == before
    assert not profiles._cron_env_lock.locked()


def _drive_sync_chat(monkeypatch, tmp_path, agent_cls):
    import api.config as config
    import api.models as models
    import api.routes as routes

    state_dir = tmp_path / "state"
    session_dir = state_dir / "sessions"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr(models, "SESSION_DIR", session_dir)
    monkeypatch.setattr(models, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "SESSION_INDEX_FILE", state_dir / "session_index.json")
    monkeypatch.setattr(routes, "get_session", models.get_session)
    monkeypatch.setattr(routes, "title_from", models.title_from)
    monkeypatch.setattr(config, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "get_config", lambda: {"model": "test-model", "provider": "test-provider"})
    monkeypatch.setattr(routes, "resolve_trusted_workspace", lambda value, **_kw: tmp_path)
    monkeypatch.setattr(routes, "load_settings", lambda: {})
    monkeypatch.setattr(routes, "_resolve_cli_toolsets", lambda: [])

    session = models.Session(
        session_id="envoverlaysync",
        workspace=str(tmp_path),
        messages=[],
        context_messages=[],
        model="test-model",
        model_provider="test-provider",
    )
    session.save(touch_updated_at=False)
    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=agent_cls))

    class Handler:
        def __init__(self):
            self.headers = {}
            self.status = None
            self.wfile = types.SimpleNamespace(write=lambda _body: None)

        def send_response(self, status):
            self.status = status

        def send_header(self, _name, _value):
            return None

        def end_headers(self):
            return None

    handler = Handler()
    routes._handle_chat_sync(
        handler, {"session_id": session.session_id, "message": "hello", "workspace": str(tmp_path)}
    )
    return handler, session.session_id


@pytest.mark.parametrize("first_to_end", ["turn", "sync"])
def test_real_sync_chat_overlapping_a_turn(monkeypatch, tmp_path, first_to_end):
    from api import streaming

    for key in SYNC_KEYS:
        monkeypatch.delenv(key, raising=False)
    before = {key: os.environ.get(key) for key in SYNC_KEYS}
    turn_owner = object()
    turn_values = {
        "TERMINAL_CWD": str(tmp_path / "turn-ws"),
        "HERMES_EXEC_ASK": "1",
        "HERMES_SESSION_KEY": "turn-session",
    }
    seen = {}

    # Another chat's turn, registered the way _run_agent_streaming registers it.
    def turn_starts():
        with streaming._ENV_LOCK:
            streaming._TURN_ENV_OVERLAY.apply(turn_owner, turn_values)

    def turn_ends():
        with streaming._ENV_LOCK:
            streaming._TURN_ENV_OVERLAY.release(turn_owner)

    class Agent:
        def __init__(self, **_kwargs):
            pass

        def run_conversation(self, **kwargs):
            seen.update({key: os.environ.get(key) for key in SYNC_KEYS})
            if first_to_end == "turn":
                turn_ends()
            else:
                turn_starts()
            history = list(kwargs.get("conversation_history") or [])
            return {
                "messages": history
                + [
                    {"role": "user", "content": kwargs["persist_user_message"]},
                    {"role": "assistant", "content": "ok"},
                ],
                "final_response": "ok",
                "completed": True,
            }

    try:
        if first_to_end == "turn":
            turn_starts()
        handler, sid = _drive_sync_chat(monkeypatch, tmp_path, Agent)
        assert handler.status == 200
        assert seen["HERMES_SESSION_KEY"] == sid
        assert seen["TERMINAL_CWD"] == str(tmp_path)
        if first_to_end == "sync":
            # The turn still running keeps its own values.
            assert {key: os.environ.get(key) for key in SYNC_KEYS} == turn_values
            turn_ends()
        assert {key: os.environ.get(key) for key in SYNC_KEYS} == before
    finally:
        turn_ends()  # idempotent
        overlay = streaming._TURN_ENV_OVERLAY
        leftover = {key: overlay._active.get(key) for key in SYNC_KEYS if key in overlay._active}
        for key in SYNC_KEYS:
            overlay._active.pop(key, None)
            overlay._baselines.pop(key, None)
        assert not leftover, "overrides still registered after the sync chat ended"


# ── work for the default profile while another profile's turn is current ─────


def test_apply_reads_every_previous_value_before_writing():
    """On Windows, names that differ only in case are the same variable."""
    env = os._Environ(
        {"WEBUI_TEST_KEY": "server"}, lambda key: key.upper(), str, str, str,
    )
    overlay = _overlay(env)
    overlay.apply("worker", {"WEBUI_TEST_KEY": None, "WebUI_Test_Key": "work"})
    assert env["WEBUI_TEST_KEY"] == "work"
    overlay.release("worker")
    assert dict(env) == {"WEBUI_TEST_KEY": "server"}


SERVER_ENV = {"HERMES_HOME": "/server", KEY_A: "server-a", "TERMINAL_CWD": "/start"}


def _two_profile_overlay():
    env = dict(SERVER_ENV)
    overlay = _overlay(env)
    overlay.apply("work", {
        "HERMES_HOME": "/work", KEY_A: "work-a", KEY_B: "work-b",
        "TERMINAL_CWD": "/ws", "HERMES_EXEC_ASK": "1", "HERMES_SESSION_KEY": "work-chat",
    })
    return env, overlay


def test_server_values_are_empty_unless_another_profile_is_current():
    env = dict(SERVER_ENV)
    overlay = _overlay(env)
    assert overlay.server_values("/server") == {}
    overlay.apply("same", {"HERMES_HOME": "/server", KEY_A: "chat-a"})
    assert overlay.server_values("/server") == {}
    # A server that runs as another profile: a turn for *home* itself already
    # shows the right values, a turn for a third profile doesn't.
    overlay.apply("home", {"HERMES_HOME": "/default", KEY_A: "default-a"})
    assert overlay.server_values("/default") == {}
    overlay.apply("work", {"HERMES_HOME": "/work", KEY_A: "work-a"})
    assert overlay.server_values("/default") == {"HERMES_HOME": "/server", KEY_A: "server-a"}


def test_server_values_leave_the_running_turns_session_variables_alone():
    env, overlay = _two_profile_overlay()
    during_turn = dict(env)
    assert overlay.server_values("/server") == {"HERMES_HOME": "/server", KEY_A: "server-a", KEY_B: None}
    overlay.apply("helper", overlay.server_values("/server"))
    assert env == {
        **SERVER_ENV, "TERMINAL_CWD": "/ws", "HERMES_EXEC_ASK": "1", "HERMES_SESSION_KEY": "work-chat",
    }
    overlay.release("helper")
    assert env == during_turn
    overlay.release("work")
    assert env == SERVER_ENV


def test_server_values_include_a_lasting_change_but_not_another_profiles():
    _env, overlay = _two_profile_overlay()
    overlay.rebase("/work", {KEY_B: "saved-b"}, lasting=False)
    overlay.rebase("/server", {KEY_A: "saved-a"}, lasting=True)
    assert overlay.server_values("/server") == {"HERMES_HOME": "/server", KEY_A: "saved-a", KEY_B: None}


@pytest.fixture
def title_harness(turn_harness, tmp_path, monkeypatch):
    """Real turns of the default profile and of ``work``, and real title generation.

    Only the model calls are replaced; each records the environment it ran in.
    """
    from api import profiles, streaming

    home = turn_harness.add_profile("default", {KEY_A: "server-a"})
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", type(tmp_path)(home))
    monkeypatch.setenv("HERMES_HOME", home)
    monkeypatch.setenv(KEY_A, "server-a")
    monkeypatch.delenv(KEY_B, raising=False)
    turn_harness.home = home
    turn_harness.calls = calls = []

    def answer(route):
        calls.append((route, {key: os.environ.get(key) for key in ("HERMES_HOME", KEY_A, KEY_B)}))
        return "A Generated Title", "llm_aux", ""

    monkeypatch.setattr(streaming, "_aux_title_generation_enabled", lambda: True)
    monkeypatch.setattr(
        streaming, "_generate_llm_session_title_via_aux", lambda *_a, **_kw: answer("title model"))
    monkeypatch.setattr(
        streaming, "_generate_llm_session_title_for_agent", lambda *_a, **_kw: answer("chat model"))

    def manual(session):
        return streaming.generate_session_title_for_session(session)

    def automatic(session):
        session.title, session.llm_title_generated = "Untitled", False
        streaming._run_background_title_update(
            session.session_id, "a question", "an answer", "Untitled",
            lambda *_a: None, agent=object(),
        )

    turn_harness.make_title = {"manual": manual, "automatic": automatic}
    return turn_harness


# a = a chat of the default profile, b = a chat of ``work``; lower case starts it, upper case ends it.
@pytest.mark.parametrize("order", ["b", "aAb", "abA", "baA"])
@pytest.mark.parametrize("separate_title_model", [False, True])
@pytest.mark.parametrize("how", ["manual", "automatic"])
def test_real_title_for_a_default_profile_chat_while_another_profile_runs(
    title_harness, monkeypatch, how, separate_title_model, order,
):
    from api import streaming

    monkeypatch.setattr(streaming, "_aux_title_configured", lambda: separate_title_model)
    before = _watched_env()
    turns = {
        "a": title_harness.add_turn("default", {KEY_A: "server-a"}),
        "b": title_harness.add_turn("work", {KEY_A: "work-a", KEY_B: "work-b"}),
    }
    for step in order:
        (title_harness.start if step.islower() else title_harness.finish)(turns[step.lower()])

    session = streaming.get_session(turns["a"].sid)
    session.messages = [
        {"role": "user", "content": "a question"}, {"role": "assistant", "content": "an answer"},
    ]
    during_turn = _watched_env()
    assert during_turn["HERMES_HOME"] == turns["b"].home and during_turn[KEY_A] == "work-a"
    title_harness.make_title[how](session)

    route = "title model" if how == "manual" or separate_title_model else "chat model"
    assert title_harness.calls == [
        (route, {"HERMES_HOME": title_harness.home, KEY_A: "server-a", KEY_B: None}),
    ]
    # The running chat has all of its values back, and nothing is left once it ends.
    assert _watched_env() == during_turn
    title_harness.finish(turns["b"])
    assert _watched_env() == before


def test_real_title_for_another_profiles_chat_keeps_that_profile(title_harness):
    from api import streaming

    turn = title_harness.add_turn("work", {KEY_A: "work-a", KEY_B: "work-b"})
    title_harness.start(turn)
    session = streaming.get_session(turn.sid)
    session.messages = [
        {"role": "user", "content": "a question"}, {"role": "assistant", "content": "an answer"},
    ]
    title_harness.make_title["manual"](session)
    assert title_harness.calls == [
        ("title model", {"HERMES_HOME": turn.home, KEY_A: "work-a", KEY_B: "work-b"}),
    ]
    title_harness.finish(turn)


@pytest.mark.parametrize("profile", ["default", ""])
def test_real_default_profile_worker_that_outlives_the_turn(title_harness, profile):
    from api import profiles

    before = _watched_env()
    turn = title_harness.add_turn("work", {KEY_A: "work-a", KEY_B: "work-b"})
    title_harness.start(turn)
    with profiles.profile_env_for_background_worker(profile, "test"):
        # The turn's own directory and session stay as they are meanwhile.
        assert _watched_env() == {
            **{key: turn.gate.seen[key] for key in FIXED_KEYS},
            "HERMES_HOME": title_harness.home, KEY_A: "server-a", KEY_B: None,
        }
        title_harness.finish(turn)
        assert _watched_env() == before
    assert _watched_env() == before


def test_real_default_profile_worker_that_fails_gives_the_turn_its_values_back(title_harness):
    from api import profiles

    turn = title_harness.add_turn("work", {KEY_A: "work-a", KEY_B: "work-b"})
    title_harness.start(turn)
    with pytest.raises(RuntimeError, match="synthetic worker failure"):
        with profiles.profile_env_for_background_worker("default", "test"):
            assert os.environ.get(KEY_A) == "server-a"
            raise RuntimeError("synthetic worker failure")
    assert _watched_env() == turn.gate.seen
    title_harness.finish(turn)


def test_real_default_profile_worker_after_a_server_profile_switch(turn_harness, server_profile):
    from api import profiles

    def worker(name):
        return profiles.profile_env_for_background_worker(name, "test", scope_skill_modules=False)

    turn_harness.add_profile("old", {KEY_A: "old-a"})
    turn_harness.add_profile("new", {KEY_A: "new-a"})
    with worker("old"):
        server_profile.switch()
        with worker("new"):
            # The switched-to values are now only in the overlay's record of the server's own.
            assert os.environ.get(KEY_A) == "new-a"
            with worker("default"):
                assert os.environ.get("HERMES_HOME") == str(server_profile.default_home)
                assert os.environ.get(KEY_A) == "default-a"
            assert os.environ.get(KEY_A) == "new-a"
    assert os.environ.get("HERMES_HOME") == str(server_profile.default_home)
    assert os.environ.get(KEY_A) == "default-a"


def test_real_default_profile_worker_during_a_default_turn_on_a_switched_server(
    turn_harness, server_profile, monkeypatch, tmp_path,
):
    from api import profiles

    turn = turn_harness.add_turn("default", {KEY_A: "default-a"})
    monkeypatch.setattr(profiles, "_DEFAULT_HERMES_HOME", type(tmp_path)(turn.home))
    turn_harness.start(turn)
    with profiles.profile_env_for_background_worker("default", "test"):
        assert os.environ.get(KEY_A) == "default-a"
    turn_harness.finish(turn)
    assert os.environ.get(KEY_A) == "active-a"
