"""#9591 regression guards: shapes the alias-spelling keep must not touch.

The picker lists a ``providers.ollama`` record as its own ``ollama`` group,
next to the saved endpoint's group. A pick from it is a provider switch even
though the Agent aliases ``ollama`` (and ``vllm``/``local``) to ``custom``: the
save must not keep the saved endpoint's ``model.base_url`` for an Ollama model.
These rows are master's provider and Base URL behaviour. The same holds for
identical spellings, named ``custom:<name>`` groups and real switches.
"""

import pytest

import api.config as config
from tests import test_issue9591_provider_identity_base_url as base
from tests.test_issue9591_provider_identity_base_url import (
    OLLAMA_URL,
    PAGE_ADVANCED,
    PROXY_URL,
    RELAY_URL,
    _block,
    _route,
    _write,
    post_default_model,
)

# Shared fixtures: the config file under test, and the Agent / WebUI-only
# alias tables (each test runs with both).
config_file = base.config_file
alias_table = base.alias_table
agent_aliases = base.agent_aliases

KEY_A = "DUMMYKEY-A"
RELAY = {"name": "relay", "base_url": RELAY_URL, "models": ["relay-model", "relay-model-2"]}


def _endpoint_a(saved, ollama_record):
    return {
        "model": {"provider": saved, "default": "a1", "base_url": PROXY_URL, "api_key": KEY_A},
        "providers": {"ollama": ollama_record},
    }


@pytest.mark.parametrize("saved", ["custom", "vllm", "local"])
def test_pick_from_providers_ollama_group_is_a_switch(config_file, alias_table, saved):
    _write(config_file, _endpoint_a(saved, {"base_url": OLLAMA_URL}))
    post_default_model("@ollama:o1", "ollama", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "ollama", "default": "o1", "base_url": OLLAMA_URL}


def test_pick_from_url_less_ollama_record_group_drops_the_old_url(config_file, alias_table):
    _write(config_file, _endpoint_a("custom", {"models": ["o1"]}))
    post_default_model("@ollama:o1", "ollama", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "ollama", "default": "o1"}


@pytest.mark.parametrize("saved", ["vllm", "local"])
def test_url_less_ollama_record_pick_drops_the_old_url_for_other_spellings(config_file, alias_table, saved):
    _write(config_file, _endpoint_a(saved, {"models": ["o1"]}))
    post_default_model("@ollama:o1", "ollama", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "ollama", "default": "o1"}


def test_identical_spelling_takes_master_path(config_file, alias_table):
    data = {"model": {"provider": "vllm", "default": "v1m", "base_url": OLLAMA_URL, "api_key": KEY_A}}
    _write(config_file, data)
    post_default_model("v2m", "vllm", dict(PAGE_ADVANCED))
    assert _block(config_file) == {**data["model"], "default": "v2m"}


def test_real_switch_from_ollama_drops_the_url(config_file, alias_table):
    _write(config_file, {"model": {"provider": "ollama", "default": "llama3.1:8b", "base_url": OLLAMA_URL, "api_key": KEY_A}})
    post_default_model("anthropic/claude-opus-4.6", "openrouter", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "openrouter", "default": "anthropic/claude-opus-4.6"}


@pytest.mark.parametrize("saved", ["custom", "relay"])
def test_named_record_group_is_written_as_named(config_file, alias_table, saved):
    """A saved endpoint the catalog lists under ``custom:relay``: the posted
    named group is written, as on master."""
    _write(config_file, {
        "model": {"provider": saved, "default": "relay-model", "base_url": RELAY_URL, "api_key": KEY_A},
        "custom_providers": [RELAY],
    })
    assert config._static_models_catalog_without_live_probes()["active_provider"] == "custom:relay"
    post_default_model("relay-model-2", "custom:relay", dict(PAGE_ADVANCED))
    assert _block(config_file) == {
        "provider": "custom:relay", "default": "relay-model-2", "base_url": RELAY_URL, "api_key": KEY_A,
    }


def test_alias_spelling_on_a_named_records_url_keeps_master_path(config_file, alias_table):
    """``ollama`` saved on a named record's URL is listed under the record's
    group, not ``custom``: a bare ``custom`` post is master's switch."""
    _write(config_file, {
        "model": {"provider": "ollama", "default": "relay-model", "base_url": RELAY_URL, "api_key": KEY_A},
        "custom_providers": [RELAY],
    })
    post_default_model("relay-model-2", "custom", dict(PAGE_ADVANCED))
    assert _route(config_file) == {"provider": "custom", "default": "relay-model-2"}


XAI_URL = "https://xai-proxy.example.test/v1"


@pytest.mark.parametrize("record", [False, True])
@pytest.mark.parametrize("saved", ["grok", "x.ai", "x-ai"])
def test_only_the_named_alias_pairs_keep_the_saved_spelling(config_file, agent_aliases, saved, record):
    """The Agent also aliases grok/x.ai/x-ai to ``xai``, and a ``providers.x-ai``
    entry is listed as its own ``x-ai`` group. Only ollama/vllm/local under
    ``custom`` and claude under ``anthropic`` keep the saved spelling; a pick
    from ``xai`` is master's switch."""
    data = {"model": {"provider": saved, "default": "grok-4.6", "base_url": XAI_URL, "api_key": KEY_A}}
    if record:
        data["providers"] = {"x-ai": {"base_url": XAI_URL}}
    _write(config_file, data)
    post_default_model("grok-4.1-fast", "xai", dict(PAGE_ADVANCED))
    block = _route(config_file)
    assert block["provider"] == "xai"
    assert block["default"] == "grok-4.1-fast"

