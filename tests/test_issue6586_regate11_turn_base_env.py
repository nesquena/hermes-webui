"""#6586 re-gate 11 — the turn snapshot must freeze the OPERATOR env, not live os.environ.

Review of 2026-12-14T15:16:09Z on head ``2054c37c6`` (P0/blocker):

* ``_begin_turn_generation()`` calls ``_normalize_backend_config(profile_runtime_env)``
  without a ``base_env``, so ``_normalize_backend_config`` reads the live
  process-global ``os.environ``.  A concurrent turn on another profile writes
  its runtime env there (``os.environ.update(_safe_profile_runtime_env)`` at the
  production call site) and releases the env lock, so a profile whose
  ``config.yaml`` omits the ``terminal:`` keys freezes the OTHER profile's
  ``TERMINAL_ENV`` / ``TERMINAL_SSH_HOST`` / ``TERMINAL_SANDBOX_DIR`` into its own
  ``_TURN_BACKEND_CONFIG`` and identity fingerprint.  The fix threads
  ``base_env`` through ``_begin_turn_generation`` and passes
  ``api.profiles.operator_env()`` at the production call site.
* Minor compatibility hardening: the wrapped ``get_sandbox_dir`` reads
  ``env_base.get_hermes_home()`` unguarded, which raises ``AttributeError`` on
  an older or stubbed ``tools.environments.base`` that does not expose it.

Cases 1, 5 and 7 fail on the reviewed head (1: the kwarg is not accepted,
5: ``AttributeError``, 7: the production call site passes no base env).
Cases 2, 3, 4 and 6 are controls.
"""

import importlib
import sys
import threading
import types
from pathlib import Path

import pytest

pytest.importorskip("terminal_backends.environment")

import terminal_backends.docker as docker_mod
import terminal_backends.docker_ownership as ownership_mod
import terminal_backends.environment as environment_mod

from tests.test_terminal_backend_generation_6586 import (
    _build_fake_terminal_tool_module,
)

streaming = importlib.import_module("api.streaming")

_ORIGINAL_GET_SANDBOX_DIR = environment_mod.get_sandbox_dir
_CONSUMERS = (docker_mod, ownership_mod)


def _restore_accessors():
    environment_mod.get_sandbox_dir = _ORIGINAL_GET_SANDBOX_DIR
    for mod in _CONSUMERS:
        if hasattr(mod, "get_sandbox_dir"):
            mod.get_sandbox_dir = _ORIGINAL_GET_SANDBOX_DIR
    try:
        env_base = importlib.import_module("tools.environments.base")
    except Exception:
        env_base = None
    if env_base is not None and hasattr(env_base, "get_sandbox_dir"):
        env_base.get_sandbox_dir = _ORIGINAL_GET_SANDBOX_DIR
    streaming._terminal_env_guard_installed = False


@pytest.fixture(autouse=True)
def _isolate_generation_state():
    with streaming._backend_generation_lock:
        streaming._current_backend_generation = 0
        streaming._env_backend_generations.clear()
        streaming._last_backend_identity = None
        streaming._terminal_env_guard_installed = False
        streaming._active_turn_generations.clear()
        streaming._pending_eviction_generations = set()
    streaming._TURN_BACKEND_GENERATION.set(None)
    streaming._TURN_BACKEND_CONFIG.set(None)
    _restore_accessors()
    yield
    _restore_accessors()
    streaming._TURN_BACKEND_GENERATION.set(None)
    streaming._TURN_BACKEND_CONFIG.set(None)


# 1) ── the turn snapshot must not freeze another turn's os.environ ────────────


def test_turn_snapshot_ignores_concurrent_turn_environ_when_base_env_given(monkeypatch):
    """Profile A's runtime env in os.environ must not become Profile B's snapshot.

    ``base_env`` is the operator/launch env; the concurrent-profile mutation
    lives only in live ``os.environ`` plus the calling turn's own runtime env
    (which here carries only its workspace CWD).
    """
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", "remote-a")
    monkeypatch.setenv("TERMINAL_SANDBOX_DIR", "/sandbox-a")

    streaming._begin_turn_generation(
        {"TERMINAL_CWD": "/tmp/workspace"},
        base_env={"TERMINAL_ENV": "local"},
    )

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "local"
    assert snapshot["TERMINAL_CWD"] == "/tmp/workspace"
    assert "TERMINAL_SSH_HOST" not in snapshot
    assert "TERMINAL_SANDBOX_DIR" not in snapshot


