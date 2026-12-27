import json

import pytest

from tests.test_issue9120_managed_providers import chat_as, installation, write_yaml  # noqa: F401
from api import config

ROUTE = "https://openrouter.ai/api/v1"


def _malformed(path):
    path.write_text("providers:\n\toffice: {}\n")


def _not_permitted(path):
    path.unlink()
    path.parent.chmod(0)


@pytest.mark.parametrize("damage", [_malformed, _not_permitted], ids=["malformed", "not-permitted"])
@pytest.mark.parametrize("source", ["process env", "saved login"])
def test_an_unreadable_managed_file_does_not_stop_other_credentials(
    installation, monkeypatch, tmp_path, damage, source  # noqa: F811
):
    write_yaml(installation.profile, {"model": {"provider": "openrouter", "default": "m1"}})
    key = "sk-or-not-a-secret-1"
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    if source == "process env":
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
    else:
        row = {"id": "row1", "label": "mine", "auth_type": "api_key", "priority": 0,
               "source": "manual", "access_token": key}
        (installation.home / "auth.json").write_text(json.dumps(
            {"version": 1, "providers": {}, "credential_pool": {"openrouter": [row]}}))
    damage(installation.managed)
    config.reload_config()
    config.invalidate_models_cache()
    try:
        status, _type, built = chat_as(monkeypatch, tmp_path, "m1", "openrouter")
    finally:
        installation.managed.parent.chmod(0o755)
    assert status == 200
    assert built == [("m1", ROUTE, key)]


@pytest.mark.parametrize("provider, official", [
    ("openai", "https://api.openai.com/v1"),
    ("x-ai", "https://api.x.ai/v1"),
    ("glm", "https://api.z.ai/api/paas/v4"),
    ("hf", "https://router.huggingface.co/v1"),
])
def test_an_alias_named_managed_key_reaches_the_providers_official_endpoint(
    installation, monkeypatch, tmp_path, provider, official  # noqa: F811
):
    key = "managed-not-a-secret-1"
    write_yaml(installation.profile, {
        "model": {"provider": provider, "default": "m1"},
        "providers": {provider: {"base_url": official}},
    })
    write_yaml(installation.managed, {"providers": {provider: {"api_key": key}}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, built = chat_as(monkeypatch, tmp_path, "m1", provider)
    assert status == 200
    assert built == [("m1", official, key)]


LAB = "https://lab.invalid/v1"
OTHER = "https://other.invalid/v1"
LAB_KEY = "managed-not-a-secret-000002"


def _lab_record(path):
    write_yaml(path, {"providers": {"mylab": {"base_url": LAB, "api_key": LAB_KEY}}})


def test_the_last_readable_copy_belongs_to_its_managed_location(
    installation, monkeypatch, tmp_path  # noqa: F811
):
    _lab_record(installation.managed)
    config.reload_config()
    assert not config.managed_credential_allows(LAB_KEY, OTHER)
    elsewhere = tmp_path / "managed-elsewhere"
    elsewhere.mkdir()
    _malformed(elsewhere / "config.yaml")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(elsewhere))
    config.reload_config()
    assert config.managed_credential_allows(LAB_KEY, OTHER)


def test_a_deleted_managed_file_clears_the_last_readable_copy(installation):  # noqa: F811
    _lab_record(installation.managed)
    config.reload_config()
    assert not config.managed_credential_allows(LAB_KEY, OTHER)
    installation.managed.unlink()
    config.reload_config()
    assert config.managed_credential_allows(LAB_KEY, OTHER)
    _malformed(installation.managed)
    config.reload_config()
    assert config.managed_credential_allows(LAB_KEY, OTHER)
