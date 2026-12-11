"""Regression tests for #9591 — Settings Save dropped ``model.base_url`` when the
picker group spelled the *same* provider differently.

The Settings picker groups configured models under a **group id**, not under the
provider spelling stored in ``config.yaml``.  Switching model *inside* the same
provider therefore reached ``set_hermes_default_model()`` as a "provider
change" whenever the two spellings differed:

* a provider saved as ``ollama`` is rendered under the generic ``custom``
  group (the group that serves the configured ``model.base_url`` endpoint);
* a provider saved as ``claude`` (with a proxy ``base_url``) is rendered under
  ``anthropic`` (``_PROVIDER_ALIASES["claude"] == "anthropic"``).

The old spelling comparison then took the #4728 branch and popped
``model.base_url``, sending New Chat to the wrong endpoint (or to none).

The fix compares provider **identity** — both sides canonicalised through
``_resolve_provider_alias``, with the bare generic ``custom`` group treated as
the same provider as the named provider its configured endpoint serves.  A real
provider switch (``ollama`` -> ``openai``, ``anthropic`` -> ``openai``,
anything -> ``custom:<slug>``) still drops the stale URL (guard from #4728).
"""

import yaml

import api.config as cfg


def _save(tmp_path, monkeypatch, config_text, model, provider=None):
    """Run ``set_hermes_default_model`` against a throwaway config.yaml."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    monkeypatch.setattr(cfg, "_get_config_path", lambda: config_path)
    cfg.reload_config()
    try:
        result = cfg.set_hermes_default_model(model, provider=provider)
    finally:
        cfg.reload_config()
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    return result, saved, config_path


OLLAMA_CONFIG = (
    "model:\n"
    "  default: llama3.2\n"
    "  provider: ollama\n"
    "  base_url: http://127.0.0.1:11434/v1\n"
)

CLAUDE_PROXY_CONFIG = (
    "model:\n"
    "  default: claude-sonnet-4.6\n"
    "  provider: claude\n"
    "  base_url: http://proxy.internal:8080/v1\n"
)

LMSTUDIO_CONFIG = (
    "model:\n"
    "  default: qwen3\n"
    "  provider: lmstudio\n"
    "  base_url: http://127.0.0.1:1234/v1\n"
)


# ── The two scenarios from the issue ─────────────────────────────────────


def test_model_switch_under_custom_group_keeps_ollama_base_url(tmp_path, monkeypatch):
    """Saved provider ``ollama`` + picker group ``custom`` is not a switch."""
    result, saved, _ = _save(
        tmp_path, monkeypatch, OLLAMA_CONFIG, "qwen2.5-coder:7b", provider="custom"
    )

    model_cfg = saved["model"]
    assert model_cfg["base_url"] == "http://127.0.0.1:11434/v1", (
        "switching model inside the configured endpoint must keep model.base_url; "
        "got %r" % (model_cfg.get("base_url"),)
    )
    assert model_cfg["provider"] == "ollama", (
        "the provider spelling already saved in config.yaml must survive a save "
        "that came from the picker's generic 'custom' group; got %r"
        % (model_cfg.get("provider"),)
    )
    assert model_cfg["default"] == "qwen2.5-coder:7b"
    assert result["ok"] is True


def test_model_switch_under_anthropic_group_keeps_claude_proxy_base_url(tmp_path, monkeypatch):
    """Saved provider ``claude`` + picker group ``anthropic`` is the same provider."""
    result, saved, _ = _save(
        tmp_path, monkeypatch, CLAUDE_PROXY_CONFIG, "claude-opus-4.6", provider="anthropic"
    )

    model_cfg = saved["model"]
    assert model_cfg["base_url"] == "http://proxy.internal:8080/v1", (
        "claude/anthropic is an alias pair: switching model must keep the proxy "
        "base_url; got %r" % (model_cfg.get("base_url"),)
    )
    assert model_cfg["provider"] == "claude", (
        "the saved provider spelling must be preserved for an alias-only change; "
        "got %r" % (model_cfg.get("provider"),)
    )
    assert model_cfg["default"] == "claude-opus-4.6"
    assert result["ok"] is True


# ── A real provider switch still drops the stale URL (#4728) ─────────────


def test_real_switch_ollama_to_openai_replaces_base_url(tmp_path, monkeypatch):
    _, saved, _ = _save(tmp_path, monkeypatch, OLLAMA_CONFIG, "gpt-5.5", provider="openai")

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "openai"
    assert model_cfg["base_url"] == "https://api.openai.com/v1"
    assert "127.0.0.1:11434" not in yaml.safe_dump(model_cfg)


def test_real_switch_claude_proxy_to_openai_drops_base_url(tmp_path, monkeypatch):
    _, saved, _ = _save(
        tmp_path, monkeypatch, CLAUDE_PROXY_CONFIG, "gpt-5.5", provider="openai"
    )

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "openai"
    assert "proxy.internal" not in yaml.safe_dump(model_cfg)


def test_real_switch_to_named_custom_provider_drops_base_url(tmp_path, monkeypatch):
    """``custom:<slug>`` is a distinct provider — #4728 still drops the old URL."""
    _, saved, _ = _save(
        tmp_path, monkeypatch, OLLAMA_CONFIG, "llama3.2", provider="custom:box"
    )

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "custom:box"
    assert "base_url" not in model_cfg, (
        "a real switch to another custom provider must not keep the previous "
        "endpoint; got %r" % (model_cfg.get("base_url"),)
    )


