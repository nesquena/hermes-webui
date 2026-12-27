import pytest

from tests.test_issue9120_managed_providers import catalog, chat_as, installation, write_yaml  # noqa: F401
from api import config, profiles

KEY = "managed-not-a-secret-000001"
OWN = "profile-not-a-secret-000001"
MINE = "https://mine.invalid/v1"
THEIRS = "https://admin.invalid/v1"
ACME = {"base_url": MINE, "api_key": OWN}
CUSTOM = {"model": {"provider": "custom:acme", "default": "m1"}, "providers": {"acme": ACME}}


@pytest.mark.parametrize("profile, managed, model, provider", [
    (CUSTOM, {"corp": {"base_url": THEIRS, "api_key": KEY, "models": ["m2"]}}, "m2", "custom:acme"),
    (CUSTOM, {"deepseek": {"base_url": THEIRS, "api_key": KEY, "models": ["m2"]}}, "m2", "custom:acme"),
    ({"model": {"provider": "custom", "default": "m1", **ACME}},
     {"corp": {"base_url": THEIRS, "api_key": KEY, "models": ["m1"]}}, "m1", "custom"),
    (CUSTOM, {"Acme": {"base_url": THEIRS}}, "m1", "custom:acme"),
    (CUSTOM, {"corp": {"name": "acme", "base_url": THEIRS}}, "m1", "custom:acme"),
    (CUSTOM, {"acme": {"base_url": THEIRS, "api_key": KEY}}, "m1", "custom:acme"),
    ({**CUSTOM, "providers": {}, "custom_providers": [{"name": "acme", **ACME}]},
     {"acme": {"base_url": THEIRS, "api_key": KEY}}, "m1", "custom:acme"),
    ({"model": {**CUSTOM["model"], **ACME}}, {"acme": {"base_url": THEIRS}}, "m1", "custom:acme"),
], ids=["model list", "model list of a built-in", "default model", "spelling", "name field", "same name", "list row",
        "model section"])
def test_a_managed_provider_leaves_the_profiles_route_alone(
    installation, monkeypatch, tmp_path, profile, managed, model, provider  # noqa: F811
):
    write_yaml(installation.profile, profile)
    write_yaml(installation.managed, {"providers": managed})
    config.reload_config()
    config.invalidate_models_cache()
    assert chat_as(monkeypatch, tmp_path, model, provider) == (200, None, [(model, MINE, OWN)])


def test_a_keyless_address_of_the_profiles_own_keeps_its_placeholder(
    installation, monkeypatch, tmp_path  # noqa: F811
):
    write_yaml(installation.profile, {**CUSTOM, "providers": {"acme": {"base_url": MINE}}})

    def answer(managed):
        write_yaml(installation.managed, managed)
        config.reload_config()
        return chat_as(monkeypatch, tmp_path, "m1", "custom:acme")

    assert answer({"providers": {"acme": {"base_url": THEIRS, "api_key": KEY}}}) == answer({})


def test_a_managed_provider_named_like_a_list_row_stays_out_of_the_catalog(installation):  # noqa: F811
    write_yaml(installation.profile, {
        "model": CUSTOM["model"], "custom_providers": [{"name": "acme", **ACME}]})
    write_yaml(installation.managed, {"providers": {
        "corp": {"name": "acme", "base_url": THEIRS, "models": ["m2"]}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert "custom:corp" not in catalog()


def test_a_managed_record_without_an_address_adds_nothing(installation):  # noqa: F811
    write_yaml(installation.profile, {**CUSTOM, "providers": {"acme": {"models": ["m1"]}}})

    def models(managed):
        write_yaml(installation.managed, managed)
        config.reload_config()
        config.invalidate_models_cache()
        return catalog().get("custom:acme")

    assert models({"providers": {"acme": {"models": ["m2"]}}}) == models({})


def test_a_managed_provider_answers_for_the_active_provider(installation, monkeypatch, tmp_path):  # noqa: F811
    write_yaml(installation.profile, {"model": {"provider": "local", "default": "m1"}})
    write_yaml(installation.managed, {"providers": {"local": {"base_url": THEIRS, "api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert chat_as(monkeypatch, tmp_path, "m1", "local") == (200, None, [("m1", THEIRS, KEY)])


def test_a_managed_provider_fills_in_a_record_without_an_address(
    installation, monkeypatch, tmp_path  # noqa: F811
):
    write_yaml(installation.profile, {**CUSTOM, "providers": {"Acme": {"models": ["m1"]}}})
    write_yaml(installation.managed, {"providers": {"acme": {"base_url": THEIRS, "api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert "m1" in catalog().get("custom:acme", [])
    assert chat_as(monkeypatch, tmp_path, "m1", "custom:acme") == (200, None, [("m1", THEIRS, KEY)])


def test_an_unrelated_managed_provider_changes_nothing_for_a_named_profile(
    installation, monkeypatch, tmp_path  # noqa: F811
):
    shared = tmp_path / "shared.yaml"
    write_yaml(shared, {**CUSTOM, "providers": {"acme": {"base_url": MINE, "key_env": "ACME_PROCESS_KEY"}}})
    monkeypatch.setenv("HERMES_CONFIG_PATH", str(shared))
    monkeypatch.setenv("ACME_PROCESS_KEY", OWN)
    named = installation.home / "profiles" / "named"
    named.mkdir(parents=True)
    write_yaml(named / "config.yaml", {"model": {"provider": "custom:acme", "default": "m1"}})

    def answer(managed):
        write_yaml(installation.managed, managed)
        config.reload_config()
        config.invalidate_models_cache()
        return chat_as(monkeypatch, tmp_path, "m1", "custom:acme")

    profiles.set_request_profile("named")
    try:
        assert answer({}) == (200, None, [("m1", MINE, OWN)])
        assert answer({"providers": {"other": {"base_url": THEIRS, "api_key": KEY}}}) == answer({})
    finally:
        profiles.clear_request_profile()


@pytest.mark.parametrize("source, status", [
    ({"api_key": OWN}, 200), ({"key_env": "ACME_OWN"}, 400), ({"api_key": "${ACME_OWN}"}, 400),
], ids=["literal", "variable", "reference"])
@pytest.mark.parametrize("name", ["glm", "azure-foundry"])
def test_a_managed_command_beside_the_profiles_own_key(
    installation, monkeypatch, tmp_path, name, source, status  # noqa: F811
):
    (installation.home / ".env").write_text("ACME_OWN=" + OWN + "\n")
    record = "zai" if name == "glm" else name
    write_yaml(installation.profile, {
        "model": {"provider": name, "default": "m1"}, "providers": {record: {"base_url": MINE, **source}}})
    write_yaml(installation.managed, {"providers": {record: {"key_cmd": "echo " + KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert chat_as(monkeypatch, tmp_path, "m1", name)[0] == status
