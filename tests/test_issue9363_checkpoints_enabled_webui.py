"""#9363: WebUI-created agents must honour ``checkpoints.enabled``.

Before this fix the streaming kwargs block never passed ``checkpoints_enabled``
to ``AIAgent``, so every WebUI-created agent fell back to the constructor
default (``False``) and filesystem checkpoints never fired no matter what the
operator had in ``config.yaml``. The messaging gateway
(``gateway/run.py::_checkpoint_agent_kwargs``) and the TUI gateway
(``tui_gateway/checkpoints.py::resolve_checkpoints_enabled``) already resolve
this; the WebUI was the only entry point that did not.

These tests pin the resolution contract (env override, legacy bool section,
``DEFAULT_CONFIG`` fallback, config-read failure = disabled) and the guarded
injection into the agent kwargs dict. They do not create a real agent.
"""
from __future__ import annotations

import pytest

import api.streaming as streaming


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


@pytest.mark.parametrize("cfg", [{}, {"checkpoints": {}}, {"checkpoints": "nonsense"}, None])
def test_absent_or_malformed_section_falls_to_default_false(cfg):
    # DEFAULT_CONFIG["checkpoints"]["enabled"] is False today; this asserts the
    # fallback contract, not that checkpoints are permanently off.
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
    import hermes_cli.config as agent_config

    monkeypatch.setattr(
        agent_config,
        "load_config",
        lambda: {"checkpoints": {"enabled": True}},
    )
    assert streaming._checkpoints_enabled_from_config() is True


def test_load_config_failure_degrades_to_false(monkeypatch):
    import hermes_cli.config as agent_config

    def _boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(agent_config, "load_config", _boom)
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
    import inspect

    src = inspect.getsource(streaming)
    assert "_apply_checkpoints_kwargs(_agent_kwargs, _agent_params, _cfg)" in src
