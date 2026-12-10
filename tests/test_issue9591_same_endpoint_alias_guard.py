"""#9591: a pick from the ``custom`` group whose model resolves to ANOTHER endpoint
(a ``providers.custom`` record) must not keep the saved ``ollama``/``vllm`` spelling.

The keep path writes the record's URL (master's ``resolved_base_url`` branch) but keeps
``provider: ollama``; the runtime then pairs ``providers.ollama``'s key with that URL, so
the next New Chat carries the Ollama record's key to the providers.custom endpoint.
Master stores ``custom`` + the record URL and the chat carries the record's own key.
"""
from pathlib import Path

import pytest
import yaml

import api.config as config

A = "http://127.0.0.1:11434/v1"
O = "http://ollama-auth.example.test/v1"
B = "https://relay.example.test/v1"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    import api.routes as routes
    old_cache, old_ts = config._available_models_cache, config._available_models_cache_ts
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "_get_config_path", lambda: Path(str(path)))
    monkeypatch.setattr(routes, "_get_config_path", lambda: Path(str(path)))
    yield path
    monkeypatch.undo()
    config.reload_config()
    config._available_models_cache, config._available_models_cache_ts = old_cache, old_ts


@pytest.fixture
def agent_aliases(monkeypatch):
    real = config._resolve_provider_alias

    def _alias(name):
        if str(name or "").strip().lower() in {"ollama", "vllm", "local"}:
            return "custom"
        return real(name)

    monkeypatch.setattr(config, "_resolve_provider_alias", _alias)


def _write(path, data):
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    config.reload_config()
    config.invalidate_models_cache()


def _block(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["model"]


def _cfg(saved, ollama_record_url):
    return {
        "model": {"provider": saved, "default": "a1", "base_url": A, "api_key": "DUMMY_KEY_A"},
        "providers": {
            "ollama": {"base_url": ollama_record_url, "api_key": "DUMMY_KEY_O"},
            "custom": {"base_url": B, "api_key": "DUMMY_KEY_B", "models": ["b1"]},
        },
    }


@pytest.mark.parametrize("ollama_record_url", [A, O], ids=["onboarding-same-url", "other-url"])
@pytest.mark.parametrize("saved", ["ollama", "vllm"])
def test_pick_of_a_record_model_from_custom_group_takes_masters_switch(config_file, agent_aliases, saved, ollama_record_url):
    _write(config_file, _cfg(saved, ollama_record_url))
    config.set_hermes_default_model("b1", provider="custom")
    block = _block(config_file)
    assert block["base_url"].rstrip("/") == B
    # The record URL must not be paired with the saved local-server spelling.
    assert block["provider"] == "custom"


@pytest.mark.parametrize("saved", ["ollama", "vllm"])
def test_pick_of_a_saved_endpoint_model_still_keeps_spelling_and_url(config_file, agent_aliases, saved):
    _write(config_file, _cfg(saved, A))
    config.set_hermes_default_model("a2", provider="custom")
    block = _block(config_file)
    assert block["provider"] == saved
    assert block["base_url"].rstrip("/") == A
    assert block["default"] == "a2"
