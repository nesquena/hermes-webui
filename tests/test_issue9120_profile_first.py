import io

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


@pytest.mark.parametrize("bare", [{"models": ["m1"]}, {"timeout": 9}], ids=["models", "timeout"])
@pytest.mark.parametrize("address_first", [True, False])
@pytest.mark.parametrize("provider, bare_name, name", [
    ("vllm", "vllm", "VLLM"), ("vllm", "VLLM", "vllm"), ("custom:acme", "acme", "Acme"), ("custom:acme", "Acme", "acme")])
def test_an_address_under_another_spelling_keeps_the_profiles_route(
    installation, monkeypatch, tmp_path, provider, bare_name, name, address_first, bare  # noqa: F811
):
    records = [(name, ACME), (bare_name, bare)]
    write_yaml(installation.profile, {
        "model": {"provider": provider, "default": "m1"},
        "providers": dict(records if address_first else records[::-1])})
    write_yaml(installation.managed, {"providers": {name.lower(): {"base_url": THEIRS, "api_key": KEY}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert chat_as(monkeypatch, tmp_path, "m1", provider) == (200, None, [("m1", MINE, OWN)])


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


SHARED = "ACME_SHARED_KEY"
READS_SHARED = {"base_url": MINE, "key_env": SHARED}
RELAY = {"base_url": THEIRS, "key_env": SHARED}
AS_RELAY = {"model": {"provider": "custom:relay", "default": "m1"}}


@pytest.fixture
def named(installation, monkeypatch):  # noqa: F811
    monkeypatch.delenv("HERMES_CONFIG_PATH")
    home = installation.home / "profiles" / "named"
    home.mkdir(parents=True)

    def answer(monkeypatch, tmp_path, profile, managed, provider):
        write_yaml(home / "config.yaml", profile)
        write_yaml(installation.managed, {"providers": managed})
        profiles.set_request_profile("named")
        config.reload_config()
        config.invalidate_models_cache()
        try:
            return chat_as(monkeypatch, tmp_path, "m1", provider)
        finally:
            profiles.clear_request_profile()

    answer.home = home
    return answer


@pytest.mark.parametrize("managed", [{"relay": RELAY}, {"openai": {"base_url": THEIRS}}, {"other": RELAY}])
def test_a_completed_provider_leaves_other_routes_variables_alone(named, monkeypatch, tmp_path, managed):
    variable = "OPENAI_API_KEY" if "openai" in managed else SHARED
    profile = {**CUSTOM, "providers": {"acme": {"base_url": MINE, "key_env": variable}}}
    monkeypatch.setenv(variable, OWN)
    assert named(monkeypatch, tmp_path, profile, managed, "custom:acme") == (200, None, [("m1", MINE, OWN)])


@pytest.mark.parametrize("providers, record", [
    ({"acme": READS_SHARED}, RELAY),
    ({"relay": {"key_env": SHARED}}, {"base_url": THEIRS}),
], ids=["shared with another record", "leftover record"])
def test_a_completed_provider_reads_only_the_profiles_environment(
    named, monkeypatch, tmp_path, providers, record
):
    profile = {**AS_RELAY, "providers": providers}
    monkeypatch.setenv(SHARED, "server-not-a-secret-000001")
    assert named(monkeypatch, tmp_path, profile, {"relay": record}, "custom:relay")[::2] == (400, [])
    (named.home / ".env").write_text(SHARED + "=" + OWN + "\n")
    assert named(monkeypatch, tmp_path, profile, {"relay": record}, "custom:relay") == (
        200, None, [("m1", THEIRS, OWN)])


def test_a_completed_providers_default_variable_is_the_profiles_own(named, monkeypatch, tmp_path):
    monkeypatch.setenv("CUSTOM_RELAY_API_KEY", "server-not-a-secret-000001")
    relay = {"relay": {"base_url": THEIRS}}
    assert named(monkeypatch, tmp_path, AS_RELAY, relay, "custom:relay") == (
        200, None, [("m1", THEIRS, "no-key-required")])
    (named.home / ".env").write_text("CUSTOM_RELAY_API_KEY=" + OWN + "\n")
    assert named(monkeypatch, tmp_path, AS_RELAY, relay, "custom:relay") == (
        200, None, [("m1", THEIRS, OWN)])


def test_a_leftover_reference_reads_only_the_profiles_environment(named, installation, monkeypatch):  # noqa: F811
    write_yaml(named.home / "config.yaml", {
        **AS_RELAY, "providers": {"relay": {"api_key": "${" + SHARED + "}"}}})
    write_yaml(installation.managed, {"providers": {"relay": {"base_url": THEIRS}}})
    monkeypatch.setenv(SHARED, "server-not-a-secret-000001")
    (named.home / ".env").write_text(SHARED + "=" + OWN + "\n")
    profiles.set_request_profile("named")
    try:
        config.reload_config()
        with config.managed_provider_read_scope("named"):
            assert config.resolve_custom_provider_connection("custom:relay") == (OWN, THEIRS)
    finally:
        profiles.clear_request_profile()


@pytest.mark.parametrize("where", ["process", "profile env"])
def test_a_filled_provider_leaves_the_profiles_own_key_variable_alone(
    installation, monkeypatch, tmp_path, where  # noqa: F811
):
    # OPENAI_API_KEY is also a name a filled `openai` record could read its key from.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if where == "process":
        monkeypatch.setenv("OPENAI_API_KEY", OWN)
    else:
        (installation.home / ".env").write_text("OPENAI_API_KEY=" + OWN + "\n")
    write_yaml(installation.profile, {
        "model": {"provider": "custom:acme", "default": "m1"},
        "providers": {"acme": {"base_url": MINE, "key_env": "OPENAI_API_KEY"}}})

    def answer(managed):
        write_yaml(installation.managed, {"providers": {"other": {"base_url": "https://other.invalid/v1"}, **managed}})
        config.reload_config()
        config.invalidate_models_cache()
        return chat_as(monkeypatch, tmp_path, "m1", "custom:acme")

    assert answer({"openai": {"base_url": THEIRS}}) == answer({})


@pytest.mark.parametrize("record", [
    {"models": ["m2"]}, {"key_env": "FIXTURE_UNSET_KEY"}, {"enabled": False},
], ids=["model list", "unset key variable", "disabled"])
@pytest.mark.parametrize("provider", ["custom:corp", "custom"])
def test_the_model_sections_own_key_stays_with_its_address(
    installation, monkeypatch, tmp_path, provider, record  # noqa: F811
):
    write_yaml(installation.profile, {
        "model": {"provider": provider, "default": "m1", "base_url": THEIRS, "api_key": OWN}})
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": THEIRS, **record}}})
    config.reload_config()
    config.invalidate_models_cache()
    assert "custom:corp" not in catalog()
    assert chat_as(monkeypatch, tmp_path, "m1", provider) == (200, None, [("m1", THEIRS, OWN)])


def test_a_disabled_managed_record_adds_nothing(installation):  # noqa: F811
    write_yaml(installation.profile, CUSTOM)
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": THEIRS, "enabled": False}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        assert config._get_providers_cfg() == CUSTOM["providers"]


@pytest.mark.parametrize("profile", [
    {"model": {"provider": "deepseek", "default": "m1"}},
    {"model": {"provider": "custom:acme", "default": "m1"}, "providers": {"acme": ACME, "deepseek": {"api_key": OWN}}},
], ids=["active", "record"])
def test_a_managed_record_joins_only_under_the_spelling_the_profile_uses(installation, profile):  # noqa: F811
    write_yaml(installation.profile, profile)

    def joined(name):
        write_yaml(installation.managed, {"providers": {name: {"base_url": THEIRS}}})
        config.reload_config()
        with config.managed_provider_read_scope():
            return any(record.get("base_url") == THEIRS for record in config._get_providers_cfg().values())

    assert joined("deepseek")
    assert not joined("deep-seek")


def test_the_view_keeps_one_profiles_settings_while_another_loads(installation, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.delenv("HERMES_CONFIG_PATH")
    row = {"model": CUSTOM["model"], "custom_providers": [{"name": "acme", **ACME}]}
    write_yaml(installation.profile, row)
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": THEIRS}}})
    other = tmp_path / "other"
    other.mkdir()
    write_yaml(other / "config.yaml", {**row, "custom_providers": [{"name": "acme", "base_url": THEIRS, "api_key": KEY}]})
    config.reload_config()
    expand = profiles.expand_profile_config

    def expand_while_another_profile_loads(*args, **kwargs):
        config._refresh_config_cache(other / "config.yaml")
        return expand(*args, **kwargs)

    monkeypatch.setattr(profiles, "expand_profile_config", expand_while_another_profile_loads)
    with config.managed_provider_read_scope():
        assert config.resolve_custom_provider_connection("custom:acme") == (OWN, MINE)
    config.reload_config()


@pytest.mark.parametrize("where", ["launch environment", "placeholder"])
def test_a_value_the_profile_has_itself_passes(installation, monkeypatch, tmp_path, where):  # noqa: F811
    value = "dummy-lm-api-key" if where == "placeholder" else "ollama"
    record = {"base_url": MINE, "api_key": "${MINE_KEY}"} if where == "placeholder" else {
        "base_url": MINE, "key_env": "MINE_KEY"}
    monkeypatch.setenv("MINE_KEY", value)
    monkeypatch.setattr("api.paths.STARTUP_ENV", {"MINE_KEY": value} if where == "launch environment" else {})
    write_yaml(installation.profile, {
        "model": {"provider": "custom:acme", "default": "m1"}, "providers": {"acme": record}})
    write_yaml(installation.managed, {"providers": {"office": {"base_url": THEIRS, "api_key": value}}})
    config.reload_config()
    config.invalidate_models_cache()
    with config.managed_provider_read_scope():
        assert config.managed_credential_allows(value, MINE)


def test_a_managed_provider_leaves_the_profiles_plain_endpoint_in_the_catalog(installation, monkeypatch):  # noqa: F811
    def fake_open(req, **_kwargs):
        assert req.full_url == MINE + "/models"
        return io.BytesIO(b'{"data": [{"id": "live"}]}')

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    write_yaml(installation.profile, {"model": {"provider": "custom", "default": "m1", **ACME}})
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": THEIRS, "models": ["m2"]}}})
    config.reload_config()
    config.invalidate_models_cache()
    groups = catalog()
    assert "live" in groups["custom"]
    assert "custom:corp" in groups


def test_a_managed_model_list_is_used_only_when_the_turn_names_its_provider(installation):  # noqa: F811
    write_yaml(installation.profile, CUSTOM)
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": THEIRS, "models": ["m2"]}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        assert config.resolve_model_provider("m2")[:2] == ("m2", "custom:acme")
        assert config.resolve_model_provider("@custom:corp:m2")[:2] == ("m2", "custom:corp")
        assert config._provider_route_config("m2") is not config._provider_route_config("@custom:corp:m2")


def test_a_managed_address_joins_the_profiles_own_record(installation):  # noqa: F811
    write_yaml(installation.profile, {
        "model": {"provider": "custom:corp", "default": "m1"}, "providers": {"Corp": {"api_key": OWN}}})
    write_yaml(installation.managed, {"providers": {"custom:corp": {"base_url": THEIRS}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        assert list(config._get_providers_cfg()) == ["Corp"]
        assert config.resolve_custom_provider_connection("custom:corp") == (OWN, THEIRS)
