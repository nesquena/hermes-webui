import pytest

from tests.test_issue9120_managed_providers import installation, write_yaml  # noqa: F401
from api import config

KEY = "managed-not-a-secret-000001"
OWN = "profile-not-a-secret-000001"
MAIN = "https://lab.invalid/team/v1"
SAME_HOST = {"provider": "custom", "model": "m1", "base_url": "https://lab.invalid/other/v1"}
DECLARED = {"provider": "custom", "model": "m1", "base_url": MAIN}


@pytest.mark.parametrize("managed, main_route", [
    ({"providers": {"corp": {"base_url": MAIN, "api_key": KEY}}}, (MAIN, KEY)),
    ({"model": {"provider": "custom", "base_url": MAIN, "api_key": KEY}}, (None, None)),
    ({"model": {"provider": "custom", "base_url": MAIN, "api": KEY}}, (None, None)),
], ids=["provider record", "model api_key", "model api"])
def test_a_custom_fallback_is_judged_by_the_main_route_in_use(
    installation, managed, main_route  # noqa: F811
):
    write_yaml(installation.profile, {"model": {"provider": "custom:corp", "default": "m1"}})
    write_yaml(installation.managed, managed)
    config.reload_config()
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST, DECLARED], main_route=main_route)
    assert kept == [DECLARED]


def test_a_custom_fallback_beside_the_profiles_own_main_key_stays(installation):  # noqa: F811
    write_yaml(installation.profile, {"model": {
        "provider": "custom", "default": "m1", "base_url": MAIN, "api_key": OWN}})
    write_yaml(installation.managed, {"providers": {"corp": {"base_url": MAIN, "api_key": KEY}}})
    config.reload_config()
    with config.managed_provider_read_scope():
        kept = config.managed_fallback_routes([SAME_HOST], main_route=(MAIN, OWN))
    assert kept == [SAME_HOST]
