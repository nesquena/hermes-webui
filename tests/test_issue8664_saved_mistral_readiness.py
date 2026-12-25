"""Saved Mistral configs written before the canonical slug rename stay ready."""

from __future__ import annotations

from api import onboarding


def _saved_status(monkeypatch, tmp_path, *, provider="mistralai", env_values=None, providers=None):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    cfg = {"model": {"provider": provider, "default": "mistral-large-latest"}}
    if providers is not None:
        cfg["providers"] = providers

    monkeypatch.setattr(onboarding, "_HERMES_FOUND", True)
    monkeypatch.setattr(onboarding, "load_settings", lambda: {})
    monkeypatch.setattr(onboarding, "get_config", lambda: cfg)
    monkeypatch.setattr(onboarding, "verify_hermes_imports", lambda: (True, [], []))
    monkeypatch.setattr(onboarding, "load_workspaces", lambda: [])
    monkeypatch.setattr(onboarding, "get_last_workspace", lambda: None)
    monkeypatch.setattr(onboarding, "get_available_models", lambda: [])
    monkeypatch.setattr(onboarding, "_get_config_path", lambda: config_path)
    monkeypatch.setattr(onboarding, "_get_active_hermes_home", lambda: tmp_path)
    monkeypatch.setattr(onboarding, "_load_env_file", lambda _path: dict(env_values or {}))
    monkeypatch.setattr(onboarding, "save_settings", lambda _settings: None)
    monkeypatch.setattr(onboarding, "is_auth_enabled", lambda: False)
    monkeypatch.delenv("HERMES_WEBUI_SKIP_ONBOARDING", raising=False)
    return onboarding.get_onboarding_status()


def test_legacy_saved_mistral_env_key_remains_ready(monkeypatch, tmp_path):
    status = _saved_status(
        monkeypatch,
        tmp_path,
        env_values={"MISTRAL_API_KEY": "saved-env-canary"},
    )
    system = status["system"]
    assert system["provider_ready"] is True
    assert system["chat_ready"] is True
    assert system["setup_state"] == "ready"
    assert system["current_provider"] == "mistralai"


def test_legacy_saved_mistral_stored_key_remains_ready(monkeypatch, tmp_path):
    status = _saved_status(
        monkeypatch,
        tmp_path,
        providers={"mistralai": {"api_key": "saved-record-canary"}},
    )
    system = status["system"]
    assert system["provider_ready"] is True
    assert system["chat_ready"] is True
    assert system["setup_state"] == "ready"


def test_legacy_saved_mistral_without_credentials_stays_incomplete(monkeypatch, tmp_path):
    status = _saved_status(monkeypatch, tmp_path)
    system = status["system"]
    assert system["provider_ready"] is False
    assert system["chat_ready"] is False
    assert system["setup_state"] == "provider_incomplete"
