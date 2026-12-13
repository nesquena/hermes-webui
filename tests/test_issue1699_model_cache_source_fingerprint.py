"""Regression tests for #1699: /api/models cache must track external auth/config changes.

The bug: WebUI caches /api/models for 24h in memory and on disk. When a user
runs `hermes setup` in a terminal and the Hermes auth store switches the active
provider outside WebUI, the browser can keep seeing the previous provider's
PRIMARY badge until the cache is manually cleared or expires.
"""

import json
import sys
import time
import types

import api.config as config


def _reset_memory_cache() -> None:
    with config._available_models_cache_lock:
        config._available_models_cache = None
        config._available_models_cache_ts = 0.0
        if hasattr(config, "_available_models_cache_source_fingerprint"):
            config._available_models_cache_source_fingerprint = None
        config._cache_build_in_progress = False
        config._cache_build_cv.notify_all()


def _valid_models_cache(provider_id: str, model_id: str) -> dict:
    return {
        "active_provider": provider_id,
        "default_model": model_id,
        "configured_model_badges": {
            model_id: {"role": "primary", "label": "Primary", "provider": provider_id}
        },
        "groups": [
            {
                "provider": config._PROVIDER_DISPLAY.get(provider_id, provider_id.title()),
                "provider_id": provider_id,
                "models": [{"id": model_id, "label": model_id}],
            }
        ],
    }


def _write_auth_store(hermes_home, provider_id: str) -> None:
    hermes_home.mkdir(parents=True, exist_ok=True)
    (hermes_home / "auth.json").write_text(
        json.dumps({"active_provider": provider_id, "credential_pool": {}}),
        encoding="utf-8",
    )


