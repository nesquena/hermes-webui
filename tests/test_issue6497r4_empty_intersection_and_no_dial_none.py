"""Empty authoritative intersections and the no-dial None option (#6497, 2026-12-06).

Two edges from the maintainer's supplement at ``54ef64d5d550``:

1. An authoritative empty intersection must stay empty. With the 4.6 family and an
   explicit ``reasoning_efforts: ["max"]`` the resolver correctly answers ``[]`` (no
   level of the family ladder is declared), but ``coerce_reasoning_effort_for_model``
   restored the whole family ladder after filtering and returned a saved ``high``.
   Coercion has to tell an authoritative empty answer apart from missing metadata.
2. A no-dial model must not regain a dead None option. For an identified Grok model
   with no effort profile (``grok-4``), explicit ``reasoning_efforts: ["none", "low",
   "high"]`` left the resolver answering ``["none"]`` and the status advertising a
   toggle, while coercion always cleared ``none``. Family identity and profile
   availability are different questions.

Controls: a low-only declaration still clamps, no declaration still follows the family
ceiling, a real dial keeps its declared levels without ``none``, the GLM toggle-only
lane still advertises the toggle, and non-Grok families keep their ``none``.
"""

from __future__ import annotations

import os

import pytest

from api import config as cfg

FAMILY_46 = ["low", "medium", "high", "xhigh"]
LEGACY = ["low", "medium", "high"]


def _install_config(tmp_path, monkeypatch, yaml_text: str):
    path = tmp_path / "config.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    previous = os.environ.get("HERMES_CONFIG_PATH")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(path))
    cfg.reload_config()
    yield path
    if previous is None:
        os.environ.pop("HERMES_CONFIG_PATH", None)
    else:
        os.environ["HERMES_CONFIG_PATH"] = previous
    cfg.reload_config()


@pytest.fixture()
def provider_store_max_only(tmp_path, monkeypatch):
    """``providers:`` store declaring only ``max`` for grok-4.6 (above the family cap)."""
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
providers:
  xai:
    models:
      grok-4.6:
        reasoning_efforts: ["max"]
""",
    )


@pytest.fixture()
def custom_store_max_only(tmp_path, monkeypatch):
    """``custom_providers:`` store declaring only ``max`` for grok-4.6."""
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
custom_providers:
  - name: proxy
    base_url: "https://proxy.example/v1"
    model: grok-4.6
    reasoning_efforts: ["max"]
""",
    )


@pytest.fixture()
def provider_store_low(tmp_path, monkeypatch):
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
providers:
  xai:
    models:
      grok-4.6:
        reasoning_efforts: ["low"]
""",
    )


@pytest.fixture()
def custom_store_low(tmp_path, monkeypatch):
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
custom_providers:
  - name: proxy
    base_url: "https://proxy.example/v1"
    model: grok-4.6
    reasoning_efforts: ["low"]
""",
    )


@pytest.fixture()
def provider_store_no_dial_none(tmp_path, monkeypatch):
    """``providers:`` store giving the no-dial ``grok-4`` a None option."""
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
providers:
  xai:
    models:
      grok-4:
        reasoning_efforts: ["none", "low", "high"]
""",
    )


@pytest.fixture()
def custom_store_no_dial_none(tmp_path, monkeypatch):
    """``custom_providers:`` store giving the no-dial ``grok-4`` a None option."""
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
custom_providers:
  - name: proxy
    base_url: "https://proxy.example/v1"
    model: grok-4
    reasoning_efforts: ["none", "low", "high"]
""",
    )


@pytest.fixture()
def provider_store_dial_none(tmp_path, monkeypatch):
    """``providers:`` store for a real dial (grok-4.6) that also lists None."""
    yield from _install_config(
        tmp_path,
        monkeypatch,
        """
providers:
  xai:
    models:
      grok-4.6:
        reasoning_efforts: ["none", "low", "high"]
""",
    )


@pytest.fixture()
def empty_store(tmp_path, monkeypatch):
    yield from _install_config(tmp_path, monkeypatch, "model:\n  provider: xai\n")


# ── 1. An authoritative empty intersection stays empty ──────────────────────


@pytest.mark.parametrize(
    "fixture_name,lane", [("provider_store_max_only", "xai"), ("custom_store_max_only", "custom:proxy")]
)
def test_an_authoritative_empty_intersection_leaves_no_choices(fixture_name, lane, request):
    request.getfixturevalue(fixture_name)
    assert cfg.resolve_model_reasoning_efforts("grok-4.6", provider_id=lane) == []
    status = cfg.get_reasoning_status(model_id="grok-4.6", provider_id=lane)
    assert status["supported_efforts"] == []
    assert status["supports_reasoning_effort"] is False
    assert status["supports_thinking_toggle"] is False


