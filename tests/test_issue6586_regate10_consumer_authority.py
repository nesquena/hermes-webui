"""#6586 re-gate 10 — the captured sandbox root must reach the real Docker consumer.

Review of 2026-12-06T02:29:39Z on head ``d64e74ded``: the installer replaces
``tools.environments.base.get_sandbox_dir``, but the installed Agent's Docker
module binds that function into its own namespace at import time
(``terminal_backends/docker.py:26``) and its persistent-storage builder calls the
retained reference (``terminal_backends/docker.py:903``);
``terminal_backends/docker_ownership.py:42`` retains it too (used at line 123).
Replacing the defining module's attribute therefore does not replace the
reference the constructor actually calls.

Cases 1-3 fail on the reviewed head with the ordinary import order (consumer
imported before installation).  Cases 4-5 are controls that pass on both heads:
the unbound accessor keeps the ambient root, and a second installation must not
nested-wrap the same function.
"""

import importlib
import sys
import tempfile
import threading
import types
from pathlib import Path

import pytest

pytest.importorskip("terminal_backends.environment")

# Ordinary import order: the consumers bind get_sandbox_dir BEFORE any install.
import terminal_backends.docker as docker_mod
import terminal_backends.docker_ownership as ownership_mod
import terminal_backends.environment as environment_mod

from tests.test_terminal_backend_generation_6586 import (
    _build_fake_terminal_tool_module,
)

_ORIGINAL_GET_SANDBOX_DIR = environment_mod.get_sandbox_dir
_CONSUMERS = (docker_mod, ownership_mod)


def _restore_accessors():
    environment_mod.get_sandbox_dir = _ORIGINAL_GET_SANDBOX_DIR
    for mod in _CONSUMERS:
        if hasattr(mod, "get_sandbox_dir"):
            mod.get_sandbox_dir = _ORIGINAL_GET_SANDBOX_DIR
    streaming = importlib.import_module("api.streaming")
    streaming._terminal_env_guard_installed = False
    streaming._TURN_BACKEND_CONFIG.set(None)


@pytest.fixture(autouse=True)
def _isolate_sandbox_accessors():
    _restore_accessors()
    yield
    _restore_accessors()


@pytest.fixture
def sandbox_roots(monkeypatch):
    ambient = Path(tempfile.mkdtemp(prefix="ambient-sandbox-"))
    turn = Path(tempfile.mkdtemp(prefix="turn-sandbox-"))
    monkeypatch.setenv("TERMINAL_SANDBOX_DIR", str(ambient))
    return ambient, turn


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


def _install(monkeypatch):
    streaming = importlib.import_module("api.streaming")
    _fake_modules(monkeypatch)
    streaming._install_terminal_env_generation_guard()
    assert streaming._terminal_env_guard_installed is True
    return streaming


def _binding(streaming, turn):
    return streaming._TURN_BACKEND_CONFIG.set(
        types.MappingProxyType({"TERMINAL_SANDBOX_DIR": str(turn)})
    )


# 1) ── the container constructor's retained reference ────────────────────────

def test_docker_consumer_reads_the_turn_root(monkeypatch, sandbox_roots):
    """``terminal_backends.docker`` holds the pre-installation function object."""
    ambient, turn = sandbox_roots
    streaming = _install(monkeypatch)
    token = _binding(streaming, turn)
    try:
        assert Path(docker_mod.get_sandbox_dir()) == turn
        assert docker_mod.get_sandbox_dir is environment_mod.get_sandbox_dir
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


def test_ownership_consumer_reads_the_turn_root(monkeypatch, sandbox_roots):
    """``terminal_backends.docker_ownership`` retains the same reference."""
    ambient, turn = sandbox_roots
    streaming = _install(monkeypatch)
    token = _binding(streaming, turn)
    try:
        assert Path(ownership_mod.get_sandbox_dir()) == turn
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


# 2) ── a consumer imported AFTER installation still gets the authority ──────

