"""#6586 re-gate 9 — bind the ownership guard to the CURRENT installed Agent.

Spec for the review of 2026-10-14T04:22:05Z on head ``e73d60e76fae``.  Five
items plus the still-open sandbox-root blocker.  Every case below fails on the
reviewed head and must pass after the repair:

1. ``_API_SAFE_MSG_KEYS`` is gone while ``_sanitize_messages_for_api`` still
   reads it -> ``NameError`` on every local chat send.
2. The ``terminal_tool`` wrapper rejects the installed Agent's keyword
   arguments (``heartbeat``, ``persist_on_release``, ``_host_local``,
   ``_completion_output_chars``) -> ``TypeError`` on every terminal dispatch.
3. The creation funnel is patched where the installed Agent no longer defines
   it (``tools.terminal_tool._create_environment``); it lives in
   ``tools.terminal_tool_backends._create_environment`` now.
4. A second/concurrent first turn can install the wrappers twice, nesting
   them; the nested acquisition re-acquires ``_backend_acquisition_lock``
   while the outer wrapper holds it -> deadlock.
5. The turn snapshot drops the effective launch settings: an
   environment-configured Docker backend resolves to ``local``, and local
   execution loses an exported variable between commands because
   ``local_persistent`` defaults to ``False`` (the Agent defaults it to True).
6. The captured sandbox root never reaches the container constructor:
   ``tools.environments.base.get_sandbox_dir()`` keeps reading the ambient
   ``TERMINAL_SANDBOX_DIR``, so Docker mounts resolve under another profile's
   sandbox.

The tests drive the real guard bodies from ``api.streaming`` against fakes that
mirror the installed Agent's shape, never a re-implementation of the decision.
"""

import importlib
import json
import os
import sys
import threading
import types
from pathlib import Path

import pytest

from tests.test_terminal_backend_generation_6586 import (
    _FakeEnv,
    _build_fake_terminal_tool_module,
)

INSTALLED_TERMINAL_KWARGS = {
    "heartbeat": 30,
    "persist_on_release": True,
    "_host_local": True,
    "_completion_output_chars": 7,
}

API_SAFE_MSG_KEYS = {
    "role",
    "content",
    "tool_calls",
    "tool_call_id",
    "name",
    "refusal",
    "reasoning_content",
}


@pytest.fixture(autouse=True)
def _isolate_generation_state():
    """Reset the streaming generation globals around every test."""
    streaming = importlib.import_module("api.streaming")
    with streaming._backend_generation_lock:
        streaming._current_backend_generation = 0
        streaming._env_backend_generations.clear()
        streaming._file_backend_generations.clear()
        streaming._last_backend_identity = None
        streaming._terminal_env_guard_installed = False
        streaming._active_turn_generations.clear()
        streaming._pending_eviction_generations = set()
    with streaming._in_flight_env_cleanups_lock:
        streaming._in_flight_env_cleanups.clear()
        streaming._in_flight_env_cleanup_failures.clear()
    streaming._TURN_BACKEND_GENERATION.set(None)
    streaming._TURN_BACKEND_CONFIG.set(None)
    yield


def _fake_modules(monkeypatch):
    """Install the faithful fake terminal/file/code modules into sys.modules."""
    fake = _build_fake_terminal_tool_module()

    fake_file_tools = types.ModuleType("tools.file_tools")
    fake_file_tools._file_ops_lock = threading.Lock()
    fake_file_tools._file_ops_cache = {}

    def clear_file_ops_cache(task_id=None):
        with fake_file_tools._file_ops_lock:
            if task_id:
                fake_file_tools._file_ops_cache.pop(task_id, None)
            else:
                fake_file_tools._file_ops_cache.clear()

    def _get_file_ops(task_id="default"):
        eff = fake._resolve_container_task_id(task_id)
        with fake._env_lock:
            env = fake._active_environments.get(eff)
            if env is None:
                env = fake._create_environment(
                    env_type=fake._get_env_config()["env_type"],
                    task_id=eff,
                )
                fake._active_environments[eff] = env
        file_ops = types.SimpleNamespace(env=env, cwd=None)
        with fake_file_tools._file_ops_lock:
            fake_file_tools._file_ops_cache[eff] = file_ops
        return file_ops

    fake_file_tools.clear_file_ops_cache = clear_file_ops_cache
    fake_file_tools._get_file_ops = _get_file_ops

    fake_code_exec = types.ModuleType("tools.code_execution_tool")

    def _get_or_create_env(task_id):
        eff = fake._resolve_container_task_id(task_id)
        with fake._env_lock:
            env = fake._active_environments.get(eff)
            if env is None:
                env = fake._create_environment(
                    env_type=fake._get_env_config()["env_type"],
                    task_id=eff,
                )
                fake._active_environments[eff] = env
        return env, fake._get_env_config()["env_type"]

    fake_code_exec._get_or_create_env = _get_or_create_env

    monkeypatch.setitem(sys.modules, "tools.terminal_tool", fake)
    monkeypatch.setitem(sys.modules, "tools.file_tools", fake_file_tools)
    monkeypatch.setitem(sys.modules, "tools.code_execution_tool", fake_code_exec)
    return fake