@pytest.mark.parametrize(
    "fixture_name,lane", [("provider_store_max_only", "xai"), ("custom_store_max_only", "custom:proxy")]
)
@pytest.mark.parametrize("requested", ["high", "medium", "low", "max", "xhigh"])
def test_coercion_agrees_with_an_authoritative_empty_answer(requested, fixture_name, lane, request):
    """No resolved choice means nothing to coerce to — never revive the family ladder."""
    request.getfixturevalue(fixture_name)
    assert cfg.coerce_reasoning_effort_for_model(requested, "grok-4.6", provider_id=lane) == ""


# ── 2. The no-dial model does not advertise a dead None ─────────────────────


@pytest.mark.parametrize(
    "fixture_name,lane",
    [("provider_store_no_dial_none", "xai"), ("custom_store_no_dial_none", "custom:proxy")],
)
def test_a_no_dial_grok_model_drops_the_none_option(fixture_name, lane, request):
    request.getfixturevalue(fixture_name)
    assert cfg.resolve_model_reasoning_efforts("grok-4", provider_id=lane) == []
    status = cfg.get_reasoning_status(model_id="grok-4", provider_id=lane)
    assert status["supported_efforts"] == []
    assert status["supports_reasoning_effort"] is False
    assert status["supports_thinking_toggle"] is False
    assert status["reasoning_effort"] == ""
    assert cfg.coerce_reasoning_effort_for_model("none", "grok-4", provider_id=lane) == ""
    assert cfg.coerce_reasoning_effort_for_model("high", "grok-4", provider_id=lane) == ""


# ── Controls that must keep working ────────────────────────────────────────


@pytest.mark.parametrize(
    "fixture_name,lane", [("provider_store_low", "xai"), ("custom_store_low", "custom:proxy")]
)
@pytest.mark.parametrize("requested", ["high", "medium", "xhigh", "max"])
def test_control_a_low_only_declaration_still_clamps(requested, fixture_name, lane, request):
    request.getfixturevalue(fixture_name)
    assert cfg.resolve_model_reasoning_efforts("grok-4.6", provider_id=lane) == ["low"]
    assert cfg.coerce_reasoning_effort_for_model(requested, "grok-4.6", provider_id=lane) == "low"


def test_control_no_declaration_follows_the_family_ceiling(empty_store):
    assert cfg.resolve_model_reasoning_efforts("grok-4.6", provider_id="xai") == FAMILY_46
    assert cfg.coerce_reasoning_effort_for_model("max", "grok-4.6", provider_id="xai") == "xhigh"
    assert cfg.coerce_reasoning_effort_for_model("xhigh", "grok-4.5", provider_id="xai") == "high"


def test_control_a_real_dial_keeps_its_declared_levels_without_none(provider_store_dial_none):
    assert cfg.resolve_model_reasoning_efforts("grok-4.6", provider_id="xai") == ["low", "high"]
    status = cfg.get_reasoning_status(model_id="grok-4.6", provider_id="xai")
    assert status["supports_reasoning_effort"] is True
    assert status["supports_thinking_toggle"] is False
    assert "none" not in status["supported_efforts"]
    assert cfg.coerce_reasoning_effort_for_model("low", "grok-4.6", provider_id="xai") == "low"


def test_control_the_glm_toggle_only_lane_still_advertises_its_toggle(empty_store):
    status = cfg.get_reasoning_status(model_id="glm-4.5", provider_id="zai")
    assert status["supports_thinking_toggle"] is True
    assert status["supported_efforts"] == []


def test_control_a_non_grok_family_keeps_its_none(empty_store):
    assert cfg.coerce_reasoning_effort_for_model("none", "deepseek-v4", provider_id="deepseek") == "none"
    assert cfg.coerce_reasoning_effort_for_model("high", "deepseek-v4", provider_id="deepseek") == "high"


def test_control_identified_no_dial_ids_are_not_grok_dials(empty_store):
    """``grok-4`` is an identified Grok model whose profile is absent — not a dial."""
    assert cfg._grok_model_identity("grok-4", "xai") == "grok-4"
    assert cfg._grok_reasoning_profile("grok-4", "xai") is None
    assert cfg._grok_reasoning_profile("grok-4.5", "xai") is not None
