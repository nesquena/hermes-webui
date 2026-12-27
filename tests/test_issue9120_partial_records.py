import pytest

from tests.test_issue9120_managed_providers import chat_as, installation, write_yaml  # noqa: F401
from api import config

KEY = "managed-not-a-secret-000001"
OWN = "profile-not-a-secret-000001"


@pytest.mark.parametrize("own", [None, {"request_timeout_seconds": 60}, {"api_key": OWN}],
                         ids=["no record", "own timeout", "own key"])
@pytest.mark.parametrize("name", ["glm", "openai", "x-ai", "zai", "solar"])
def test_a_managed_record_without_an_endpoint_leaves_the_profile_route(
    installation, monkeypatch, tmp_path, name, own  # noqa: F811
):
    write_yaml(installation.profile, {"model": {
        "provider": name, "default": "m1", "base_url": "https://lab.invalid/v1", "api_key": OWN},
        **({"providers": {name: own}} if own else {})})

    def route(managed):
        write_yaml(installation.managed, managed)
        config.reload_config()
        config.invalidate_models_cache()
        return chat_as(monkeypatch, tmp_path, "m1", name)

    without = route({})
    assert route({"providers": {name: {"models": ["m1"]}}}) == without


@pytest.mark.parametrize("name", ["meta", "kimi-for-coding", "vllm"])
def test_a_managed_record_without_an_endpoint_does_not_refuse_the_chat(
    installation, monkeypatch, tmp_path, name  # noqa: F811
):
    write_yaml(installation.profile, {"model": {"provider": name, "default": "m1"}})
    write_yaml(installation.managed, {"providers": {name: {"models": ["m1"]}}})
    config.reload_config()
    config.invalidate_models_cache()
    status, _type, built = chat_as(monkeypatch, tmp_path, "m1", name)
    assert status == 200
    assert len(built) == 1


# The Agent adds or removes a trailing /v1 for some providers and models.
@pytest.mark.parametrize("provider, declared, used", [
    ("actual", "https://api.actual.inc", "https://api.actual.inc/v1"),
    ("opencode-go", None, "https://opencode.ai/zen/go"),
    ("opencode-zen", None, "https://opencode.ai/zen"),
])
def test_a_declared_endpoint_matches_with_or_without_v1(
    installation, provider, declared, used  # noqa: F811
):
    record = {"api_key": KEY, **({"base_url": declared} if declared else {})}
    write_yaml(installation.managed, {"providers": {provider: record}})
    config.reload_config()
    assert config.managed_credential_allows(KEY, used)


@pytest.mark.parametrize("other", [
    "https://lab.invalid/v2", "https://lab.invalid/v1/other", "https://lab.invalid/other/v1",
    "http://lab.invalid/v1", "https://lab.invalid:8443/v1", "https://other.invalid/v1",
])
def test_another_endpoint_still_does_not_match(installation, other):  # noqa: F811
    write_yaml(installation.managed, {
        "providers": {"mylab": {"base_url": "https://lab.invalid/v1", "api_key": KEY}}})
    config.reload_config()
    assert config.managed_credential_allows(KEY, "https://lab.invalid/v1")
    assert not config.managed_credential_allows(KEY, other)