# 1) ── the deleted constant ────────────────────────────────────────────────

def test_api_safe_message_keys_exist_for_the_sanitizer():
    """Review item 1: the sanitizer still reads the constant the PR deleted."""
    streaming = importlib.import_module("api.streaming")

    assert set(streaming._API_SAFE_MSG_KEYS) == API_SAFE_MSG_KEYS
    # Master returns [] for an empty history; the reviewed head raises
    # NameError before the provider is ever called.
    assert streaming._sanitize_messages_for_agent([]) == []
    projected = streaming._sanitize_messages_for_agent(
        [{"role": "user", "content": "hi", "timestamp": 1, "_ts": 2}]
    )
    assert projected == [{"role": "user", "content": "hi"}]


# 2) ── the wrapper signature ───────────────────────────────────────────────

def test_wrapped_terminal_tool_forwards_the_installed_agent_arguments(monkeypatch):
    """Review item 2: every terminal dispatch raises TypeError on the
    installed Agent because the wrapper rejects its keyword arguments."""
    streaming = importlib.import_module("api.streaming")
    fake = _fake_modules(monkeypatch)

    recorded = {}

    def terminal_tool(command, **kwargs):
        recorded["command"] = command
        recorded.update(kwargs)
        return json.dumps({"output": "ok", "exit_code": 0})

    fake.terminal_tool = terminal_tool
    fake.terminal_tool_recorded = recorded
    streaming._install_terminal_env_generation_guard()

    out = fake.terminal_tool("echo hi", **INSTALLED_TERMINAL_KWARGS)

    assert json.loads(out)["output"] == "ok"
    assert recorded["command"] == "echo hi"
    for key, value in INSTALLED_TERMINAL_KWARGS.items():
        assert recorded.get(key) == value, f"{key} was not forwarded"


# 3) ── the creation funnel ─────────────────────────────────────────────────

def test_creation_funnel_is_bound_where_the_current_agent_defines_it(monkeypatch):
    """Review item 3: the installed Agent moved the single creation funnel to
    ``tools.terminal_tool_backends._create_environment``."""
    streaming = importlib.import_module("api.streaming")
    fake = _fake_modules(monkeypatch)

    # Current Agent layout: no funnel on tools.terminal_tool.
    if hasattr(fake, "_create_environment"):
        del fake._create_environment

    backends = types.ModuleType("tools.terminal_tool_backends")
    created = []

    def _create_environment(**kwargs):
        env = _FakeEnv(generation=None)
        env.backend_env_type = kwargs.get("env_type")
        created.append(env)
        return env

    backends._create_environment = _create_environment
    monkeypatch.setitem(sys.modules, "tools.terminal_tool_backends", backends)

    streaming._install_terminal_env_generation_guard()
    streaming._TURN_BACKEND_GENERATION.set(3)

    fake.terminal_tool("echo hi")

    assert created, "the current creation funnel was never reached"
    assert created[-1]._webui_backend_generation == 3


def test_missing_creation_funnel_fails_loudly(monkeypatch):
    """Review item 3: binding must fail loudly, never skip silently."""
    streaming = importlib.import_module("api.streaming")
    fake = _fake_modules(monkeypatch)
    if hasattr(fake, "_create_environment"):
        del fake._create_environment
    monkeypatch.setitem(
        sys.modules,
        "tools.terminal_tool_backends",
        types.ModuleType("tools.terminal_tool_backends"),
    )

    with pytest.raises(RuntimeError):
        streaming._install_terminal_env_generation_guard()
    assert streaming._terminal_env_guard_installed is False


# 4) ── installation is idempotent under concurrency ────────────────────────