def test_saved_custom_group_to_openai_is_a_real_switch(tmp_path, monkeypatch):
    """The generic group is only interchangeable on the REQUEST side.

    Going from a saved ``provider: custom`` to a named provider is a real
    switch: the old endpoint must be replaced, not preserved because the
    resolver echoed it back for the new model (CI regression)."""
    config_text = (
        "model:\n"
        "  provider: custom\n"
        "  default: gpt-5.5\n"
        "  base_url: http://old.local/v1\n"
    )
    _, saved, _ = _save(tmp_path, monkeypatch, config_text, "gpt-5.5", provider="openai")

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "openai"
    assert model_cfg["base_url"] == "https://api.openai.com/v1"
    assert "old.local" not in yaml.safe_dump(model_cfg)


# ── Shapes that already worked must keep working ─────────────────────────


def test_lmstudio_group_equal_to_spelling_keeps_base_url(tmp_path, monkeypatch):
    _, saved, _ = _save(
        tmp_path, monkeypatch, LMSTUDIO_CONFIG, "qwen3-32b", provider="lmstudio"
    )

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "lmstudio"
    assert model_cfg["base_url"] == "http://127.0.0.1:1234/v1"


def test_legacy_local_provider_is_healed_and_keeps_base_url(tmp_path, monkeypatch):
    """``provider: local`` is still rewritten to ``custom`` (#1384) and the
    configured endpoint is preserved."""
    config_text = (
        "model:\n"
        "  default: qwen2.5-coder:14b\n"
        "  provider: local\n"
        "  base_url: http://127.0.0.1:11434/v1\n"
    )
    _, saved, _ = _save(tmp_path, monkeypatch, config_text, "qwen2.5-coder:14b")

    model_cfg = saved["model"]
    assert model_cfg["provider"] == "custom", "provider: local must never be persisted"
    assert model_cfg["base_url"] == "http://127.0.0.1:11434/v1"


# ── Endpoint evidence comes from the saved config, not from the network ──


