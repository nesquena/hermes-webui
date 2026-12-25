import pytest
from tests import test_issue9120_managed_providers as _managed
from tests.test_issue9120_managed_providers import (
    KEY, URL, _manage, chat_as, write_yaml,
)

installation = _managed.installation  # the shared fixture, re-exported for this module

OFFICE = "http://office-box:11434/v1"
MINE = "http://localhost:11434/v1"


@pytest.mark.parametrize("own_key, managed_key", [
    ("ollama", "ollama"),
    ("lm-studio", "lm-studio"),
    ("sk-proj-test-9f3a77c1", "test"),
    ("sk-proj-my-own-key-123", "sk-proj-${TEAM_TOKEN}"),
])
@pytest.mark.parametrize("shape", ["providers", "custom_providers", "model"])
def test_a_profiles_own_server_and_key_keep_working(
    installation, monkeypatch, tmp_path, shape, own_key, managed_key
):
    own = {"base_url": MINE, "api_key": own_key}
    name = "custom" if shape == "model" else "custom:mine"
    profile = {"model": {"provider": name, "default": "m1", **(own if shape == "model" else {})}}
    if shape == "providers":
        profile["providers"] = {"mine": own}
    elif shape == "custom_providers":
        profile["custom_providers"] = [{"name": "mine", **own}]
    write_yaml(installation.profile, profile)
    _manage(installation, {"providers": {"office": {"base_url": OFFICE, "api_key": managed_key}}})
    status, _type, built = chat_as(monkeypatch, tmp_path, "m1", name)
    assert status == 200
    assert built == [("m1", MINE, own_key)]


@pytest.mark.parametrize("managed", [
    {"model": {"provider": "custom", "base_url": URL, "api_key": KEY}},
    {"model": {"provider": "custom", "api_base": URL, "api_key": KEY}},
    {"base_url": URL, "model": {"provider": "custom", "api_key": KEY}},
    {"api_base": URL, "model": {"provider": "custom", "api_key": KEY}},
], ids=["model.base_url", "model.api_base", "root base_url", "root api_base"])
def test_every_spelling_the_agent_reads_declares_the_managed_endpoint(
    installation, monkeypatch, tmp_path, managed
):
    write_yaml(installation.profile, {"model": {"provider": "custom", "default": "m1"}})
    _manage(installation, managed)
    status, _type, built = chat_as(monkeypatch, tmp_path, "m1", "custom")
    assert status == 200
    assert built == [("m1", URL, KEY)]


@pytest.mark.parametrize("provider, official", [
    ("deepseek", "https://api.deepseek.com/v1"),
    ("openai-api", "https://api.openai.com/v1"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("nvidia", "https://integrate.api.nvidia.com/v1"),
])
def test_a_managed_key_without_an_endpoint_still_reaches_the_providers_official_one(
    installation, monkeypatch, tmp_path, provider, official
):
    write_yaml(installation.profile, {
        "model": {"provider": provider, "default": "m1"},
        "providers": {provider: {"base_url": official}},
    })
    _manage(installation, {"providers": {provider: {"api_key": KEY}}})
    status, _type, built = chat_as(monkeypatch, tmp_path, "m1", provider)
    assert status == 200
    assert built == [("m1", official, KEY)]