# 2) ── controls for the base env contract ────────────────────────────────────


def test_launch_defaults_in_base_env_are_preserved(monkeypatch):
    """Legitimate deployment defaults still come from the operator base env."""
    monkeypatch.delenv("TERMINAL_ENV", raising=False)
    monkeypatch.delenv("TERMINAL_DOCKER_IMAGE", raising=False)

    streaming._begin_turn_generation(
        {},
        base_env={"TERMINAL_ENV": "docker", "TERMINAL_DOCKER_IMAGE": "img-from-env"},
    )

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "docker"
    assert snapshot["TERMINAL_DOCKER_IMAGE"] == "img-from-env"


def test_profile_runtime_env_overrides_base_env(monkeypatch):
    """The selected profile's own terminal keys still win over the base env."""
    streaming._begin_turn_generation(
        {"TERMINAL_ENV": "local"},
        base_env={"TERMINAL_ENV": "docker"},
    )

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "local"


def test_default_base_env_keeps_reading_process_environ(monkeypatch):
    """No base_env passed: the previous behaviour (os.environ) is preserved."""
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_IMAGE", "img-from-env")

    streaming._begin_turn_generation({})

    snapshot = streaming._get_turn_backend_config()
    assert snapshot["TERMINAL_ENV"] == "docker"
    assert snapshot["TERMINAL_DOCKER_IMAGE"] == "img-from-env"


# 3) ── wrapped sandbox root: missing get_hermes_home must not raise ──────────


def _fake_modules(monkeypatch):
    fake = _build_fake_terminal_tool_module()

    fake_file_tools = types.ModuleType("tools.file_tools")
    fake_file_tools._file_ops_lock = threading.Lock()
    fake_file_tools._file_ops_cache = {}
    fake_file_tools.clear_file_ops_cache = lambda task_id=None: None
    fake_file_tools._get_file_ops = lambda task_id="default": None

    fake_code_exec = types.ModuleType("tools.code_execution_tool")
    fake_code_exec._get_or_create_env = lambda task_id: (None, "local")

    monkeypatch.setitem(sys.modules, "tools.terminal_tool", fake)
    monkeypatch.setitem(sys.modules, "tools.file_tools", fake_file_tools)
    monkeypatch.setitem(sys.modules, "tools.code_execution_tool", fake_code_exec)
    return fake


def test_wrapped_sandbox_root_falls_back_without_get_hermes_home(monkeypatch, tmp_path):
    """An env_base module without ``get_hermes_home`` resolves ``~/.hermes/sandboxes``."""
    env_base = importlib.import_module("tools.environments.base")
    _fake_modules(monkeypatch)
    monkeypatch.delattr(env_base, "get_hermes_home", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    streaming._install_terminal_env_generation_guard()
    assert streaming._terminal_env_guard_installed is True

    token = streaming._TURN_BACKEND_CONFIG.set(types.MappingProxyType({}))
    try:
        assert Path(env_base.get_sandbox_dir()) == tmp_path / ".hermes" / "sandboxes"
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


def test_wrapped_sandbox_root_still_uses_get_hermes_home_when_present(monkeypatch):
    """Control: with the accessor present the default root is unchanged."""
    env_base = importlib.import_module("tools.environments.base")
    _fake_modules(monkeypatch)
    monkeypatch.setattr(env_base, "get_hermes_home", lambda: "/home/turn-user/.hermes")

    streaming._install_terminal_env_generation_guard()

    token = streaming._TURN_BACKEND_CONFIG.set(types.MappingProxyType({}))
    try:
        assert Path(env_base.get_sandbox_dir()) == Path("/home/turn-user/.hermes/sandboxes")
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


# 4) ── the production turn call site threads the operator env ────────────────


def test_production_turn_call_site_threads_operator_env():
    """The real turn entry must pass the operator snapshot as ``base_env``."""
    src = Path(streaming.__file__).read_text(encoding="utf-8", errors="replace")
    needle = "            _begin_turn_generation({\n                **_safe_profile_runtime_env"
    idx = src.index(needle)
    close = src.index("_token_sent = False", idx)
    block = src[idx:close]
    assert "base_env" in block
    assert "operator_env" in src[max(0, idx - 30000):idx]
