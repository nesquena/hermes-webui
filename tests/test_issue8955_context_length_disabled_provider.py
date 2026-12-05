"""#8955: context-length lookup skips switched-off ``providers`` records."""

import pytest

from api.routes import _context_length_lookup_inputs_for_model


MODEL = "m-x"
URL_ENABLED = "https://enabled.example/v1"
URL_DISABLED = "https://disabled.example/v1"
CTX_DISABLED = 11111
CTX_ENABLED = 22222


def _lookup(providers: dict, provider: str):
    return _context_length_lookup_inputs_for_model(
        MODEL,
        provider,
        cfg={"providers": providers, "custom_providers": []},
    )


@pytest.mark.parametrize(
    "provider,disabled_key,enabled_key",
    [
        ("openai", "OpenAI", "openai"),
        ("custom:my-proxy", "Custom:My-Proxy", "custom:my-proxy"),
    ],
)
@pytest.mark.parametrize("disabled_first", [True, False])
@pytest.mark.parametrize("disabled_has_url", [True, False])
@pytest.mark.parametrize("disabled_flag", [False, "off"])
def test_disabled_spelling_does_not_supply_url_or_context_override(
    provider,
    disabled_key,
    enabled_key,
    disabled_first,
    disabled_has_url,
    disabled_flag,
):
    disabled = {
        "enabled": disabled_flag,
        "models": {MODEL: {"context_length": CTX_DISABLED}},
    }
    if disabled_has_url:
        disabled["base_url"] = URL_DISABLED
    enabled = {
        "base_url": URL_ENABLED,
        "api_key": "KX",
        "models": {MODEL: {"context_length": CTX_ENABLED}},
    }
    rows = [(disabled_key, disabled), (enabled_key, enabled)]
    if not disabled_first:
        rows.reverse()

    lookup = _lookup(dict(rows), provider)

    assert lookup.base_url == URL_ENABLED
    assert lookup.config_context_length == CTX_ENABLED
    assert lookup.api_key == "KX"


@pytest.mark.parametrize(
    "provider,record_key",
    [
        ("openai", "OpenAI"),
        ("custom:my-proxy", "Custom:My-Proxy"),
    ],
)
def test_disabled_spelling_without_an_enabled_match_is_invisible(provider, record_key):
    lookup = _lookup(
        {
            record_key: {
                "base_url": URL_DISABLED,
                "api_key": "K2",
                "enabled": False,
                "models": {MODEL: {"context_length": CTX_DISABLED}},
            }
        },
        provider,
    )

    assert lookup.base_url == ""
    assert lookup.config_context_length is None
    assert lookup.api_key == ""


@pytest.mark.parametrize(
    "provider,disabled_key,enabled_key",
    [
        ("openai", "OpenAI", "openai"),
        ("custom:my-proxy", "Custom:My-Proxy", "custom:my-proxy"),
    ],
)
def test_disabled_context_override_is_not_used_when_enabled_record_has_none(
    provider,
    disabled_key,
    enabled_key,
):
    lookup = _lookup(
        {
            disabled_key: {
                "base_url": URL_DISABLED,
                "enabled": False,
                "models": {MODEL: {"context_length": CTX_DISABLED}},
            },
            enabled_key: {
                "base_url": URL_ENABLED,
                "api_key": "KX",
            },
        },
        provider,
    )

    assert lookup.base_url == URL_ENABLED
    assert lookup.config_context_length is None
    assert lookup.api_key == "KX"