def _call_with_deadline(fn, seconds=10.0):
    """Run *fn* in a daemon thread; fail (instead of hanging) on a deadlock."""
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("value", fn()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "deadlock: nested guard re-acquired _backend_acquisition_lock"
    return out.get("value")


def test_second_install_does_not_nest_the_wrappers(monkeypatch):
    """Review item 4: a concurrent first turn observes the flag unset and
    installs a SECOND set of wrappers; the nested acquisition re-acquires the
    non-reentrant acquisition lock and deadlocks."""
    streaming = importlib.import_module("api.streaming")
    fake = _fake_modules(monkeypatch)

    streaming._install_terminal_env_generation_guard()
    # The exact interleaving: T1 finished installing but has not returned to
    # its caller; T2 reads the flag as unset and installs again.
    streaming._terminal_env_guard_installed = False
    streaming._install_terminal_env_generation_guard()

    out = _call_with_deadline(lambda: fake.terminal_tool("echo hi"))
    assert json.loads(out)["output"] == "ok"
    assert fake.terminal_tool_calls == ["echo hi"]


def test_concurrent_first_installs_are_single(monkeypatch):
    """Review item 4: N simultaneous first turns install and run cleanly."""
    streaming = importlib.import_module("api.streaming")
    fake = _fake_modules(monkeypatch)

    errors = []
    barrier = threading.Barrier(6)

    def install():
        try:
            barrier.wait(5)
            streaming._install_terminal_env_generation_guard()
        except Exception as exc:  # pragma: no cover - failure hook
            errors.append(exc)

    threads = [threading.Thread(target=install, daemon=True) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not any(t.is_alive() for t in threads), "installation deadlocked"
    assert errors == []
    assert streaming._terminal_env_guard_installed is True

    out = _call_with_deadline(lambda: fake.terminal_tool("echo hi"))
    assert json.loads(out)["output"] == "ok"


# 5) ── the turn snapshot keeps the effective launch settings ───────────────

def test_turn_snapshot_keeps_effective_launch_settings(monkeypatch):
    """Review item 5: an environment-configured Docker backend must not be
    resolved as ``local`` by the turn snapshot."""
    streaming = importlib.import_module("api.streaming")
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE", "img-from-env")
    monkeypatch.delenv("TERMINAL_LOCAL_PERSISTENT", raising=False)

    streaming._begin_turn_generation({})

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "docker"
    built = streaming._build_env_config_from_snapshot(snapshot)
    assert built["env_type"] == "docker"
    assert built["docker_image"] == "img-from-env"


def test_profile_override_still_wins_over_the_launch_default(monkeypatch):
    streaming = importlib.import_module("api.streaming")
    monkeypatch.setenv("TERMINAL_ENV", "docker")

    streaming._begin_turn_generation({"TERMINAL_ENV": "local"})

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "local"
    assert streaming._build_env_config_from_snapshot(snapshot)["env_type"] == "local"


def test_local_persistence_defaults_to_the_agent_contract(monkeypatch):
    """Review item 5: the Agent defaults local persistence ON, so an exported
    variable survives between commands; the snapshot must not flip it off."""
    streaming = importlib.import_module("api.streaming")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.delenv("TERMINAL_LOCAL_PERSISTENT", raising=False)

    streaming._begin_turn_generation({})

    built = streaming._build_env_config_from_snapshot(streaming._get_turn_backend_config())
    assert built["local_persistent"] is True


# 6) ── the sandbox root is an immutable turn input ─────────────────────────

def test_sandbox_root_is_read_from_the_turn_snapshot(monkeypatch):
    """Review item 6 (open blocker): the captured root must reach the
    container constructor instead of the ambient ``TERMINAL_SANDBOX_DIR``."""
    base = pytest.importorskip("tools.environments.base")
    streaming = importlib.import_module("api.streaming")
    monkeypatch.setenv("TERMINAL_SANDBOX_DIR", os.path.join(os.sep, "ambient-sandbox"))
    _fake_modules(monkeypatch)

    streaming._install_terminal_env_generation_guard()
    try:
        streaming._begin_turn_generation(
            {"TERMINAL_SANDBOX_DIR": os.path.join(os.sep, "turn-sandbox")}
        )
        assert Path(base.get_sandbox_dir()) == Path(os.path.join(os.sep, "turn-sandbox"))
    finally:
        streaming._TURN_BACKEND_CONFIG.set(None)
        streaming._TURN_BACKEND_GENERATION.set(None)

    # Outside a turn the ambient value is untouched (no process-wide leak).
    assert Path(base.get_sandbox_dir()) == Path(os.path.join(os.sep, "ambient-sandbox"))