def test_declared_provider_base_url_is_the_preserved_source(tmp_path, monkeypatch):
    """When ``providers.ollama.base_url`` matches the saved endpoint, preserving
    ``model.base_url`` must leave that provider key untouched."""
    config_text = (
        "model:\n"
        "  default: llama3.2\n"
        "  provider: ollama\n"
        "  base_url: http://127.0.0.1:11434/v1\n"
        "providers:\n"
        "  ollama:\n"
        "    base_url: http://127.0.0.1:11434/v1\n"
    )
    _, saved, _ = _save(
        tmp_path, monkeypatch, config_text, "qwen2.5-coder:7b", provider="custom"
    )

    assert saved["model"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert saved["model"]["provider"] == "ollama"
    assert saved["providers"]["ollama"]["base_url"] == "http://127.0.0.1:11434/v1", (
        "the declared providers.<id>.base_url key must not be renamed or removed"
    )


def test_generic_custom_group_with_different_declared_endpoint_is_a_switch(tmp_path, monkeypatch):
    """The generic ``custom`` group serves ``model.base_url`` only.  When the
    named provider declares a *different* endpoint, this is a real switch and
    the stale URL must be dropped instead of silently reused."""
    config_text = (
        "model:\n"
        "  default: llama3.2\n"
        "  provider: ollama\n"
        "  base_url: http://127.0.0.1:11434/v1\n"
        "providers:\n"
        "  ollama:\n"
        "    base_url: http://127.0.0.1:9999/v1\n"
    )
    _, saved, _ = _save(
        tmp_path, monkeypatch, config_text, "qwen2.5-coder:7b", provider="custom"
    )

    assert "base_url" not in saved["model"], (
        "the picker group points at a different endpoint than the named "
        "provider's declared one; keeping the old URL would route there"
    )
    assert saved["providers"]["ollama"]["base_url"] == "http://127.0.0.1:9999/v1"


def test_same_endpoint_wins_without_the_agent_alias(tmp_path, monkeypatch):
    """CI runs without the Agent's optional alias table (``ollama -> custom``).

    The same-endpoint evidence must be enough on its own, otherwise this exact
    shape still deletes ``model.base_url`` in CI (#9591 review)."""
    def _local_table_only(name):
        raw = str(name or "").strip().lower()
        return cfg._PROVIDER_ALIASES.get(raw, raw)

    monkeypatch.setattr(cfg, "_resolve_provider_alias", _local_table_only)
    _, saved, _ = _save(
        tmp_path, monkeypatch, OLLAMA_CONFIG, "qwen2.5-coder:7b", provider="custom"
    )

    assert saved["model"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert saved["model"]["provider"] == "ollama"


def test_env_backed_model_base_url_is_kept_raw(tmp_path, monkeypatch):
    """``model.base_url: ${VAR}`` must compare expanded but stay raw on disk."""
    monkeypatch.setenv("WT9591_OLLAMA_URL", "http://127.0.0.1:11434/v1")
    config_text = (
        "model:\n"
        "  default: llama3.2\n"
        "  provider: ollama\n"
        "  base_url: ${WT9591_OLLAMA_URL}\n"
    )
    _, saved, _ = _save(
        tmp_path, monkeypatch, config_text, "qwen2.5-coder:7b", provider="custom"
    )

    assert saved["model"]["base_url"] == "${WT9591_OLLAMA_URL}", (
        "an env reference must not be expanded into config.yaml; got %r"
        % (saved["model"].get("base_url"),)
    )
    assert saved["model"]["provider"] == "ollama"


def test_env_backed_declared_provider_endpoint_compares_expanded(tmp_path, monkeypatch):
    """A ``providers.<id>.base_url`` env reference is expanded for the endpoint
    comparison and left untouched by the save."""
    monkeypatch.setenv("WT9591_DECLARED_URL", "http://127.0.0.1:11434/v1")
    config_text = (
        "model:\n"
        "  default: llama3.2\n"
        "  provider: ollama\n"
        "  base_url: http://127.0.0.1:11434/v1\n"
        "providers:\n"
        "  ollama:\n"
        "    base_url: ${WT9591_DECLARED_URL}\n"
    )
    _, saved, _ = _save(
        tmp_path, monkeypatch, config_text, "qwen2.5-coder:7b", provider="custom"
    )

    assert saved["model"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert saved["model"]["provider"] == "ollama"
    assert saved["providers"]["ollama"]["base_url"] == "${WT9591_DECLARED_URL}"