def test_consumer_imported_after_installation_reads_the_turn_root(
    monkeypatch, sandbox_roots
):
    ambient, turn = sandbox_roots
    streaming = _install(monkeypatch)
    late = types.ModuleType("late_sandbox_consumer")
    exec(
        "from terminal_backends.environment import get_sandbox_dir",
        late.__dict__,
    )
    token = _binding(streaming, turn)
    try:
        assert Path(late.get_sandbox_dir()) == turn
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


# 3) ── controls ─────────────────────────────────────────────────────────────

def test_unbound_consumers_keep_the_ambient_root(monkeypatch, sandbox_roots):
    """No bound turn: every consumer keeps ordinary ambient behavior."""
    ambient, turn = sandbox_roots
    _install(monkeypatch)
    assert Path(environment_mod.get_sandbox_dir()) == ambient
    assert Path(docker_mod.get_sandbox_dir()) == ambient
    assert Path(ownership_mod.get_sandbox_dir()) == ambient


def test_installation_is_idempotent(monkeypatch, sandbox_roots):
    """A second installation must reuse the installed wrapper, never nest it."""
    ambient, turn = sandbox_roots
    streaming = _install(monkeypatch)
    first = environment_mod.get_sandbox_dir
    streaming._terminal_env_guard_installed = False
    streaming._install_terminal_env_generation_guard()
    assert environment_mod.get_sandbox_dir is first
    assert getattr(first, "_is_webui_guard", False) is True
    token = _binding(streaming, turn)
    try:
        assert Path(environment_mod.get_sandbox_dir()) == turn
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


# 4) ── a bound turn without TERMINAL_SANDBOX_DIR never reads the ambient root ──

def _empty_binding(streaming):
    return streaming._TURN_BACKEND_CONFIG.set(types.MappingProxyType({}))


def test_bound_turn_with_default_root_ignores_another_turns_ambient_dir(
    monkeypatch, sandbox_roots
):
    """Profile B (no ``TERMINAL_SANDBOX_DIR``) must resolve ``{HERMES_HOME}/sandboxes``.

    ``sandbox_roots`` leaves the ambient ``TERMINAL_SANDBOX_DIR`` pointing at
    another profile's root (what a concurrent turn writes into the process
    environment).  A bound turn whose frozen config carries no
    ``TERMINAL_SANDBOX_DIR`` expects the default root, so every consumer must
    derive it from ``get_hermes_home()`` rather than consulting the environment.
    """
    ambient, _turn = sandbox_roots
    streaming = _install(monkeypatch)
    expected = Path(environment_mod.get_hermes_home()) / "sandboxes"
    token = _empty_binding(streaming)
    try:
        assert Path(environment_mod.get_sandbox_dir()) == expected
        assert Path(docker_mod.get_sandbox_dir()) == expected
        assert Path(ownership_mod.get_sandbox_dir()) == expected
        assert Path(docker_mod.get_sandbox_dir()) != ambient
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)


def test_uncreatable_sandbox_root_surfaces_instead_of_being_returned(
    monkeypatch, sandbox_roots
):
    """mkdir parity with the installed accessor (review note).

    The wrapper used to swallow the creation failure and hand back a path that
    does not exist; the bound-turn root now behaves like the installed accessor
    so a broken root reaches the caller.
    """
    ambient, _turn = sandbox_roots
    streaming = _install(monkeypatch)
    blocker = Path(tempfile.mkdtemp(prefix="sandbox-root-blocker-")) / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    uncreatable = types.MappingProxyType(
        {"TERMINAL_SANDBOX_DIR": str(blocker / "nested")}
    )
    token = streaming._TURN_BACKEND_CONFIG.set(uncreatable)
    try:
        with pytest.raises(OSError):
            docker_mod.get_sandbox_dir()
        with pytest.raises(OSError):
            ownership_mod.get_sandbox_dir()
    finally:
        streaming._TURN_BACKEND_CONFIG.reset(token)