def _configure_isolated_sources(tmp_path, monkeypatch, provider_id: str) -> None:
    hermes_home = tmp_path / "hermes-home"
    state_dir = tmp_path / "state"
    cache_path = state_dir / "models_cache.json"
    state_dir.mkdir(parents=True, exist_ok=True)

    hermes_home.mkdir(parents=True, exist_ok=True)
    config_path = hermes_home / "config.yaml"
    # Leave model.provider unset so get_available_models() must honor the auth
    # store's active_provider fallback, matching CLI setup/auth-store drift.
    config_path.write_text("model:\n  default: glm-5.1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(config_path))

    import api.profiles as profiles

    monkeypatch.setattr(profiles, "get_active_hermes_home", lambda: hermes_home)
    monkeypatch.setattr(config, "_models_cache_path", cache_path)

    # Keep the test hermetic without requiring hermes-agent to be installed in
    # CI: inject the tiny hermes_cli surface get_available_models() imports.
    fake_pkg = types.ModuleType("hermes_cli")
    fake_pkg.__path__ = []
    fake_models = types.ModuleType("hermes_cli.models")
    fake_models._PROVIDER_ALIASES = {}
    fake_models.list_available_providers = lambda: []
    fake_auth = types.ModuleType("hermes_cli.auth")
    fake_auth.get_auth_status = lambda provider_id: {
        "logged_in": False,
        "key_source": "",
    }
    monkeypatch.setitem(sys.modules, "hermes_cli", fake_pkg)
    monkeypatch.setitem(sys.modules, "hermes_cli.models", fake_models)
    monkeypatch.setitem(sys.modules, "hermes_cli.auth", fake_auth)

    _write_auth_store(hermes_home, provider_id)
    config.reload_config()
    _reset_memory_cache()


def test_memory_models_cache_invalidates_when_auth_store_active_provider_changes(
    tmp_path, monkeypatch
):
    _configure_isolated_sources(tmp_path, monkeypatch, "opencode-go")

    stale_openrouter = _valid_models_cache("openrouter", "minimax-m2.7")
    with config._available_models_cache_lock:
        config._available_models_cache = stale_openrouter
        config._available_models_cache_ts = time.monotonic()
        if hasattr(config, "_available_models_cache_source_fingerprint"):
            # Simulate a cache populated before the external CLI auth-store write.
            config._available_models_cache_source_fingerprint = {
                "auth_json": {"path": "old-auth.json", "mtime_ns": 1, "size": 10},
                "config_yaml": {"path": "old-config.yaml", "mtime_ns": 1, "size": 10},
            }

    result = config.get_available_models()

    assert result["active_provider"] == "opencode-go"
    assert not any(group.get("provider_id") == "openrouter" for group in result["groups"])
    assert any(group.get("provider_id") == "opencode-go" for group in result["groups"])


def test_disk_models_cache_invalidates_when_auth_store_active_provider_changes(
    tmp_path, monkeypatch
):
    _configure_isolated_sources(tmp_path, monkeypatch, "openrouter")
    stale_openrouter = _valid_models_cache("openrouter", "minimax-m2.7")
    config._save_models_cache_to_disk(stale_openrouter)
    assert config._models_cache_path.exists()

    # External terminal `hermes setup` changes auth.json, not WebUI's in-process cache.
    hermes_home = config._models_cache_path.parent.parent / "hermes-home"
    _write_auth_store(hermes_home, "opencode-go")
    _reset_memory_cache()

    result = config.get_available_models()

    assert result["active_provider"] == "opencode-go"
    assert not any(group.get("provider_id") == "openrouter" for group in result["groups"])
    assert any(group.get("provider_id") == "opencode-go" for group in result["groups"])


def test_disk_models_cache_still_loads_when_auth_and_config_sources_are_unchanged(
    tmp_path, monkeypatch
):
    _configure_isolated_sources(tmp_path, monkeypatch, "opencode-go")
    fresh_opencode = _valid_models_cache("opencode-go", "glm-5.1")
    config._save_models_cache_to_disk(fresh_opencode)
    _reset_memory_cache()

    result = config.get_available_models()

    # The disk-cache hit reconstructs `aliases` from current config (the save
    # path doesn't persist aliases); no config aliases here, so it's {}.
    assert result == {
        **fresh_opencode,
        "aliases": {},
        "configured_default_ownership": {
            "model": "glm-5.1",
            "provider": "opencode-go",
            "resolved_provider": "opencode-go",
            "state": "unknown",
        },
    }


def test_memory_models_cache_invalidates_when_static_catalog_changes(tmp_path, monkeypatch):
    _configure_isolated_sources(tmp_path, monkeypatch, "opencode-go")
    stale_opencode = _valid_models_cache("opencode-go", "glm-5.1")
    with config._available_models_cache_lock:
        config._available_models_cache = stale_opencode
        config._available_models_cache_ts = time.monotonic()
        config._available_models_cache_source_fingerprint = config._models_cache_source_fingerprint()

    updated_models = list(config._PROVIDER_MODELS["opencode-go"])
    updated_models.append({"id": "new-catalog-model", "label": "New Catalog Model"})
    monkeypatch.setitem(config._PROVIDER_MODELS, "opencode-go", updated_models)

    result = config.get_available_models()

    opencode_group = next(g for g in result["groups"] if g.get("provider_id") == "opencode-go")
    # The opencode-go static catalog now exceeds the picker overflow threshold
    # (_MODEL_PICKER_OVERFLOW_THRESHOLD), so the rebuilt group splits into a
    # visible `models` head plus an `extra_models` overflow tail. The newly
    # appended catalog entry is surfaced in that combined catalog — assert on
    # the full surface, not just the visible head, so this stays a pure
    # cache-invalidation regression check independent of the overflow cap.
    surfaced_ids = {
        m.get("id")
        for m in (opencode_group.get("models", []) + opencode_group.get("extra_models", []))
    }
    assert "new-catalog-model" in surfaced_ids


def test_disk_models_cache_invalidates_when_static_catalog_changes(tmp_path, monkeypatch):
    _configure_isolated_sources(tmp_path, monkeypatch, "opencode-go")
    stale_opencode = _valid_models_cache("opencode-go", "glm-5.1")
    config._save_models_cache_to_disk(stale_opencode)
    assert config._models_cache_path.exists()

    updated_models = list(config._PROVIDER_MODELS["opencode-go"])
    updated_models.append({"id": "new-disk-catalog-model", "label": "New Disk Catalog Model"})
    monkeypatch.setitem(config._PROVIDER_MODELS, "opencode-go", updated_models)
    _reset_memory_cache()

    result = config.get_available_models()

    assert result != stale_opencode
    opencode_group = next(g for g in result["groups"] if g.get("provider_id") == "opencode-go")
    # See sibling test: the oversized opencode-go catalog splits into
    # `models` + `extra_models`, so assert the appended entry is surfaced
    # across the combined picker catalog after cache invalidation.
    surfaced_ids = {
        m.get("id")
        for m in (opencode_group.get("models", []) + opencode_group.get("extra_models", []))
    }
    assert "new-disk-catalog-model" in surfaced_ids
