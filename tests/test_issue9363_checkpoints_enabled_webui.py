"""#9363: WebUI-created agents must honour ``checkpoints.enabled``.

Before this fix the streaming kwargs block never passed ``checkpoints_enabled``
to ``AIAgent``, so every WebUI-created agent fell back to the constructor
default (``False``) and filesystem checkpoints never fired no matter what the
operator had in ``config.yaml``. The messaging gateway
(``gateway/session_worker_construct.py::checkpoint_agent_kwargs``) and the TUI gateway
(``tui_gateway/checkpoints.py::resolve_checkpoints_enabled``) already resolve
this; the WebUI was the only entry point that did not.

These tests pin the resolution contract (env override, legacy bool section,
``DEFAULT_CONFIG`` fallback, config-read failure = disabled) and the guarded
injection into the agent kwargs dict. They do not create a real agent.
"""
from __future__ import annotations

import sys
import types

import pytest

import api.streaming as streaming


def _install_agent_config_stub(monkeypatch, load_config):
    """Install a stub ``hermes_cli.config`` for this test.

    CI runs the WebUI suite without hermes-agent installed (it reports
    "hermes-agent not found" and skips the agent-dependent tests), so importing
    the real ``hermes_cli.config`` at test level would fail the whole file with
    ``ModuleNotFoundError``. The stub keeps these resolution tests running and
    hermetic everywhere, and ``monkeypatch`` restores the real modules after
    each test.
    """
    config_mod = types.ModuleType("hermes_cli.config")
    config_mod.load_config = load_config
    config_mod.DEFAULT_CONFIG = {"checkpoints": {"enabled": False}}
    package = types.ModuleType("hermes_cli")
    package.__path__ = []
    package.config = config_mod
    monkeypatch.setitem(sys.modules, "hermes_cli", package)
    monkeypatch.setitem(sys.modules, "hermes_cli.config", config_mod)
    return config_mod


@pytest.fixture(autouse=True)
def _clear_checkpoints_env(monkeypatch):
    # Resolution checks HERMES_TUI_CHECKPOINTS first; keep each test hermetic.
    monkeypatch.delenv("HERMES_TUI_CHECKPOINTS", raising=False)


def test_enabled_true_from_config_section():
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": {"enabled": True}}
    ) is True


def test_enabled_false_from_config_section():
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": {"enabled": False}}
    ) is False


def test_legacy_bool_true_section_still_works():
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": True}
    ) is True
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": False}
    ) is False


@pytest.mark.parametrize(
    "cfg", [{}, {"checkpoints": {}}, {"checkpoints": "nonsense"}, None]
)
def test_absent_or_malformed_section_falls_to_default_false(monkeypatch, cfg):
    # DEFAULT_CONFIG["checkpoints"]["enabled"] is False today; this asserts the
    # fallback contract, not that checkpoints are permanently off. The stub
    # keeps the cfg=None case (which calls load_config) hermetic.
    _install_agent_config_stub(monkeypatch, lambda: {})
    assert streaming._checkpoints_enabled_from_config(cfg) is False


def test_env_override_wins(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_CHECKPOINTS", "1")
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": {"enabled": False}}
    ) is True
    monkeypatch.setenv("HERMES_TUI_CHECKPOINTS", "0")
    assert streaming._checkpoints_enabled_from_config(
        {"checkpoints": {"enabled": True}}
    ) is False


def test_reads_load_config_when_cfg_is_none(monkeypatch):
    _install_agent_config_stub(
        monkeypatch, lambda: {"checkpoints": {"enabled": True}}
    )
    assert streaming._checkpoints_enabled_from_config() is True


def test_load_config_failure_degrades_to_false(monkeypatch):
    def _boom():
        raise RuntimeError("config unreadable")

    _install_agent_config_stub(monkeypatch, _boom)
    # Must not raise: a config read failure cannot take down the stream.
    assert streaming._checkpoints_enabled_from_config() is False


def test_injection_adds_kwarg_when_agent_supports_it():
    kwargs = {"model": "m"}
    streaming._apply_checkpoints_kwargs(
        kwargs, {"model", "checkpoints_enabled"}, {"checkpoints": {"enabled": True}}
    )
    assert kwargs["checkpoints_enabled"] is True

    other = {"model": "m"}
    streaming._apply_checkpoints_kwargs(
        other, {"model", "checkpoints_enabled"}, {"checkpoints": {"enabled": False}}
    )
    assert other["checkpoints_enabled"] is False


def test_injection_skipped_for_older_agent_build():
    # An agent build without the kwarg must keep working: nothing is injected.
    kwargs = {"model": "m"}
    streaming._apply_checkpoints_kwargs(
        kwargs, {"model", "provider"}, {"checkpoints": {"enabled": True}}
    )
    assert "checkpoints_enabled" not in kwargs


def test_streaming_kwargs_block_calls_injection():
    # Guard the wiring itself: the agent kwargs block must invoke the helper,
    # not merely define it. Deleting the call site is the #9363 regression.
    # Parse the AST instead of grepping the source: a substring check would
    # still match a commented-out call, which is exactly how the regression
    # would come back.
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(streaming))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_apply_checkpoints_kwargs"
    ]
    assert calls, "the agent kwargs block no longer calls _apply_checkpoints_kwargs"
    args = calls[0].args
    assert [getattr(arg, "id", None) for arg in args] == [
        "_agent_kwargs",
        "_agent_params",
        "_cfg",
    ]
